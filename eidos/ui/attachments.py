"""Desktop chat attachments: stage files, save them into the inbox, and view photos.

The web app already uploads into ``~/EidosWorkspace/inbox`` and tells the agent
the saved path. The desktop composer uses the same inbox so a pasted photo or
a chosen file is a normal file the agent can open. Photo handling itself
(native multimodal parts, vision-notes fallback) lives in
``eidos.perception.image_input`` — Qt-free so the gateway can share it — and
is re-exported here for the desktop callers that already import it.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from eidos.perception.image_input import (
    IMAGE_SUFFIXES,
    MAX_VIEWED_IMAGES,
    build_native_image_parts,
    image_data_uri,
    image_file_to_jpeg_base64,
    is_image_path,
    is_image_record,
    observe_attached_images,
    resolve_attachment_turn,
    supports_native_images,
)

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024
MAX_ATTACHMENTS = 8
STAGING_DIR = Path.home() / ".eidos" / "attach-staging"

__all__ = [
    "IMAGE_SUFFIXES",
    "MAX_ATTACHMENTS",
    "MAX_ATTACHMENT_BYTES",
    "MAX_VIEWED_IMAGES",
    "STAGING_DIR",
    "attached_image_paths",
    "build_native_image_parts",
    "discard_staged",
    "image_data_uri",
    "image_file_to_jpeg_base64",
    "is_image_path",
    "is_image_record",
    "observe_attached_images",
    "pasted_image_name",
    "pending_from_path",
    "resolve_attachment_turn",
    "save_chat_attachments",
    "staging_path",
    "supports_native_images",
]


def pasted_image_name() -> str:
    """Display name for a photo that came from the clipboard."""
    return time.strftime("Pasted image %H-%M-%S.png")


def staging_path(suffix: str = ".png") -> Path:
    """Empty path under the staging folder. The caller writes the bytes."""
    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    return STAGING_DIR / f"{uuid.uuid4().hex}{suffix}"


def pending_from_path(
    path: str,
    *,
    staged: bool = False,
    name: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate a local file and return the composer payload for it."""
    resolved = Path(os.path.expanduser(path or "")).resolve()
    label = name or resolved.name or "file"
    if resolved.is_dir():
        raise ValueError(f"{label} is a folder. Attach a file.")
    if not resolved.is_file():
        raise ValueError(f"File not found: {label}")
    if not os.access(resolved, os.R_OK):
        raise ValueError(f"File is not readable: {label}")
    size = resolved.stat().st_size
    if size <= 0:
        raise ValueError(f"{label} is empty")
    if size > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"{label} is larger than 32 MB")
    return {
        "id": uuid.uuid4().hex,
        "name": name or resolved.name,
        "path": str(resolved),
        "staged": staged,
    }


def discard_staged(items: List[Dict[str, Any]]) -> None:
    """Delete clipboard staging files. Leave files the user picked on disk."""
    for item in items:
        if not item.get("staged"):
            continue
        path = str(item.get("path") or "")
        if not path:
            continue
        try:
            os.remove(path)
        except OSError:
            pass


def save_chat_attachments(
    registry: Any,
    items: List[Dict[str, Any]],
    conversation_id: str = "",
) -> List[Dict[str, Any]]:
    """Copy composer attachments into the inbox and register them."""
    saved: List[Dict[str, Any]] = []
    staged: List[Dict[str, Any]] = []
    for item in items:
        path = str(item.get("path") or "")
        name = str(item.get("name") or Path(path).name or "file")
        data = Path(path).read_bytes()
        if not data:
            raise ValueError(f"{name} is empty")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"{name} is larger than 32 MB")
        saved.append(registry.save_upload(
            name,
            data,
            conversation_id=conversation_id,
            note="Attached from the desktop chat",
        ))
        if item.get("staged"):
            staged.append(item)
    discard_staged(staged)
    return saved


def attached_image_paths(text: str, limit: int = 4) -> List[str]:
    """Image paths listed as ``- name: /absolute/path`` in an attachment prompt."""
    found: List[str] = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        body = stripped[2:]
        mark = body.rfind(": /")
        if mark < 0:
            continue
        path = body[mark + 2:].strip()
        if is_image_path(path) and os.path.isfile(path):
            found.append(path)
        if len(found) >= limit:
            break
    return found
