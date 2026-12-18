"""Turn PDF, DOCX, and ODT files into page images and plain text.

The web preview cannot rely on the browser PDF plugin: it draws a blank page
when an ancestor clips or transforms the frame, which the file dialog does.
DOCX and ODT have no browser viewer. Both are rendered by converting office
files to PDF (LibreOffice) and rasterizing pages with Poppler.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import threading
from typing import Optional

logger = logging.getLogger(__name__)

DOCUMENT_EXTENSIONS = {".pdf", ".docx", ".odt"}
OFFICE_EXTENSIONS = {".docx", ".odt"}
_CACHE_ROOT = Path.home() / ".eidos" / "preview_cache"
_PAGE_DPI = 130
_LOCKS_GUARD = threading.Lock()
_FILE_LOCKS: dict[str, threading.RLock] = {}
_SOFFICE_LOCK = threading.Lock()


class DocumentPreviewError(Exception):
    """The file could not be prepared or drawn as a preview."""


def is_preview_document(path: str, mime: str = "") -> bool:
    """True for PDF, Word, and OpenDocument text files."""
    ext = Path(path or "").suffix.lower()
    mime = (mime or "").lower()
    if ext in DOCUMENT_EXTENSIONS:
        return True
    if mime == "application/pdf" or "application/pdf" in mime:
        return True
    if "wordprocessingml" in mime or "opendocument.text" in mime:
        return True
    return False


def document_page_count(source: str | Path) -> int:
    """Page count, converting DOCX/ODT to PDF first when needed."""
    pdf = prepare_pdf(source)
    return _page_count(pdf)


def render_document_page(source: str | Path, page: int, dpi: int = _PAGE_DPI) -> bytes:
    """Return one 1-based page as PNG bytes."""
    if page < 1:
        raise DocumentPreviewError("Page numbers start at 1.")
    pdf = prepare_pdf(source)
    total = _page_count(pdf)
    if page > total:
        raise DocumentPreviewError(f"This document has {total} page{'s' if total != 1 else ''}.")
    dpi = max(72, min(int(dpi), 160))
    cache_dir = _pages_dir(pdf)
    final_png = cache_dir / f"page-{page}-d{dpi}.png"
    with _lock_for(_identity(pdf)):
        if final_png.is_file() and final_png.stat().st_size > 0:
            return final_png.read_bytes()
        _require_tool("pdftoppm", "Poppler is not installed, so this document cannot be previewed.")
        cache_dir.mkdir(parents=True, exist_ok=True)
        prefix = cache_dir / f".page-{page}-d{dpi}"
        produced = prefix.with_suffix(".png")
        result = _run(
            [
                "pdftoppm",
                "-png",
                "-r",
                str(dpi),
                "-f",
                str(page),
                "-l",
                str(page),
                "-singlefile",
                str(pdf),
                str(prefix),
            ],
            timeout=40,
        )
        if result.returncode != 0 or not produced.is_file():
            produced.unlink(missing_ok=True)
            detail = _tool_error(result.stderr, "Could not render this page.")
            raise DocumentPreviewError(detail)
        os.replace(produced, final_png)
        return final_png.read_bytes()


def extract_document_text(source: str | Path, max_chars: int = 29000) -> str:
    """Plain text for read-aloud. Office files are converted to PDF first."""
    pdf = prepare_pdf(source)
    _require_tool("pdftotext", "Poppler is not installed, so this document's text cannot be read.")
    result = _run(["pdftotext", "-layout", str(pdf), "-"], timeout=25)
    if result.returncode != 0:
        raise DocumentPreviewError(_tool_error(result.stderr, "Could not read text from this document."))
    text = result.stdout.decode("utf-8", errors="replace").replace("\x0c", "\n").strip()
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0].rstrip() + "..."
    return text


def prepare_pdf(source: str | Path) -> Path:
    """Return a PDF path for this file. DOCX and ODT are converted and cached."""
    path = Path(os.path.expanduser(str(source or ""))).resolve()
    if not path.is_file():
        raise DocumentPreviewError("File is no longer on disk.")
    ext = path.suffix.lower()
    if ext == ".pdf" or _looks_like_pdf(path):
        return path
    if ext not in OFFICE_EXTENSIONS:
        raise DocumentPreviewError("This file type cannot be previewed as a document.")
    cache = _CACHE_ROOT / "office" / _identity(path)
    dest = cache / "document.pdf"
    with _lock_for(str(cache)):
        if dest.is_file() and dest.stat().st_size > 0:
            return dest
        cache.mkdir(parents=True, exist_ok=True)
        _convert_office_to_pdf(path, dest, cache)
        return dest


def _looks_like_pdf(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(5) == b"%PDF-"
    except OSError:
        return False


def _page_count(pdf: Path) -> int:
    cache = _pages_dir(pdf) / "pages.json"
    with _lock_for(_identity(pdf)):
        cached = _read_page_cache(cache)
        if cached is not None:
            return cached
        _require_tool("pdfinfo", "Poppler is not installed, so this document cannot be previewed.")
        result = _run(["pdfinfo", str(pdf)], timeout=20)
        if result.returncode != 0:
            raise DocumentPreviewError(_tool_error(result.stderr, "Could not read this PDF."))
        pages = _parse_page_count(result.stdout.decode("utf-8", errors="replace"))
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"pages": pages}), encoding="utf-8")
        return pages


def _read_page_cache(cache: Path) -> Optional[int]:
    if not cache.is_file():
        return None
    try:
        pages = int(json.loads(cache.read_text(encoding="utf-8")).get("pages", -1))
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None
    if pages < 0:
        return None
    return pages


def _parse_page_count(info: str) -> int:
    for line in info.splitlines():
        if line.lower().startswith("pages:"):
            raw = line.split(":", 1)[1].strip()
            try:
                pages = int(raw)
            except ValueError as exc:
                raise DocumentPreviewError("Could not determine how many pages this PDF has.") from exc
            if pages < 0:
                break
            return pages
    raise DocumentPreviewError("Could not determine how many pages this PDF has.")


def _convert_office_to_pdf(source: Path, dest: Path, work_dir: Path) -> None:
    binary = shutil.which("soffice") or shutil.which("libreoffice")
    if not binary:
        raise DocumentPreviewError(
            "LibreOffice is not installed, so Word and OpenDocument files cannot be previewed."
        )
    profile = Path.home() / ".eidos" / "lo_profile"
    profile.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="eidos-office-", dir=work_dir) as tmp:
        cmd = [
            binary,
            f"-env:UserInstallation={profile.resolve().as_uri()}",
            "--headless",
            "--norestore",
            "--nolockcheck",
            "--nologo",
            "--nofirststartwizard",
            "--convert-to",
            "pdf",
            "--outdir",
            tmp,
            str(source),
        ]
        with _SOFFICE_LOCK:
            result = _run(cmd, timeout=90)
        produced = sorted(Path(tmp).glob("*.pdf"))
        if result.returncode != 0 or not produced:
            logger.warning(
                "LibreOffice conversion failed for %s (exit %s): %s",
                source,
                result.returncode,
                (result.stderr or result.stdout).decode("utf-8", errors="replace")[-500:],
            )
            raise DocumentPreviewError("Could not convert this document for preview.")
        os.replace(produced[0], dest)


def _pages_dir(pdf: Path) -> Path:
    return _CACHE_ROOT / "pages" / _identity(pdf)


def _identity(path: Path) -> str:
    stat = path.stat()
    raw = f"{path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _lock_for(key: str) -> threading.RLock:
    with _LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FILE_LOCKS[key] = lock
        return lock


def _require_tool(name: str, message: str) -> None:
    if shutil.which(name) is None:
        raise DocumentPreviewError(message)


def _tool_error(stderr: bytes | str, fallback: str) -> str:
    if isinstance(stderr, bytes):
        text = stderr.decode("utf-8", errors="replace")
    else:
        text = stderr or ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return fallback
    detail = lines[-1]
    if len(detail) > 220:
        detail = detail[:220].rstrip() + "..."
    return detail


def _run(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        raise DocumentPreviewError("Timed out while preparing this document preview.")
    return subprocess.CompletedProcess(cmd, proc.returncode or 0, stdout, stderr)


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            return
    try:
        proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        pass
