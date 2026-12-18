"""GPU admission governor: hard stops only, concurrent jobs allowed.

Probes the GPU with ``nvidia-smi`` at admission time and denies new GPU
work only near overload: VRAM almost full (or under 512MB free) or GPU
temperature at the throttle ceiling. Utilization and power draw are
reported in the probe but are not admission signals — the hardware caps
them, and a busy GPU is the point of using it. Concurrent jobs are
admitted whenever headroom passes, so shell jobs, job workers, the
gateway proxy, and in-process inference can share the full GPU.

Admission fails closed: a missing/unparseable probe denies new GPU work
(CPU paths never consult the governor). Set ``EIDOS_GPU_GOVERNOR_DISABLED=1``
only on hosts with no GPU where local inference is not expected to run.

CLI: ``python -m eidos.models.gpu_governor probe`` prints JSON and exits
0 when admission would be granted, 1 when denied.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

QUERY_FIELDS = (
    "memory.used",
    "memory.total",
    "temperature.gpu",
    "power.draw",
    "utilization.gpu",
    "power.limit",
)


class GpuAdmissionDenied(RuntimeError):
    """GPU admission refused; carries the probe and human-readable reasons."""

    def __init__(self, reasons: List[str], probe: Optional["GpuProbe"] = None):
        self.reasons = list(reasons)
        self.probe = probe
        detail = "; ".join(self.reasons) or "gpu admission denied"
        super().__init__(f"GPU admission denied: {detail}")


@dataclass
class GpuThresholds:
    """Hard-stop admission limits for a 16GB card (RTX 5060 Ti).

    Defaults let jobs use essentially the full GPU; admission denies only
    when VRAM is nearly exhausted or the card is at its thermal ceiling.
    """

    max_vram_used_pct: float = 97.0
    min_free_mb: float = 512.0
    max_temp_c: float = 88.0

    @classmethod
    def from_config(cls, cfg: Optional[Dict[str, Any]] = None) -> "GpuThresholds":
        data = dict(cfg or {})
        env_map = {
            "max_vram_used_pct": "EIDOS_GPU_MAX_VRAM_USED_PCT",
            "min_free_mb": "EIDOS_GPU_MIN_FREE_MB",
            "max_temp_c": "EIDOS_GPU_MAX_TEMP_C",
        }
        values: Dict[str, float] = {}
        for name, env_name in env_map.items():
            raw = os.environ.get(env_name, data.get(name))
            if raw is None or raw == "":
                continue
            try:
                values[name] = float(raw)
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid GPU threshold %s=%r", name, raw)
        return cls(**values) if values else cls()


@dataclass
class GpuProbe:
    ok: bool = False
    error: Optional[str] = None
    memory_used_mb: Optional[float] = None
    memory_total_mb: Optional[float] = None
    temperature_c: Optional[float] = None
    power_draw_w: Optional[float] = None
    utilization_pct: Optional[float] = None
    power_limit_w: Optional[float] = None
    raw: Optional[str] = None

    @property
    def memory_free_mb(self) -> Optional[float]:
        if self.memory_used_mb is None or self.memory_total_mb is None:
            return None
        return self.memory_total_mb - self.memory_used_mb

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["memory_free_mb"] = self.memory_free_mb
        return data


def resolve_nvidia_smi_bin(explicit: Optional[str] = None) -> Optional[str]:
    """Locate nvidia-smi; explicit arg and env win so tests can stub it."""
    candidate = explicit or os.environ.get("EIDOS_NVIDIA_SMI_BIN") or shutil.which("nvidia-smi")
    if candidate and (os.path.isabs(candidate) or os.sep in candidate):
        return candidate if os.path.exists(candidate) else None
    return candidate


def probe(nvidia_smi_bin: Optional[str] = None, timeout: float = 10.0) -> GpuProbe:
    """Run one read-only nvidia-smi query and parse the first GPU row."""
    binary = resolve_nvidia_smi_bin(nvidia_smi_bin)
    if not binary:
        return GpuProbe(ok=False, error="nvidia-smi not found")
    cmd = [
        binary,
        "--query-gpu=" + ",".join(QUERY_FIELDS),
        "--format=csv,noheader,nounits",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # missing binary, timeout, permission, ...
        return GpuProbe(ok=False, error=f"nvidia-smi failed: {exc}")
    if result.returncode != 0:
        return GpuProbe(ok=False, error=f"nvidia-smi exited {result.returncode}: {result.stderr.strip()}")
    line = (result.stdout or "").strip().splitlines()[0] if result.stdout.strip() else ""
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != len(QUERY_FIELDS):
        return GpuProbe(ok=False, error=f"unparseable nvidia-smi output: {line!r}", raw=line)
    try:
        used, total, temp, power, util, limit = (float(p) for p in parts)
    except ValueError:
        return GpuProbe(ok=False, error=f"unparseable nvidia-smi output: {line!r}", raw=line)
    return GpuProbe(
        ok=True,
        memory_used_mb=used,
        memory_total_mb=total,
        temperature_c=temp,
        power_draw_w=power,
        utilization_pct=util,
        power_limit_w=limit,
        raw=line,
    )


def evaluate(probe_result: GpuProbe, thresholds: Optional[GpuThresholds] = None) -> Tuple[bool, List[str]]:
    """Decide admission for one probe. Any doubt denies (fail closed)."""
    t = thresholds or GpuThresholds()
    if not probe_result.ok:
        return False, [f"gpu probe failed (fail closed): {probe_result.error or 'unknown error'}"]
    reasons: List[str] = []
    total = probe_result.memory_total_mb or 0.0
    used = probe_result.memory_used_mb or 0.0
    if total > 0 and used / total * 100.0 >= t.max_vram_used_pct:
        reasons.append(
            f"VRAM used {used:.0f}/{total:.0f} MB ({used / total * 100.0:.1f}%) >= {t.max_vram_used_pct:.0f}%"
        )
    free = probe_result.memory_free_mb
    if free is not None and free < t.min_free_mb:
        reasons.append(f"free VRAM {free:.0f} MB < {t.min_free_mb:.0f} MB minimum")
    if probe_result.temperature_c is not None and probe_result.temperature_c >= t.max_temp_c:
        reasons.append(f"GPU temperature {probe_result.temperature_c:.0f}C >= {t.max_temp_c:.0f}C")
    # Utilization and power draw are deliberately not admission signals:
    # the hardware caps both, and a saturated GPU is normal full use.
    return (not reasons), reasons


def disabled_via_env() -> bool:
    return os.environ.get("EIDOS_GPU_GOVERNOR_DISABLED", "").strip() in ("1", "true", "True")


def resolve_lock_path(explicit: Optional[str] = None) -> str:
    """Legacy lock path, kept for callers that still pass one.

    Admission is probe-only now (no cross-process lock), so this path is
    unused by the governor itself.
    """
    if explicit:
        return explicit
    env_path = os.environ.get("EIDOS_GPU_LOCK_FILE")
    if env_path:
        return env_path
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return os.path.join(runtime, "eidos", "gpu.lock")
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, "eidos", "gpu.lock")


class GpuGovernor:
    """Probe-only GPU admission; concurrent holders are allowed.

    ``acquire`` checks VRAM/temperature headroom once and either admits
    or raises ``GpuAdmissionDenied``. It takes no lock, so any number of
    jobs may run concurrently while headroom passes. ``lock_path`` and
    ``acquire_timeout`` are accepted for backward compatibility and
    ignored.
    """

    def __init__(
        self,
        thresholds: Optional[GpuThresholds] = None,
        lock_path: Optional[str] = None,
        nvidia_smi_bin: Optional[str] = None,
        acquire_timeout: float = 30.0,
    ):
        self.thresholds = thresholds or GpuThresholds.from_config()
        self.lock_path = resolve_lock_path(lock_path)
        self.nvidia_smi_bin = nvidia_smi_bin
        self.acquire_timeout = acquire_timeout
        # Depth is instance state (not thread-local) so a lease taken on
        # one thread (e.g. inference) can be released from another (e.g.
        # the gateway's asyncio.to_thread release). It only tracks how
        # many admissions this instance handed out, for logging; it
        # never blocks.
        self._state_lock = threading.Lock()
        self._depth = 0
        self._holder_label: Optional[str] = None

    # -- admission ---------------------------------------------------------
    def probe(self) -> GpuProbe:
        return probe(nvidia_smi_bin=self.nvidia_smi_bin)

    def check(self) -> Tuple[bool, List[str], GpuProbe]:
        """Probe + thresholds only (no lock). Disabled governor admits."""
        if disabled_via_env():
            return True, [], GpuProbe(ok=True, error="governor disabled via EIDOS_GPU_GOVERNOR_DISABLED")
        result = self.probe()
        admitted, reasons = evaluate(result, self.thresholds)
        return admitted, reasons, result

    def admit(self) -> Tuple[bool, List[str]]:
        admitted, reasons, _ = self.check()
        return admitted, reasons

    # -- admission ---------------------------------------------------------
    def acquire(self, label: str, timeout: Optional[float] = None) -> None:
        """Admit ``label`` if the GPU passes the hard stops, else raise.

        Probe-only: no lock is taken and ``timeout`` is ignored (kept for
        API compatibility), so concurrent jobs are admitted together
        whenever VRAM/temperature headroom passes at launch.
        """
        if not disabled_via_env():
            admitted, reasons, probe_result = self.check()
            if not admitted:
                raise GpuAdmissionDenied(reasons, probe=probe_result)
        with self._state_lock:
            self._depth += 1
            self._holder_label = label
        logger.info("GPU governor admitted %s (pid %s)", label, os.getpid())

    def release(self, label: Optional[str] = None) -> None:
        with self._state_lock:
            if self._depth > 0:
                self._depth -= 1
            if self._depth == 0:
                self._holder_label = None
        logger.info("GPU governor released %s", label or self._holder_label)

    @contextmanager
    def admission(self, label: str, timeout: Optional[float] = None) -> Iterator[None]:
        self.acquire(label, timeout=timeout)
        try:
            yield
        finally:
            self.release(label)

_default_governor: Optional[GpuGovernor] = None
_default_lock = threading.Lock()


def default_governor() -> GpuGovernor:
    global _default_governor
    if _default_governor is None:
        with _default_lock:
            if _default_governor is None:
                _default_governor = GpuGovernor()
    return _default_governor


@contextmanager
def gpu_admission(label: str, timeout: Optional[float] = None) -> Iterator[None]:
    """Module-level convenience over the shared default governor."""
    governor = default_governor()
    governor.acquire(label, timeout=timeout)
    try:
        yield
    finally:
        governor.release(label)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["probe"]:
        print("usage: python -m eidos.models.gpu_governor probe", file=sys.stderr)
        return 2
    governor = GpuGovernor()
    admitted, reasons, probe_result = governor.check()
    print(json.dumps({
        "admit": admitted,
        "reasons": reasons,
        "thresholds": asdict(governor.thresholds),
        "probe": probe_result.to_dict(),
    }, indent=2))
    return 0 if admitted else 1


if __name__ == "__main__":
    raise SystemExit(main())

