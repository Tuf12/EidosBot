"""PyQt6 Collapsible Artifacts and Shared Files pull-out widget and preview dialog for desktop status pill."""

import html
import logging
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import Qt, QUrl, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from eidos.ui.styles import GLOBAL_TOOLTIP_STYLE

logger = logging.getLogger(__name__)

TEXT_EXTENSIONS = {
    ".md", ".markdown", ".txt", ".json", ".csv", ".py", ".ts", ".tsx", ".js", ".jsx",
    ".yaml", ".yml", ".log", ".css", ".xml", ".toml", ".rst", ".sh", ".sql", ".ini",
    ".conf", ".cfg", ".env", ".diff", ".patch",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg"}
VIDEO_EXTENSIONS = {".mp4", ".m4v", ".webm", ".ogv", ".mov", ".mkv"}


def format_size(bytes_len: int) -> str:
    """Format byte size into human readable string."""
    if not bytes_len or bytes_len <= 0:
        return "0 B"
    if bytes_len < 1024:
        return f"{bytes_len} B"
    if bytes_len < 1024 * 1024:
        return f"{bytes_len / 1024:.1f} KB"
    return f"{bytes_len / (1024 * 1024):.1f} MB"


def file_kind_info(file_name: str, mime: str = "") -> Tuple[str, str]:
    """Return icon and kind description for a file."""
    ext = Path(file_name or "").suffix.lower()
    mime = (mime or "").lower()

    if ext in IMAGE_EXTENSIONS or mime.startswith("image/"):
        return "🖼️", "image"
    if ext in VIDEO_EXTENSIONS or mime.startswith("video/"):
        return "🎬", "video"
    if ext == ".md" or ext == ".markdown" or "markdown" in mime:
        return "📝", "markdown"
    if ext in (".py", ".ts", ".tsx", ".js", ".jsx", ".sh", ".sql", ".css", ".json", ".yaml", ".yml", ".toml", ".xml"):
        return "💻", "code"
    if ext in (".pdf", ".txt", ".csv", ".log", ".rst") or mime.startswith("text/"):
        return "📄", "document"
    return "📦", "file"


def is_file_readable(file_path: str) -> bool:
    """True if file is a readable text or markdown document."""
    ext = Path(file_path or "").suffix.lower()
    return ext in TEXT_EXTENSIONS or ext == ".pdf"


def extract_file_speech_text(file_path: str, file_name: str, max_chars: int = 25000) -> str:
    """Extract plain text suitable for Kokoro TTS read-aloud."""
    p = Path(os.path.expanduser(file_path or ""))
    if not p.is_file():
        return f"{file_name}. File not found on disk."
    ext = p.suffix.lower()
    if ext in IMAGE_EXTENSIONS or ext in VIDEO_EXTENSIONS:
        return f"{file_name}. This is a media file."

    try:
        raw = p.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return f"{file_name}. This file is empty."
        if len(raw) > max_chars:
            raw = raw[:max_chars].rsplit(" ", 1)[0] + "... Remaining content omitted."
        return f"{file_name}.\n\n{raw}"
    except Exception as exc:
        return f"Could not read {file_name}: {exc}"


def open_containing_folder(file_path: str) -> bool:
    """Open containing directory in native desktop file manager."""
    try:
        abs_target = os.path.abspath(os.path.expanduser(file_path or ""))
        folder = os.path.dirname(abs_target) if os.path.isfile(abs_target) else abs_target
        if not os.path.isdir(folder):
            logger.warning("Directory does not exist: %s", folder)
            return False

        if sys.platform.startswith("linux"):
            subprocess.Popen(
                ["xdg-open", folder],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        elif sys.platform == "darwin":
            subprocess.Popen(["open", folder], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        elif sys.platform == "win32":
            os.startfile(folder)
            return True
        return bool(QDesktopServices.openUrl(QUrl.fromLocalFile(folder)))
    except Exception as exc:
        logger.warning("Failed to open folder for %s: %s", file_path, exc)
        return False


class ArtifactPreviewDialog(QDialog):
    """Rich modal preview dialog for viewing markdown, code, images, and text artifacts."""

    signal_replay_tts = pyqtSignal(str)

    def __init__(self, record: Dict[str, Any], parent: Optional[QWidget] = None):
        super().__init__(parent)
        self.record = record
        self._init_ui()

    def _init_ui(self):
        name = str(self.record.get("name") or "Artifact")
        file_path = str(self.record.get("path") or "")
        mime = str(self.record.get("mime") or "")
        size = int(self.record.get("size") or 0)
        ext = Path(file_path or name).suffix.lower()

        self.setWindowTitle(f"EidosBot Artifact - {name}")
        self.setMinimumSize(700, 520)
        self.resize(760, 580)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setStyleSheet(
            f"QDialog {{ background-color: #1e1f29; color: #f8f8f2; }}\n{GLOBAL_TOOLTIP_STYLE}"
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # Header Row
        header_bar = QHBoxLayout()
        header_bar.setSpacing(10)

        icon_str, _ = file_kind_info(name, mime)
        icon_lbl = QLabel(icon_str)
        icon_lbl.setStyleSheet("font-size: 24px;")
        header_bar.addWidget(icon_lbl)

        info_box = QVBoxLayout()
        info_box.setSpacing(2)

        title_lbl = QLabel(name)
        title_lbl.setStyleSheet("font-size: 14px; font-weight: bold; color: #8be9fd;")
        info_box.addWidget(title_lbl)

        exists = os.path.isfile(file_path)
        sub_text = f"{format_size(size)} · {file_path}"
        if not exists:
            sub_text += " (missing on disk)"
        sub_lbl = QLabel(sub_text)
        sub_lbl.setStyleSheet(f"font-size: 11px; color: {'#ff5555' if not exists else '#6272a4'};")
        sub_lbl.setWordWrap(True)
        info_box.addWidget(sub_lbl)

        header_bar.addLayout(info_box, stretch=1)

        # Action Buttons
        btn_style = (
            "QPushButton { background-color: #282a36; color: #f8f8f2; "
            "border: 1px solid #44475a; border-radius: 6px; padding: 4px 10px; font-size: 11px; } "
            "QPushButton:hover { background-color: #44475a; color: #50fa7b; border-color: #50fa7b; } "
            "QPushButton:disabled { opacity: 0.3; color: #6272a4; }"
        )

        if exists and is_file_readable(file_path):
            self.btn_tts = QPushButton("🔊 Read Aloud")
            self.btn_tts.setStyleSheet(btn_style)
            self.btn_tts.setToolTip("Read aloud using Kokoro TTS")
            self.btn_tts.clicked.connect(self._on_read_aloud)
            header_bar.addWidget(self.btn_tts)

        self.btn_open = QPushButton("📂 Open in App")
        self.btn_open.setStyleSheet(btn_style)
        self.btn_open.setToolTip("Launch in desktop default application")
        self.btn_open.setEnabled(exists)
        self.btn_open.clicked.connect(self._on_open_app)
        header_bar.addWidget(self.btn_open)

        self.btn_folder = QPushButton("📁 Folder")
        self.btn_folder.setStyleSheet(btn_style)
        self.btn_folder.setToolTip("Open containing directory in file manager")
        self.btn_folder.setEnabled(exists)
        self.btn_folder.clicked.connect(self._on_open_folder)
        header_bar.addWidget(self.btn_folder)

        self.btn_copy = QPushButton("📋 Copy Path")
        self.btn_copy.setStyleSheet(btn_style)
        self.btn_copy.setToolTip("Copy file path to clipboard")
        self.btn_copy.clicked.connect(self._on_copy_path)
        header_bar.addWidget(self.btn_copy)

        self.btn_close = QPushButton("✕")
        self.btn_close.setStyleSheet(
            "QPushButton { background-color: #282a36; color: #ff5555; font-weight: bold; "
            "border: 1px solid #44475a; border-radius: 6px; padding: 4px 8px; font-size: 12px; } "
            "QPushButton:hover { background-color: #ff5555; color: white; }"
        )
        self.btn_close.clicked.connect(self.accept)
        header_bar.addWidget(self.btn_close)

        layout.addLayout(header_bar)

        # Content Area
        if not exists:
            missing_lbl = QLabel(f"File not found on disk at: {file_path}")
            missing_lbl.setStyleSheet("color: #ff5555; font-size: 13px; padding: 20px;")
            missing_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(missing_lbl, stretch=1)
            return

        if ext in IMAGE_EXTENSIONS:
            scroll = QScrollArea(self)
            scroll.setWidgetResizable(True)
            scroll.setStyleSheet("QScrollArea { background-color: #171821; border: 1px solid #44475a; border-radius: 8px; }")
            img_container = QWidget()
            img_layout = QVBoxLayout(img_container)
            img_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            img_lbl = QLabel()
            pix = QPixmap(file_path)
            if not pix.isNull():
                if pix.width() > 700 or pix.height() > 500:
                    pix = pix.scaled(700, 500, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
                img_lbl.setPixmap(pix)
            else:
                img_lbl.setText("Failed to load image preview.")
                img_lbl.setStyleSheet("color: #ff5555;")
            img_layout.addWidget(img_lbl)
            scroll.setWidget(img_container)
            layout.addWidget(scroll, stretch=1)

        elif ext in (".md", ".markdown"):
            browser = QTextBrowser(self)
            browser.setStyleSheet(
                "QTextBrowser { background-color: #171821; color: #f8f8f2; "
                "border: 1px solid #44475a; border-radius: 8px; padding: 14px; font-size: 13px; line-height: 1.5; }"
            )
            browser.setOpenExternalLinks(True)
            try:
                raw_text = Path(file_path).read_text(encoding="utf-8", errors="replace")
                browser.setMarkdown(raw_text)
            except Exception as exc:
                browser.setPlainText(f"Error reading file: {exc}")
            layout.addWidget(browser, stretch=1)

        elif ext in TEXT_EXTENSIONS:
            editor = QPlainTextEdit(self)
            editor.setReadOnly(True)
            editor.setStyleSheet(
                "QPlainTextEdit { background-color: #171821; color: #f8f8f2; "
                "border: 1px solid #44475a; border-radius: 8px; padding: 12px; "
                "font-family: monospace; font-size: 12px; }"
            )
            try:
                raw_text = Path(file_path).read_text(encoding="utf-8", errors="replace")
                editor.setPlainText(raw_text)
            except Exception as exc:
                editor.setPlainText(f"Error reading file: {exc}")
            layout.addWidget(editor, stretch=1)

        else:
            fallback = QLabel(
                f"Binary / media artifact ({mime or ext}).\n\n"
                "Click 'Open in App' to open with your system's default viewer or editor."
            )
            fallback.setStyleSheet("color: #6272a4; font-size: 13px; padding: 20px;")
            fallback.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(fallback, stretch=1)

    def _on_read_aloud(self):
        file_path = str(self.record.get("path") or "")
        name = str(self.record.get("name") or "File")
        text = extract_file_speech_text(file_path, name)
        self.signal_replay_tts.emit(text)

    def _on_open_app(self):
        file_path = str(self.record.get("path") or "")
        from eidos.ui.chat import open_chat_link
        open_chat_link(file_path)

    def _on_open_folder(self):
        file_path = str(self.record.get("path") or "")
        open_containing_folder(file_path)

    def _on_copy_path(self):
        file_path = str(self.record.get("path") or "")
        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(file_path)
            self.btn_copy.setText("✓ Copied")
            self.btn_copy.setToolTip("Path copied to clipboard!")


class SharedFilesPulloutWidget(QFrame):
    """Collapsible pull-out drawer displaying conversation artifacts and shared files."""

    signal_open_file = pyqtSignal(str)
    signal_open_folder = pyqtSignal(str)
    signal_preview_file = pyqtSignal(dict)
    signal_replay_tts = pyqtSignal(str)
    signal_copy_path = pyqtSignal(str)
    signal_count_changed = pyqtSignal(int)

    def __init__(self, parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._files: List[Dict[str, Any]] = []
        self._collapsed: bool = False
        self._active_playing_file_id: str = ""
        self.setObjectName("SharedFilesPullout")
        self._init_ui()

    def _init_ui(self):
        self.setStyleSheet(
            "QFrame#SharedFilesPullout { background-color: #21222c; border: 1px solid #44475a; "
            "border-radius: 8px; margin: 4px 2px; }"
        )
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # Header Toggle Button
        self.header_btn = QPushButton(self)
        self.header_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header_btn.setStyleSheet(
            "QPushButton { background-color: #282a36; color: #bd93f9; border: none; "
            "border-top-left-radius: 8px; border-top-right-radius: 8px; "
            "padding: 5px 10px; font-size: 11px; font-weight: bold; text-align: left; } "
            "QPushButton:hover { background-color: #383a59; color: #f8f8f2; }"
        )
        self.header_btn.clicked.connect(self.toggle_expanded)
        layout.addWidget(self.header_btn)

        # Scrollable File List Container
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll_area.setStyleSheet(
            "QScrollArea { background-color: transparent; border: none; } "
            "QScrollBar:vertical { background: #191a21; width: 8px; margin: 0; } "
            "QScrollBar::handle:vertical { background: #44475a; border-radius: 4px; min-height: 20px; } "
            "QScrollBar::handle:vertical:hover { background: #6272a4; }"
        )
        self.scroll_area.setMaximumHeight(160)

        self.list_container = QWidget()
        self.list_container.setStyleSheet("background-color: transparent;")
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(4, 2, 4, 4)
        self.list_layout.setSpacing(3)

        self.scroll_area.setWidget(self.list_container)
        layout.addWidget(self.scroll_area)

        # Initially hidden until files arrive
        self.setVisible(False)
        self._update_header()

    def _update_header(self):
        count = len(self._files)
        chevron = "▼" if not self._collapsed else "▶"
        noun = "artifact" if count == 1 else "artifacts"
        self.header_btn.setText(f"{chevron}  📦 Shared files ({count} {noun})")
        self.header_btn.setToolTip(
            f"{count} {noun} available in this conversation. Click to {'collapse' if not self._collapsed else 'expand'}."
        )

    def toggle_expanded(self):
        """Toggle expanded / collapsed drawer state."""
        self._collapsed = not self._collapsed
        self.scroll_area.setVisible(not self._collapsed)
        self._update_header()

    def expand(self):
        """Ensure pull-out drawer is expanded."""
        if self._collapsed:
            self._collapsed = False
            self.scroll_area.setVisible(True)
            self._update_header()

    def collapse(self):
        """Collapse drawer to header bar only."""
        if not self._collapsed:
            self._collapsed = True
            self.scroll_area.setVisible(False)
            self._update_header()

    def is_expanded(self) -> bool:
        return not self._collapsed

    def files_count(self) -> int:
        return len(self._files)

    def set_files(self, files: List[Dict[str, Any]]):
        """Populate widget with full list of shared files for current conversation."""
        self._files = list(files or [])
        self._rebuild_list()
        self.signal_count_changed.emit(len(self._files))
        self.setVisible(len(self._files) > 0)

    def add_file(self, file_record: Dict[str, Any]):
        """Add or update single file record and ensure drawer is visible."""
        file_id = file_record.get("id")
        existing_idx = next((i for i, f in enumerate(self._files) if f.get("id") == file_id), -1)
        if existing_idx >= 0:
            self._files[existing_idx] = file_record
        else:
            self._files.append(file_record)

        self._rebuild_list()
        self.signal_count_changed.emit(len(self._files))
        self.setVisible(True)
        # Auto-expand when a new file arrives
        self.expand()

    def clear_files(self):
        """Clear all files and hide drawer."""
        self._files = []
        self._rebuild_list()
        self.signal_count_changed.emit(0)
        self.setVisible(False)

    def _rebuild_list(self):
        """Reconstruct file cards inside list layout."""
        while self.list_layout.count():
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

        self._update_header()

        for rec in self._files:
            card = self._create_file_card(rec)
            self.list_layout.addWidget(card)

    def _create_file_card(self, rec: Dict[str, Any]) -> QWidget:
        name = str(rec.get("name") or "file")
        file_path = str(rec.get("path") or "")
        size = int(rec.get("size") or 0)
        note = str(rec.get("note") or "").strip()
        direction = str(rec.get("direction") or "bot")
        missing = bool(rec.get("missing")) or not os.path.isfile(file_path)
        mime = str(rec.get("mime") or "")

        card = QFrame(self.list_container)
        card.setStyleSheet(
            "QFrame { background-color: #1e1f29; border: 1px solid #44475a; border-radius: 6px; padding: 2px; } "
            "QFrame:hover { border-color: #bd93f9; }"
        )

        h_layout = QHBoxLayout(card)
        h_layout.setContentsMargins(6, 4, 6, 4)
        h_layout.setSpacing(6)

        # File kind icon
        icon_str, _ = file_kind_info(name, mime)
        icon_lbl = QLabel(icon_str)
        icon_lbl.setStyleSheet("font-size: 16px;")
        h_layout.addWidget(icon_lbl)

        # File info block
        info_layout = QVBoxLayout()
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.setSpacing(1)

        name_lbl = QLabel(name)
        name_lbl.setStyleSheet("font-size: 11px; font-weight: bold; color: #f8f8f2;")
        name_lbl.setToolTip(file_path)
        info_layout.addWidget(name_lbl)

        dir_str = "You sent" if direction == "user" else "From Eidos"
        size_str = format_size(size)
        sub_parts = [dir_str, size_str]
        if missing:
            sub_parts.append("<span style='color: #ff5555;'>missing on disk</span>")
        if note:
            sub_parts.append(html.escape(note))

        details_lbl = QLabel(" · ".join(sub_parts))
        details_lbl.setStyleSheet("font-size: 10px; color: #6272a4;")
        details_lbl.setTextFormat(Qt.TextFormat.RichText)
        info_layout.addWidget(details_lbl)

        h_layout.addLayout(info_layout, stretch=1)

        # Action Buttons
        btn_style = (
            "QPushButton { background-color: #282a36; color: #f8f8f2; "
            "border: 1px solid #44475a; border-radius: 4px; padding: 2px 6px; font-size: 11px; } "
            "QPushButton:hover { background-color: #44475a; color: #50fa7b; border-color: #50fa7b; } "
            "QPushButton:disabled { opacity: 0.3; color: #6272a4; }"
        )

        # 1. Read aloud button
        if is_file_readable(file_path) and not missing:
            btn_tts = QPushButton("🔊")
            btn_tts.setStyleSheet(btn_style)
            btn_tts.setToolTip("Read aloud with Kokoro TTS")
            btn_tts.clicked.connect(lambda _, p=file_path, n=name: self._speak_file(p, n))
            h_layout.addWidget(btn_tts)

        # 2. Preview button
        btn_view = QPushButton("👁️")
        btn_view.setStyleSheet(btn_style)
        btn_view.setToolTip("Preview artifact in dialog")
        btn_view.clicked.connect(lambda _, r=rec: self._preview_file(r))
        h_layout.addWidget(btn_view)

        # 3. Open in native app button
        btn_open = QPushButton("📂")
        btn_open.setStyleSheet(btn_style)
        btn_open.setToolTip("Open in default system application")
        btn_open.setEnabled(not missing)
        btn_open.clicked.connect(lambda _, p=file_path: self.signal_open_file.emit(p))
        h_layout.addWidget(btn_open)

        # 4. Containing folder button
        btn_folder = QPushButton("📁")
        btn_folder.setStyleSheet(btn_style)
        btn_folder.setToolTip("Show containing folder")
        btn_folder.setEnabled(not missing)
        btn_folder.clicked.connect(lambda _, p=file_path: self.signal_open_folder.emit(p))
        h_layout.addWidget(btn_folder)

        # 5. Copy path button
        btn_copy = QPushButton("📋")
        btn_copy.setStyleSheet(btn_style)
        btn_copy.setToolTip("Copy file path to clipboard")
        btn_copy.clicked.connect(lambda _, p=file_path, b=btn_copy: self._copy_path(p, b))
        h_layout.addWidget(btn_copy)

        return card

    def _speak_file(self, file_path: str, file_name: str):
        text = extract_file_speech_text(file_path, file_name)
        self.signal_replay_tts.emit(text)

    def _preview_file(self, record: Dict[str, Any]):
        self.signal_preview_file.emit(record)
        dialog = ArtifactPreviewDialog(record, parent=self)
        dialog.signal_replay_tts.connect(self.signal_replay_tts.emit)
        dialog.exec()

    def _copy_path(self, file_path: str, btn: QPushButton):
        clipboard = QApplication.clipboard()
        if clipboard:
            clipboard.setText(file_path)
            btn.setText("✓")
            btn.setToolTip("Copied path!")
