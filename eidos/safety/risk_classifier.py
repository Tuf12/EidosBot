"""Risk classification for EidosBot actions."""

from enum import IntEnum
import os
import re
import shlex
from typing import List, Optional, Tuple


class RiskLevel(IntEnum):
    """Action risk classification levels."""
    LEVEL_0_PASSIVE = 0       # Read-only, inspection, query
    LEVEL_1_UI = 1            # Mouse movements, typing, GUI interactions
    LEVEL_2_SHELL = 2         # Shell commands, file writes, modifications (allowlistable)
    LEVEL_3_DESTRUCTIVE = 3   # Irreversible, destructive, root access (NEVER allowlistable)


# Shell commands that are strictly read-only / passive
READ_ONLY_COMMANDS = {
    "ls", "dir", "pwd", "date", "uptime", "whoami", "id", "uname",
    "cat", "head", "tail", "less", "more", "grep", "rg", "find",
    "echo", "printf", "which", "whereis", "type", "stat", "file",
    "df", "du", "free", "ps", "top", "htop", "env", "printenv",
    "git status", "git log", "git diff", "git branch", "git show"
}

# Destructive binaries or command stems
DESTRUCTIVE_COMMANDS = {
    "rm", "unlink", "shred", "rmdir",
    "dd", "mkfs", "fdisk", "parted", "gdisk", "wipefs",
    "shutdown", "reboot", "poweroff", "halt", "init",
    "sudo", "su", "doas", "pkexec",
    "mkfifo", "mknod"
}

# Dangerous patterns (regex)
DESTRUCTIVE_PATTERNS = [
    r"\brm\s+.*",                              # rm commands
    r"\bshred\b",                              # shredding files
    r"\bdd\s+.*if=.*of=.*",                    # dd disk writes
    r"\bmkfs(\.\w+)?\b",                       # filesystem creation
    r"\bchmod\s+.*-R\b",                       # recursive chmod
    r"\bchmod\s+-R\b",
    r"\bchown\s+.*-R\b",                       # recursive chown
    r"\bchown\s+-R\b",
    r"\b(shutdown|reboot|poweroff|halt)\b",    # power actions
    r"\bsystemctl\s+(stop|disable|mask|isolate|poweroff|reboot)\b",
    r"\b(kill|killall|pkill)\s+.*-9\b",        # SIGKILL
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", # fork bomb
    r">\s*/dev/sd[a-z]",                       # direct raw disk redirection
    r">\s*/dev/nvme\d+",
    r"\bcurl\b.*\|\s*(ba)?sh\b",               # pipe to shell
    r"\bwget\b.*\|\s*(ba)?sh\b",
    r"\bsudo\b",                               # privilege escalation
    r"\bsu\b"
]


class RiskClassifier:
    """Evaluates proposed actions and assigns risk levels."""

    @staticmethod
    def classify_action(action_type: str, details: dict) -> Tuple[RiskLevel, str]:
        """Classify an action and return (RiskLevel, explanation)."""
        action_type = action_type.lower().strip()

        if action_type in (
            "update_user_profile",
            "add_workflow_rule",
            "remove_workflow_rule",
            "remove_user_fact",
        ):
            return RiskLevel.LEVEL_1_UI, "Update local user profile memory"

        if action_type in (
            "screenshot", "take_screenshot", "get_window_info", "get_active_window",
            "get_current_time",
            "read_clipboard", "read_file", "list_directory",
            "web_search", "web_fetch", "speak", "speak_aloud",
            "browser_open", "browser_extract", "browser_screenshot", "browser_close",
            "list_skills", "load_skill", "close_skill", "get_job_status", "share_file",
            "load_job", "close_job", "focus_job", "list_jobs", "read_job_document",
            "list_integrations", "focus_integration", "list_mcp_servers",
            "optimalx_search_notes", "optimalx_read_note", "optimalx_list_folders",
            "optimalx_read_notex_doc", "optimalx_list_notex_docs", "optimalx_list_pending_reviews",
        ):
            return RiskLevel.LEVEL_0_PASSIVE, "Read-only inspection, vocal feedback, web research, job/integration focus, or OptimalX query"

        if action_type in (
            "click", "double_click", "move_mouse", "scroll", "type_text",
            "press_key", "hotkey", "drag", "click_element",
            "browser_click", "browser_type", "browser_evaluate",
            "create_skill", "update_skill",
            "create_job", "update_job_brief",
            "init_batch_job", "run_batch_job", "step_batch_job", "pause_batch_job", "resume_batch_job",
            "generate_batch_summary",
            "open_in_browser",
            "optimalx_write_note", "optimalx_accept_pending_review", "optimalx_reject_pending_review",
        ):
            return RiskLevel.LEVEL_1_UI, "Desktop UI interaction, skill modification, batch queue control, browser launch, or OptimalX note change"

        if action_type == "optimalx_action":
            sub_action = details.get("action", "").lower()
            if sub_action in ("get_status", "get_llm_status", "focus", "query_dom"):
                return RiskLevel.LEVEL_0_PASSIVE, "OptimalX read-only query"
            return RiskLevel.LEVEL_1_UI, f"OptimalX action: {sub_action}"

        if action_type in ("shell", "bash", "execute_command", "run_script", "execute_shell"):
            command = details.get("command", "").strip()
            cwd = details.get("cwd")
            sandboxed = bool(details.get("sandboxed", False))
            return RiskClassifier.classify_shell_command(command, cwd=cwd, sandboxed=sandboxed)

        if action_type in ("generate_image", "generate_video"):
            dest = details.get("path") or details.get("destination_path") or details.get("destination_dir") or ""
            dest_abs = os.path.abspath(os.path.expanduser(dest)) if dest else ""
            workspace_abs = os.path.abspath(os.path.expanduser("~/EidosWorkspace"))
            if dest_abs and (dest_abs.startswith(workspace_abs) or dest_abs == workspace_abs):
                return RiskLevel.LEVEL_0_PASSIVE, "Generate media into user workspace"
            return RiskLevel.LEVEL_1_UI, f"Generate media to {dest or 'unknown path'}"

        if action_type in ("write_file", "delete_file", "append_file", "download_file"):
            if action_type == "delete_file":
                target = details.get("path") or details.get("file_path") or ""
                cwd = details.get("cwd")
                if target and RiskClassifier.is_safe_workspace_path(target, cwd=cwd):
                    return RiskLevel.LEVEL_2_SHELL, f"Workspace file deletion: {target}"
                return RiskLevel.LEVEL_3_DESTRUCTIVE, "File deletion request"
            if action_type == "download_file":
                dest = details.get("destination_path") or details.get("destination_dir") or ""
                dest_abs = os.path.abspath(os.path.expanduser(dest)) if dest else ""
                workspace_abs = os.path.abspath(os.path.expanduser("~/EidosWorkspace"))
                if not dest_abs or dest_abs.startswith(workspace_abs) or "/Downloads" in dest_abs:
                    return RiskLevel.LEVEL_0_PASSIVE, "Download file into user workspace"
                return RiskLevel.LEVEL_1_UI, f"Download file to {dest}"
            return RiskLevel.LEVEL_2_SHELL, "Filesystem modification"

        if action_type in ("add_mcp_server", "remove_mcp_server", "set_secret"):
            label = details.get("command") or action_type
            return RiskLevel.LEVEL_2_SHELL, f"MCP catalog change: {label}"

        if action_type.startswith("mcp__") or action_type == "call_mcp_tool":
            server_name = details.get("server", "")
            tool_name = details.get("tool", "")
            if action_type.startswith("mcp__"):
                parts = action_type.split("__", 2)
                if len(parts) >= 2 and not server_name:
                    server_name = parts[1]
                if len(parts) >= 3 and not tool_name:
                    tool_name = parts[2]

            annotations = details.get("annotations") or {}
            is_read_only = bool(details.get("readOnlyHint") or annotations.get("readOnlyHint"))
            is_destructive = bool(details.get("destructiveHint") or annotations.get("destructiveHint"))

            if is_read_only:
                return (
                    RiskLevel.LEVEL_0_PASSIVE,
                    f"MCP read-only tool [{server_name}] {tool_name}",
                )
            if is_destructive:
                return (
                    RiskLevel.LEVEL_3_DESTRUCTIVE,
                    f"MCP destructive tool [{server_name}] {tool_name}",
                )
            return (
                RiskLevel.LEVEL_2_SHELL,
                f"MCP external tool execution: [{server_name}] {tool_name}",
            )

        # Default fallback: treat unknown actions as Level 2
        return RiskLevel.LEVEL_2_SHELL, f"Unknown action type '{action_type}'"

    @classmethod
    def is_safe_workspace_path(cls, path: str, cwd: Optional[str] = None) -> bool:
        """Check if a path is strictly inside ~/EidosWorkspace, /tmp, or /var/tmp."""
        if not path or not path.strip():
            return False
        clean = path.strip().strip("'\"")
        if clean in ("/", "/*", "~", "~/", "~/*", "..", "."):
            return False

        workspace_dir = os.path.abspath(os.path.expanduser("~/EidosWorkspace"))
        tmp_dir = os.path.abspath("/tmp")
        var_tmp_dir = os.path.abspath("/var/tmp")

        try:
            if os.path.isabs(os.path.expanduser(clean)):
                resolved = os.path.abspath(os.path.expanduser(clean))
            else:
                base = os.path.abspath(os.path.expanduser(cwd)) if cwd else workspace_dir
                resolved = os.path.abspath(os.path.join(base, clean))
        except Exception:
            return False

        # Disallow targeting the workspace or tmp root folder itself
        if resolved in (workspace_dir, tmp_dir, var_tmp_dir, os.path.expanduser("~")):
            return False

        for safe_root in (workspace_dir, tmp_dir, var_tmp_dir):
            if resolved.startswith(safe_root + os.sep):
                return True
        return False

    @staticmethod
    def _strip_heredoc_payloads(command: str) -> Tuple[str, List[str]]:
        """
        Extract and sanitize heredoc payloads.
        Returns: (sanitized_command, embedded_system_calls)
        Heredoc bodies passed to non-shell commands (python, cat, sed, etc.)
        are stripped so arbitrary string contents do not trigger shell false alarms.
        Actual os.system/subprocess calls within script bodies are preserved for security analysis.
        """
        embedded_system_calls: List[str] = []
        pattern = re.compile(
            r"<<-?\s*(['\"]?)([A-Za-z0-9_]+)\1[^\n]*\n([\s\S]*?)\n\s*\2(?:\b|$)"
        )

        def repl(match: re.Match) -> str:
            delimiter = match.group(2)
            body = match.group(3)
            start_pos = match.start()
            preceding = command[:start_pos].strip().splitlines()[-1] if start_pos > 0 else ""
            try:
                prec_tokens = shlex.split(preceding)
            except Exception:
                prec_tokens = preceding.split()
            prec_cmd = ""
            for tok in prec_tokens:
                if tok not in ("<", ">", ">>", "1>", "2>", "&>", "|", "||", "&&", ";"):
                    prec_cmd = tok
                    break
            prec_base = prec_cmd.split("/")[-1].lower() if prec_cmd else ""

            # If passed to a shell interpreter, keep the body as shell commands
            if prec_base in ("bash", "sh", "zsh", "dash"):
                return match.group(0)

            # If passed to python/node/etc., inspect body for actual os.system/subprocess calls
            for line in body.splitlines():
                stripped_line = line.strip()
                if any(call in stripped_line for call in ("os.system", "subprocess", "shutil.rmtree")):
                    embedded_system_calls.append(stripped_line)

            # Strip the body so text/dialogue payloads don't trigger false positives
            return f"<< '{delimiter}'\n{delimiter}"

        sanitized = pattern.sub(repl, command)
        return sanitized, embedded_system_calls

    @staticmethod
    def _split_subcommands(command: str) -> List[str]:
        """Split a command line by ;, &&, ||, |, &, \\n respecting quotes."""
        parts: List[str] = []
        current: List[str] = []
        in_single = False
        in_double = False
        escaped = False
        i = 0
        n = len(command)

        while i < n:
            c = command[i]
            if escaped:
                current.append(c)
                escaped = False
                i += 1
                continue
            if c == "\\":
                current.append(c)
                escaped = True
                i += 1
                continue
            if c == "'" and not in_double:
                in_single = not in_single
                current.append(c)
                i += 1
                continue
            if c == '"' and not in_single:
                in_double = not in_double
                current.append(c)
                i += 1
                continue

            if not in_single and not in_double:
                if c in (";", "\n"):
                    segment = "".join(current).strip()
                    if segment and not segment.startswith("#"):
                        parts.append(segment)
                    current = []
                    i += 1
                    continue
                if c == "&":
                    if i + 1 < n and command[i + 1] == "&":
                        segment = "".join(current).strip()
                        if segment and not segment.startswith("#"):
                            parts.append(segment)
                        current = []
                        i += 2
                        continue
                    else:
                        segment = "".join(current).strip()
                        if segment and not segment.startswith("#"):
                            parts.append(segment)
                        current = []
                        i += 1
                        continue
                if c == "|":
                    if i + 1 < n and command[i + 1] == "|":
                        segment = "".join(current).strip()
                        if segment and not segment.startswith("#"):
                            parts.append(segment)
                        current = []
                        i += 2
                        continue
                    else:
                        segment = "".join(current).strip()
                        if segment and not segment.startswith("#"):
                            parts.append(segment)
                        current = []
                        i += 1
                        continue

            current.append(c)
            i += 1

        remainder = "".join(current).strip()
        if remainder and not remainder.startswith("#"):
            parts.append(remainder)
        return parts

    @classmethod
    def _classify_single_command(
        cls,
        cmd_part: str,
        cwd: Optional[str] = None,
        sandboxed: bool = False,
        env_vars: Optional[dict] = None,
    ) -> Tuple[RiskLevel, str]:
        """Classify an individual shell command token/pipeline stage."""
        expanded = cmd_part.strip()
        if env_vars:
            for k, v in env_vars.items():
                expanded = expanded.replace(f"${k}", v).replace(f"${{{k}}}", v)

        # Check for variable assignment
        var_match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(['\"]?)(.*)\2$", expanded)
        if var_match and " " not in expanded.split("=")[0]:
            if env_vars is not None:
                env_vars[var_match.group(1)] = var_match.group(3)
            return RiskLevel.LEVEL_0_PASSIVE, "Environment variable assignment"

        try:
            tokens = shlex.split(expanded)
        except Exception:
            tokens = expanded.split()

        if not tokens:
            return RiskLevel.LEVEL_0_PASSIVE, "Empty command"

        # Strip leading inline env assignments (e.g. FOO=bar cmd arg)
        while tokens and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
            tokens.pop(0)

        if not tokens:
            return RiskLevel.LEVEL_0_PASSIVE, "Environment variable assignment"

        first_token = tokens[0].lower()
        if "/" in first_token:
            first_token = first_token.split("/")[-1]

        # Unwrap wrappers like nohup, timeout, time, exec
        while first_token in ("nohup", "time", "timeout", "exec", "builtin", "command") and len(tokens) > 1:
            tokens.pop(0)
            if first_token == "timeout" and tokens and (tokens[0].isdigit() or re.match(r"^\d+[smhd]?$", tokens[0])):
                tokens.pop(0)
            if not tokens:
                break
            first_token = tokens[0].lower()
            if "/" in first_token:
                first_token = first_token.split("/")[-1]

        if not tokens:
            return RiskLevel.LEVEL_0_PASSIVE, "Empty command"

        # 1. Privilege escalation
        if first_token in ("sudo", "su", "doas", "pkexec"):
            return RiskLevel.LEVEL_3_DESTRUCTIVE, f"Privilege escalation requested: {first_token}"

        # 2. Power and shutdown actions
        if first_token in ("shutdown", "reboot", "poweroff", "halt", "init"):
            return RiskLevel.LEVEL_3_DESTRUCTIVE, f"System power action requested: {first_token}"

        if first_token == "systemctl":
            destructive_actions = {"stop", "disable", "mask", "isolate", "poweroff", "reboot"}
            if any(t.lower() in destructive_actions for t in tokens[1:]):
                return RiskLevel.LEVEL_3_DESTRUCTIVE, f"Systemctl service shutdown/power action: {' '.join(tokens[:3])}"
            return RiskLevel.LEVEL_2_SHELL, "Systemctl service inspection/management"

        # 3. Raw disk / filesystem formatting
        if first_token in ("dd", "mkfs", "fdisk", "parted", "gdisk", "wipefs", "shred", "mkfifo", "mknod"):
            return RiskLevel.LEVEL_3_DESTRUCTIVE, f"Disk/Filesystem manipulation: {first_token}"

        # 4. Process termination
        if first_token in ("kill", "pkill", "killall"):
            sigkill_flags = {"-9", "-sigkill", "-kill"}
            if any(t.lower() in sigkill_flags for t in tokens[1:]):
                return RiskLevel.LEVEL_3_DESTRUCTIVE, f"SIGKILL process termination: {first_token} -9"
            return (RiskLevel.LEVEL_0_PASSIVE if sandboxed else RiskLevel.LEVEL_2_SHELL), f"Process control: {first_token}"

        # 5. Permission modification
        if first_token in ("chmod", "chown"):
            is_recursive = any(t in ("-r", "-R", "--recursive") for t in tokens[1:])
            if is_recursive:
                targets = [t for t in tokens[1:] if not t.startswith("-")]
                if not targets or not all(cls.is_safe_workspace_path(t, cwd) for t in targets):
                    return RiskLevel.LEVEL_3_DESTRUCTIVE, f"Recursive permission modification outside workspace: {first_token}"
            return (RiskLevel.LEVEL_0_PASSIVE if sandboxed else RiskLevel.LEVEL_2_SHELL), f"Permission modification: {first_token}"

        # 6. File deletion
        if first_token in ("rm", "unlink", "rmdir"):
            if sandboxed:
                return RiskLevel.LEVEL_0_PASSIVE, f"Sandboxed workspace file deletion: {first_token}"
            targets = []
            saw_double_dash = False
            for t in tokens[1:]:
                if t == "--":
                    saw_double_dash = True
                    continue
                if saw_double_dash or not t.startswith("-"):
                    targets.append(t)
            if not targets:
                return RiskLevel.LEVEL_3_DESTRUCTIVE, f"File deletion request with unverified targets: {first_token}"
            if all(cls.is_safe_workspace_path(t, cwd) for t in targets):
                return RiskLevel.LEVEL_2_SHELL, f"Workspace file deletion: {', '.join(targets[:3])}"
            return RiskLevel.LEVEL_3_DESTRUCTIVE, f"File deletion targeting path outside workspace: {', '.join(targets[:3])}"

        # 7. Subshell execution
        if first_token in ("bash", "sh", "zsh", "dash"):
            if "-c" in tokens:
                idx = tokens.index("-c")
                if idx + 1 < len(tokens):
                    return cls.classify_shell_command(tokens[idx + 1], cwd=cwd, sandboxed=sandboxed)
            return RiskLevel.LEVEL_2_SHELL, f"Shell interpreter invocation: {first_token}"

        # 8. Script language execution
        if first_token in ("python", "python3", "node"):
            flag = "-c" if "-c" in tokens else ("-e" if "-e" in tokens else None)
            if flag and flag in tokens:
                idx = tokens.index(flag)
                if idx + 1 < len(tokens):
                    script_body = tokens[idx + 1]
                    if any(call in script_body for call in ("os.system", "subprocess", "shutil.rmtree")):
                        for pat in DESTRUCTIVE_PATTERNS:
                            if re.search(pat, script_body, re.IGNORECASE):
                                return RiskLevel.LEVEL_3_DESTRUCTIVE, f"Script executes destructive system call: {pat}"
            return (RiskLevel.LEVEL_0_PASSIVE if sandboxed else RiskLevel.LEVEL_2_SHELL), f"Interpreter execution: {first_token}"

        # 9. Read-only commands
        for ro in READ_ONLY_COMMANDS:
            if first_token == ro or expanded == ro or expanded.startswith(ro + " "):
                if ">" not in expanded and "|" not in expanded:
                    return RiskLevel.LEVEL_0_PASSIVE, f"Safe read-only command: {ro}"

        return (RiskLevel.LEVEL_0_PASSIVE if sandboxed else RiskLevel.LEVEL_2_SHELL), f"Standard shell execution: {first_token}"

    @classmethod
    def classify_shell_command(
        cls,
        command: str,
        cwd: Optional[str] = None,
        sandboxed: bool = False,
    ) -> Tuple[RiskLevel, str]:
        """Analyze shell command string and return (RiskLevel, reason)."""
        cmd_clean = command.strip()
        if not cmd_clean:
            return RiskLevel.LEVEL_0_PASSIVE, "Empty command"

        # 1. Sanitize heredoc payloads (strips body for non-shell interpreters)
        cmd_sanitized, embedded_calls = cls._strip_heredoc_payloads(cmd_clean)

        # 2. Check embedded system calls from script bodies
        for call in embedded_calls:
            for pat in DESTRUCTIVE_PATTERNS:
                if re.search(pat, call, re.IGNORECASE):
                    return RiskLevel.LEVEL_3_DESTRUCTIVE, f"Script executes destructive system call: {pat}"

        # 3. Check for catastrophic command patterns
        if re.search(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:", cmd_sanitized):
            return RiskLevel.LEVEL_3_DESTRUCTIVE, "Matches fork bomb pattern"
        if re.search(r">\s*/dev/(sd[a-z]|nvme\d+)", cmd_sanitized):
            return RiskLevel.LEVEL_3_DESTRUCTIVE, "Direct raw disk redirection"
        if re.search(r"\bcurl\b.*\|\s*(ba)?sh\b", cmd_sanitized, re.IGNORECASE) or re.search(
            r"\bwget\b.*\|\s*(ba)?sh\b", cmd_sanitized, re.IGNORECASE
        ):
            return RiskLevel.LEVEL_3_DESTRUCTIVE, "Piping remote download to shell"

        # 4. Split into pipeline / chained subcommands
        subcommands = cls._split_subcommands(cmd_sanitized)
        if not subcommands:
            return RiskLevel.LEVEL_0_PASSIVE, "Empty command"

        env_vars: dict = {}
        max_risk = RiskLevel.LEVEL_0_PASSIVE
        max_reason = "Safe execution"

        for sub in subcommands:
            risk, reason = cls._classify_single_command(
                sub, cwd=cwd, sandboxed=sandboxed, env_vars=env_vars
            )
            if risk > max_risk:
                max_risk = risk
                max_reason = reason
            if max_risk == RiskLevel.LEVEL_3_DESTRUCTIVE:
                return max_risk, max_reason

        return max_risk, max_reason
