"""Safe shell command execution engine with gatekeeper integration and kernel sandboxing."""

import json
import logging
import os
import re
import signal
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional

try:
    import resource
except ImportError:  # pragma: no cover - non-Unix fallback
    resource = None  # type: ignore[assignment]

from eidos.safety.gatekeeper import Gatekeeper
from eidos.safety.risk_classifier import RiskClassifier, RiskLevel
from eidos.safety.sudo_askpass import (
    command_wants_sudo_askpass,
    ensure_sudo_askpass_flag,
    merge_sudo_askpass_for_command,
)
from eidos.models.gpu_governor import GpuAdmissionDenied, GpuGovernor, default_governor
from eidos.sandbox.bwrap import BubblewrapSandbox
from eidos.sandbox.shell_mode import ShellModeRequest, resolve_shell_sandboxed

logger = logging.getLogger(__name__)


class ShellExecutor:
    """Executes shell commands with safety checks, timeout control, and kill switch awareness."""

    # Commands that shape up as GPU work: foreground runs are admitted by the
    # governor, background runs are denied outright (see execute()).
    GPU_SHAPED_RE = re.compile(
        r"torch|cuda|chatterbox|pasteit|nvidia|ollama|python.*clone",
        re.IGNORECASE,
    )
    _DETACH_TOKEN_RE = re.compile(r"\b(?:nohup|setsid|disown|systemd-run)\b", re.IGNORECASE)
    # Standalone shell "&" (not "&&", not ">&"): followed by end/`;`/`|`/`)`,
    # by a quote-then-end (bash -c 'cmd &'), or by the next command word.
    _INTERNAL_BG_RE = re.compile(r"(?<![&>])&(?![&>])\s*(?:[;|)\]]|['\"]?\s*$|\s+[A-Za-z_])")

    def __init__(
        self,
        gatekeeper: Optional[Gatekeeper] = None,
        default_timeout: float = 30.0,
        sandbox: Optional[BubblewrapSandbox] = None,
        sandbox_config: Optional[Dict[str, Any]] = None,
        sudo_askpass_enabled: bool = True,
        gpu_governor: Optional[GpuGovernor] = None,
    ):
        self.gatekeeper = gatekeeper or Gatekeeper()
        self.default_timeout = default_timeout
        self.sudo_askpass_enabled = sudo_askpass_enabled
        self.stop_checker: Optional[Callable[[], bool]] = None
        self.sandbox: Optional[BubblewrapSandbox] = None
        self.sandbox_enabled: bool = False
        self.max_memory_mb: Optional[int] = None
        self._gpu_governor = gpu_governor
        self._init_sandbox(sandbox, sandbox_config)

    def _init_sandbox(
        self,
        sandbox: Optional[BubblewrapSandbox] = None,
        sandbox_config: Optional[Dict[str, Any]] = None,
    ):
        if sandbox is not None:
            self.sandbox = sandbox
            self.sandbox_enabled = True
            self.default_workspace = sandbox.workspace_dir
            self.default_shell_mode = "auto"
            return

        cfg = sandbox_config or {}
        # Wire the previously-dead resource limits: config wins when present,
        # an explicit per-call timeout in execute() still wins over both.
        raw_timeout = cfg.get("max_execution_time_sec")
        if raw_timeout is not None:
            try:
                parsed_timeout = float(raw_timeout)
                if parsed_timeout > 0:
                    self.default_timeout = parsed_timeout
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid max_execution_time_sec=%r", raw_timeout)
        raw_memory = cfg.get("max_memory_mb")
        if raw_memory is not None:
            try:
                parsed_memory = int(float(raw_memory))
                self.max_memory_mb = parsed_memory if parsed_memory > 0 else None
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid max_memory_mb=%r", raw_memory)
                self.max_memory_mb = None
        if self._gpu_governor is None and isinstance(cfg.get("gpu_governor"), dict):
            from eidos.models.gpu_governor import GpuThresholds

            self._gpu_governor = GpuGovernor(thresholds=GpuThresholds.from_config(cfg["gpu_governor"]))
        self.default_workspace = os.path.abspath(
            os.path.expanduser(cfg.get("default_workspace", "~/EidosWorkspace"))
        )
        self.default_shell_mode = str(cfg.get("default_shell_mode", "auto"))
        self.sandbox_enabled = bool(cfg.get("enabled", False))
        if self.sandbox_enabled:
            if BubblewrapSandbox.is_available():
                self.sandbox = BubblewrapSandbox(
                    workspace_dir=cfg.get("default_workspace", "~/EidosWorkspace"),
                    allow_network=cfg.get("network_access", True),
                    extra_writable=cfg.get("writable_paths"),
                    allow_dev_gpu=cfg.get("allow_dev_gpu", False),
                )
            else:
                logger.warning("Sandbox enabled in configuration but bwrap is not available. Disabling sandbox.")
                self.sandbox = None
                self.sandbox_enabled = False
        else:
            self.sandbox = None

    def configure_sandbox(self, sandbox_config: Dict[str, Any]):
        """Dynamically update sandbox configuration."""
        self._init_sandbox(None, sandbox_config)

    def writable_roots(self) -> List[str]:
        """Directories that are read-write inside the bwrap nest."""
        roots: List[str] = []
        if self.sandbox is not None:
            roots.append(self.sandbox.workspace_dir)
            roots.extend(self.sandbox.extra_writable)
        elif hasattr(self, "default_workspace"):
            roots.append(self.default_workspace)
        # Deduplicate while preserving order
        seen = set()
        unique: List[str] = []
        for p in roots:
            absp = os.path.abspath(os.path.expanduser(p))
            if absp not in seen:
                seen.add(absp)
                unique.append(absp)
        return unique

    def resolve_sandboxed(
        self,
        requested: ShellModeRequest,
        command: str,
        cwd: Optional[str],
    ) -> bool:
        """Map tool argument + config policy to a concrete bwrap vs host decision."""
        return resolve_shell_sandboxed(
            requested,
            command=command,
            cwd=cwd,
            writable_roots=self.writable_roots(),
            sandbox_enabled=self.sandbox_enabled and self.sandbox is not None,
            default_shell_mode=getattr(self, "default_shell_mode", "auto"),
        )

    @staticmethod
    def _is_background_command(command: str) -> bool:
        """Return True when a shell command detaches into the background.

        Covers a trailing ``&`` plus disguises that used to slip through the
        foreground path and orphan grandchildren: detach tokens
        (``nohup``/``setsid``/``disown``/``systemd-run``) anywhere, and internal
        backgrounding such as ``bash -c 'cmd &'``, ``(cmd &)``, or ``cmd & next``.
        """
        stripped = command.strip()
        if stripped.endswith("&") and not stripped.endswith("&&") and not stripped.endswith("&>"):
            return True
        if ShellExecutor._DETACH_TOKEN_RE.search(command):
            return True
        return bool(ShellExecutor._INTERNAL_BG_RE.search(command))

    @classmethod
    def _is_gpu_shaped(cls, command: str) -> bool:
        return bool(cls.GPU_SHAPED_RE.search(command or ""))

    def _get_gpu_governor(self) -> GpuGovernor:
        if self._gpu_governor is None:
            self._gpu_governor = default_governor()
        return self._gpu_governor

    @staticmethod
    def _terminate_process_group(process: "subprocess.Popen", grace_sec: float = 5.0) -> None:
        """SIGTERM the child's whole process group, then SIGKILL after grace.

        Foreground children are started with ``start_new_session=True`` so the
        pgid is the child pid; killing the group reaps grandchildren (the
        Python/torch workers under a shell wrapper) instead of orphaning them.
        """
        pgid = process.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.terminate()
            except OSError:
                pass
        try:
            process.wait(timeout=grace_sec)
            return
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            return
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                process.kill()
            except OSError:
                pass
        try:
            process.wait(timeout=5)
        except Exception:
            pass

    def _memory_limit_preexec(self) -> Optional[Callable[[], None]]:
        """No-op: ``max_memory_mb`` is parsed but not enforced as RLIMIT_AS.

        RLIMIT_AS caps virtual address space, not RAM. Torch/CUDA map
        tens of GB of VA during init (driver mappings, thread stacks,
        mmap'd model files), so any sane cap makes CUDA initialization
        fail with a fake "out of memory" error — ComfyUI could not launch
        at all. VRAM is bounded by the GPU governor and runaway jobs by
        the execution timeout/process-group kill; a real RAM brake needs
        cgroup ``MemoryMax`` (systemd-run scope), not RLIMIT_AS.
        """
        return None

    @staticmethod
    def _background_state_path() -> str:
        override = os.environ.get("EIDOS_SHELL_BG_STATE")
        if override:
            return override
        state_root = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
        return os.path.join(state_root, "eidosbot", "shell_background.json")

    def _register_background(self, process: "subprocess.Popen", command: str, sandboxed: bool) -> None:
        """Persist background pid+pgid so stop/reap can find detached jobs."""
        path = self._background_state_path()
        try:
            entries = self.registered_background()
            entries.append({
                "pid": process.pid,
                "pgid": process.pid,
                "command": command[:500],
                "started": time.time(),
                "sandboxed": bool(sandboxed),
            })
            directory = os.path.dirname(path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(entries, fh, indent=2)
        except Exception:
            logger.warning("Could not register background pid %s", process.pid, exc_info=True)

    def registered_background(self) -> List[Dict[str, Any]]:
        """Background jobs still registered (dead pids pruned on read)."""
        path = self._background_state_path()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                entries = json.load(fh)
            if not isinstance(entries, list):
                return []
        except (OSError, ValueError):
            return []
        alive: List[Dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            # The registered pid is the wrapper (bash/bwrap), which exits at
            # once for `sleep N &`-style commands while the real job carries
            # on in the same process group — so liveness is judged by pgid.
            candidates = [entry.get("pgid"), entry.get("pid")]
            for candidate in candidates:
                if candidate is None:
                    continue
                try:
                    os.killpg(int(candidate), 0)
                    alive.append(entry)
                    break
                except PermissionError:
                    alive.append(entry)
                    break
                except (ProcessLookupError, ValueError, TypeError, OSError):
                    continue
            else:
                continue
        return alive

    def _stop_requested(self) -> bool:
        """Return True when the user asked the running task to stop."""
        checker = self.stop_checker
        if checker is None:
            return False
        try:
            return bool(checker())
        except Exception:
            return False

    def _prepare_host_command(self, command: str) -> tuple[str, Dict[str, str], bool]:
        """Adjust command/env for sudo askpass. Returns (command, env, use_askpass_stdin)."""
        use_askpass = self.sudo_askpass_enabled and command_wants_sudo_askpass(command)
        env = merge_sudo_askpass_for_command(
            command, os.environ, enabled=self.sudo_askpass_enabled
        )
        run_cmd = ensure_sudo_askpass_flag(command) if use_askpass else command
        return run_cmd, env, use_askpass

    def _killed_process_result(
        self,
        *,
        command: str,
        start_time: float,
        sandboxed: bool,
        by_user: bool,
    ) -> Dict[str, Any]:
        duration_ms = (time.time() - start_time) * 1000
        if by_user:
            error = "Process killed: task stopped by user."
            stderr = "Aborted by user stop"
        else:
            error = "Process killed: Emergency kill switch activated during execution."
            stderr = "Aborted by kill switch"
        return {
            "success": False,
            "denied": False,
            "error": error,
            "stdout": "",
            "stderr": stderr,
            "exit_code": -9,
            "duration_ms": duration_ms,
            "command": command,
            "sandboxed": sandboxed,
        }

    def execute(
        self,
        command: str,
        cwd: Optional[str] = None,
        timeout: Optional[float] = None,
        sandboxed: bool = False,
    ) -> Dict[str, Any]:
        """GPU guard wrapper around _execute_inner (see plan P0-2/P1).

        GPU-shaped background commands are denied outright; GPU-shaped
        foreground commands must be admitted by the governor and fail closed
        with a clear error when denied — never silently proceed.
        """
        cmd_clean = command.strip()
        if self._is_gpu_shaped(cmd_clean):
            if self._is_background_command(cmd_clean):
                return {
                    "success": False,
                    "denied": True,
                    "error": (
                        "GPU-shaped background commands are denied: detached GPU work "
                        "escapes timeout and VRAM admission control. Re-run in the "
                        "foreground with an explicit timeout so the GPU governor can "
                        "admit and bound it."
                    ),
                    "stdout": "",
                    "stderr": "",
                    "exit_code": -1,
                    "duration_ms": 0.0,
                    "command": cmd_clean,
                    "sandboxed": sandboxed,
                }
            governor = self._get_gpu_governor()
            label = f"shell:{cmd_clean[:80]}"
            try:
                governor.acquire(label)
            except GpuAdmissionDenied as exc:
                return {
                    "success": False,
                    "denied": True,
                    "error": f"Execution denied by GPU governor: {exc}",
                    "stdout": "",
                    "stderr": "",
                    "exit_code": -1,
                    "duration_ms": 0.0,
                    "command": cmd_clean,
                    "sandboxed": sandboxed,
                    "gpu_denied_reasons": list(getattr(exc, "reasons", [])),
                }
            try:
                return self._execute_inner(command, cwd=cwd, timeout=timeout, sandboxed=sandboxed)
            finally:
                governor.release(label)
        return self._execute_inner(command, cwd=cwd, timeout=timeout, sandboxed=sandboxed)

    def _execute_inner(
        self,
        command: str,
        cwd: Optional[str] = None,
        timeout: Optional[float] = None,
        sandboxed: bool = False,
    ) -> Dict[str, Any]:
        """
        Execute a shell command safely.

        If sandboxed=True and sandbox is enabled in configuration, execution
        is isolated via Bubblewrap (root and home read-only, workspace read-write),
        auto-allowed without prompt fatigue, and logged to audit log.
        Otherwise, execution requires Gatekeeper policy evaluation.
        """
        cmd_clean = command.strip()
        timeout_val = timeout if timeout is not None else self.default_timeout

        use_sandbox = sandboxed and self.sandbox_enabled and (self.sandbox is not None)

        if use_sandbox:
            work_dir = os.path.abspath(cwd) if cwd else self.sandbox.workspace_dir

            # Step 1: Kill switch check
            if self.gatekeeper.kill_switch.is_triggered():
                self.gatekeeper.audit.log(
                    "shell",
                    {"command": cmd_clean, "cwd": work_dir, "sandboxed": True},
                    3,
                    "killed",
                    "Kill switch is active",
                )
                return {
                    "success": False,
                    "denied": False,
                    "error": "Action aborted: Global kill switch is active.",
                    "stdout": "",
                    "stderr": "Aborted by kill switch",
                    "exit_code": -9,
                    "duration_ms": 0.0,
                    "command": cmd_clean,
                    "sandboxed": True,
                }

            shell_risk, shell_risk_reason = RiskClassifier.classify_shell_command(
                cmd_clean, cwd=work_dir, sandboxed=True
            )
            if shell_risk == RiskLevel.LEVEL_3_DESTRUCTIVE:
                allowed, deny_reason = self.gatekeeper.evaluate(
                    "shell",
                    {"command": cmd_clean, "cwd": work_dir, "sandboxed": True},
                )
                if not allowed:
                    return {
                        "success": False,
                        "denied": True,
                        "error": f"Execution denied by safety gatekeeper: {deny_reason}",
                        "stdout": "",
                        "stderr": "",
                        "exit_code": -1,
                        "duration_ms": 0.0,
                        "command": cmd_clean,
                        "sandboxed": True,
                    }

            # Step 2: Auto-allow and log to audit logger
            self.gatekeeper.audit.log(
                "shell",
                {"command": cmd_clean, "cwd": work_dir, "sandboxed": True},
                0,
                "auto_allowed",
                "Kernel sandboxed workspace execution (bwrap)",
            )

            start_time = time.time()
            try:
                bwrap_cmd = self.sandbox.build_command(cmd_clean, cwd=work_dir)
            except Exception as e:
                return {
                    "success": False,
                    "denied": False,
                    "error": f"Failed to build sandbox command: {str(e)}",
                    "stdout": "",
                    "stderr": str(e),
                    "exit_code": -1,
                    "duration_ms": 0.0,
                    "command": cmd_clean,
                    "sandboxed": True,
                }

            if self._is_background_command(cmd_clean):
                try:
                    process = subprocess.Popen(
                        bwrap_cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                        preexec_fn=self._memory_limit_preexec(),
                    )
                    self._register_background(process, cmd_clean, sandboxed=True)
                    duration_ms = (time.time() - start_time) * 1000
                    return {
                        "success": True,
                        "denied": False,
                        "error": "",
                        "stdout": f"Started background process in sandbox (pid {process.pid})",
                        "stderr": "",
                        "exit_code": 0,
                        "duration_ms": round(duration_ms, 2),
                        "command": cmd_clean,
                        "background": True,
                        "pid": process.pid,
                        "sandboxed": True,
                    }
                except Exception as e:
                    duration_ms = (time.time() - start_time) * 1000
                    return {
                        "success": False,
                        "denied": False,
                        "error": f"Failed to start background process in sandbox: {str(e)}",
                        "stdout": "",
                        "stderr": str(e),
                        "exit_code": -1,
                        "duration_ms": round(duration_ms, 2),
                        "command": cmd_clean,
                        "sandboxed": True,
                    }

            process = None
            try:
                process = subprocess.Popen(
                    bwrap_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    preexec_fn=self._memory_limit_preexec(),
                )

                poll_interval = 0.05
                elapsed = 0.0
                while elapsed < timeout_val:
                    ret = process.poll()
                    if ret is not None:
                        break

                    killed = self.gatekeeper.kill_switch.is_triggered()
                    stopped = self._stop_requested()
                    if killed or stopped:
                        self._terminate_process_group(process)
                        return self._killed_process_result(
                            command=cmd_clean,
                            start_time=start_time,
                            sandboxed=True,
                            by_user=stopped and not killed,
                        )

                    time.sleep(poll_interval)
                    elapsed = time.time() - start_time

                if process.poll() is None:
                    self._terminate_process_group(process)
                    stdout, stderr = process.communicate()
                    duration_ms = (time.time() - start_time) * 1000
                    return {
                        "success": False,
                        "denied": False,
                        "error": f"Command timed out after {timeout_val} seconds.",
                        "stdout": stdout,
                        "stderr": stderr,
                        "exit_code": -1,
                        "duration_ms": duration_ms,
                        "command": cmd_clean,
                        "sandboxed": True,
                    }

                stdout, stderr = process.communicate()
                duration_ms = (time.time() - start_time) * 1000
                return {
                    "success": (process.returncode == 0),
                    "denied": False,
                    "error": stderr.strip() if process.returncode != 0 else "",
                    "stdout": stdout.strip(),
                    "stderr": stderr.strip(),
                    "exit_code": process.returncode,
                    "duration_ms": round(duration_ms, 2),
                    "command": cmd_clean,
                    "sandboxed": True,
                }

            except Exception as e:
                duration_ms = (time.time() - start_time) * 1000
                if process and process.poll() is None:
                    try:
                        self._terminate_process_group(process)
                    except Exception:
                        pass
                return {
                    "success": False,
                    "denied": False,
                    "error": f"Subprocess exception: {str(e)}",
                    "stdout": "",
                    "stderr": str(e),
                    "exit_code": -1,
                    "duration_ms": round(duration_ms, 2),
                    "command": cmd_clean,
                    "sandboxed": True,
                }

        # Step 1: Gatekeeper safety evaluation (Mode B: Host privilege mode)
        work_dir = os.path.abspath(cwd) if cwd else (self.sandbox.workspace_dir if self.sandbox else self.default_workspace)
        if not os.path.exists(work_dir):
            try:
                os.makedirs(work_dir, exist_ok=True)
            except Exception:
                work_dir = os.getcwd()
        details = {"command": cmd_clean, "cwd": work_dir}
        allowed, reason = self.gatekeeper.evaluate("shell", details)
        if not allowed:
            logger.warning("Shell execution blocked by safety policy: %s", reason)
            return {
                "success": False,
                "denied": True,
                "error": f"Execution denied by safety gatekeeper: {reason}",
                "stdout": "",
                "stderr": "",
                "exit_code": -1,
                "duration_ms": 0.0,
                "command": cmd_clean,
                "sandboxed": False,
            }

        # Step 2: Execute command with process tracking on host
        start_time = time.time()
        run_cmd, host_env, askpass_stdin = self._prepare_host_command(cmd_clean)
        host_stdin = subprocess.DEVNULL if askpass_stdin else None

        if self._is_background_command(cmd_clean):
            try:
                process = subprocess.Popen(
                    run_cmd,
                    shell=True,
                    cwd=work_dir,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=host_stdin if askpass_stdin else subprocess.DEVNULL,
                    start_new_session=True,
                    executable="/bin/bash",
                    env=host_env,
                    preexec_fn=self._memory_limit_preexec(),
                )
                self._register_background(process, cmd_clean, sandboxed=False)
                duration_ms = (time.time() - start_time) * 1000
                return {
                    "success": True,
                    "denied": False,
                    "error": "",
                    "stdout": f"Started background process (pid {process.pid})",
                    "stderr": "",
                    "exit_code": 0,
                    "duration_ms": round(duration_ms, 2),
                    "command": cmd_clean,
                    "background": True,
                    "pid": process.pid,
                    "sandboxed": False,
                }
            except Exception as e:
                duration_ms = (time.time() - start_time) * 1000
                return {
                    "success": False,
                    "denied": False,
                    "error": f"Failed to start background process: {str(e)}",
                    "stdout": "",
                    "stderr": str(e),
                    "exit_code": -1,
                    "duration_ms": round(duration_ms, 2),
                    "command": cmd_clean,
                    "sandboxed": False,
                }

        process = None
        try:
            process = subprocess.Popen(
                run_cmd,
                shell=True,
                cwd=work_dir,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                stdin=host_stdin,
                text=True,
                executable="/bin/bash",
                env=host_env,
                start_new_session=True,
                preexec_fn=self._memory_limit_preexec(),
            )

            # Poll for completion or kill switch
            poll_interval = 0.05
            elapsed = 0.0
            while elapsed < timeout_val:
                ret = process.poll()
                if ret is not None:
                    break

                killed = self.gatekeeper.kill_switch.is_triggered()
                stopped = self._stop_requested()
                if killed or stopped:
                    self._terminate_process_group(process)
                    return self._killed_process_result(
                        command=cmd_clean,
                        start_time=start_time,
                        sandboxed=False,
                        by_user=stopped and not killed,
                    )

                time.sleep(poll_interval)
                elapsed = time.time() - start_time

            if process.poll() is None:
                # Timeout reached
                self._terminate_process_group(process)
                stdout, stderr = process.communicate()
                duration_ms = (time.time() - start_time) * 1000
                return {
                    "success": False,
                    "denied": False,
                    "error": f"Command timed out after {timeout_val} seconds.",
                    "stdout": stdout,
                    "stderr": stderr,
                    "exit_code": -1,
                    "duration_ms": duration_ms,
                    "command": cmd_clean,
                    "sandboxed": False,
                }

            stdout, stderr = process.communicate()
            duration_ms = (time.time() - start_time) * 1000
            return {
                "success": (process.returncode == 0),
                "denied": False,
                "error": stderr.strip() if process.returncode != 0 else "",
                "stdout": stdout.strip(),
                "stderr": stderr.strip(),
                "exit_code": process.returncode,
                "duration_ms": round(duration_ms, 2),
                "command": cmd_clean,
                "sandboxed": False,
            }

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000
            if process and process.poll() is None:
                try:
                    self._terminate_process_group(process)
                except Exception:
                    pass
            return {
                "success": False,
                "denied": False,
                "error": f"Subprocess exception: {str(e)}",
                "stdout": "",
                "stderr": str(e),
                "exit_code": -1,
                "duration_ms": round(duration_ms, 2),
                "command": cmd_clean,
                "sandboxed": False,
            }
