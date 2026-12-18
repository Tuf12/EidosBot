"""Graphical / TTY askpass helper invoked by sudo (SUDO_ASKPASS), not by the agent."""

from __future__ import annotations

import getpass
import os
import sys
from typing import Optional

_PROMPT_ENV = "EIDOS_SUDO_ASKPASS_PROMPT"


def _default_prompt(argv_prompt: str) -> str:
    if argv_prompt.strip():
        return argv_prompt.strip()
    return os.environ.get(_PROMPT_ENV, "Administrator privileges required for EidosBot")


def _prompt_via_getpass(prompt: str) -> Optional[str]:
    try:
        if sys.stdin.isatty():
            return getpass.getpass(f"{prompt}\nPassword: ")
    except (EOFError, KeyboardInterrupt):
        return None
    return None


def _prompt_via_qt(prompt: str) -> Optional[str]:
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import (
        QApplication,
        QDialog,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QVBoxLayout,
    )

    app = QApplication.instance()
    owns_app = app is None
    if owns_app:
        app = QApplication([sys.executable, "eidos-sudo-askpass"])

    dialog = QDialog()
    dialog.setWindowTitle("EidosBot — sudo password")
    dialog.setMinimumWidth(480)
    dialog.setWindowFlags(dialog.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)

    layout = QVBoxLayout(dialog)
    layout.setSpacing(12)
    layout.setContentsMargins(20, 20, 20, 20)

    header = QLabel(
        "<b>Sudo authentication</b><br>"
        "<span style='color:#6272a4;'>Your password is sent only to sudo on this machine — "
        "never to the AI or chat logs.</span>"
    )
    header.setWordWrap(True)
    layout.addWidget(header)

    prompt_label = QLabel(prompt)
    prompt_label.setWordWrap(True)
    prompt_label.setStyleSheet("color: #f8f8f2; font-size: 13px;")
    layout.addWidget(prompt_label)

    password = QLineEdit()
    password.setEchoMode(QLineEdit.EchoMode.Password)
    password.setPlaceholderText("Local user password")
    password.setStyleSheet(
        "background-color: #282a36; color: #f8f8f2; padding: 8px; "
        "border: 1px solid #44475a; border-radius: 4px;"
    )
    layout.addWidget(password)

    buttons = QHBoxLayout()
    cancel_btn = QPushButton("Cancel")
    ok_btn = QPushButton("Authenticate")
    ok_btn.setDefault(True)
    ok_btn.setStyleSheet("background-color: #50fa7b; color: #282a36; font-weight: bold; padding: 6px 14px;")
    cancel_btn.clicked.connect(dialog.reject)
    ok_btn.clicked.connect(dialog.accept)
    buttons.addStretch()
    buttons.addWidget(cancel_btn)
    buttons.addWidget(ok_btn)
    layout.addLayout(buttons)

    password.returnPressed.connect(dialog.accept)

    result: Optional[str] = None
    if dialog.exec() == QDialog.DialogCode.Accepted:
        text = password.text()
        if text:
            result = text

    password.clear()
    if owns_app and app is not None:
        app.quit()
    return result


def run_askpass(prompt: str) -> Optional[str]:
    display = os.environ.get("DISPLAY", "")
    if display.strip():
        try:
            return _prompt_via_qt(prompt)
        except Exception:
            pass
    return _prompt_via_getpass(prompt)


def main() -> int:
    argv_prompt = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else ""
    prompt = _default_prompt(argv_prompt)
    secret = run_askpass(prompt)
    if not secret:
        return 1
    # sudo reads password from stdout; avoid logging or extra output.
    sys.stdout.write(secret + "\n")
    sys.stdout.flush()
    secret = ""
    return 0


if __name__ == "__main__":
    raise SystemExit(main())