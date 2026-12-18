"""Helpers for interactive sudo via SUDO_ASKPASS (password never enters agent context)."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Dict, Mapping, Optional

_ASKPASS_BASENAME = "eidos-sudo-askpass"
_SUDO_NONINTERACTIVE = re.compile(
    r"(?:^|[;&|]\s*|\s)sudo(?:\s+-[^;\s|&]+)*\s+(?:-n\b|--non-interactive\b)",
)
_SUDO_STDIN_PASS = re.compile(
    r"(?:^|[;&|]\s*|\s)sudo(?:\s+-[^;\s|&]+)*\s+(?:-S\b|--stdin\b)",
)
_SUDO_TOKEN = re.compile(r"(?:^|[;&|]\s*|\s)sudo\b")


def command_wants_sudo_askpass(command: str) -> bool:
    """True when a host shell command may prompt for a sudo password via askpass."""
    text = command.strip()
    if not text:
        return False
    if _SUDO_STDIN_PASS.search(text):
        return False
    if _SUDO_NONINTERACTIVE.search(text):
        return False
    return _SUDO_TOKEN.search(text) is not None


def ensure_sudo_askpass_flag(command: str) -> str:
    """Insert ``sudo -A`` when askpass is used so sudo invokes SUDO_ASKPASS without a TTY."""
    if not command_wants_sudo_askpass(command):
        return command
    if re.search(r"\bsudo(?:\s+-[^\s;|&]+)*\s+-A\b", command) or re.search(r"\bsudo\s+-A\b", command):
        return command
    return re.sub(r"\bsudo\b", "sudo -A", command)


def askpass_wrapper_path() -> Path:
    return Path.home() / ".eidos" / "bin" / _ASKPASS_BASENAME


def ensure_askpass_wrapper() -> str:
    """Install or refresh ~/.eidos/bin/eidos-sudo-askpass. Returns absolute path."""
    wrapper = askpass_wrapper_path()
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    body = f'#!/bin/sh\nexec "{python}" -m eidos.ui.sudo_askpass "$@"\n'
    try:
        existing = wrapper.read_text(encoding="utf-8") if wrapper.is_file() else ""
    except OSError:
        existing = ""
    if existing != body:
        wrapper.write_text(body, encoding="utf-8")
        wrapper.chmod(0o700)
    return str(wrapper)


def merge_sudo_askpass_for_command(
    command: str,
    base: Optional[Mapping[str, str]] = None,
    *,
    enabled: bool = True,
) -> Dict[str, str]:
    """Build child process environment for a host shell command."""
    env = dict(base if base is not None else os.environ)
    if enabled and command_wants_sudo_askpass(command):
        env["SUDO_ASKPASS"] = ensure_askpass_wrapper()
    else:
        env.pop("SUDO_ASKPASS", None)
    return env