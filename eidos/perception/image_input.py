"""Image inputs for chat turns: native multimodal parts or a vision-notes fallback.

Qt-free on purpose: both the desktop pill (``eidos.ui``) and the web gateway
(``eidos.gateway``) resolve attached photos through here. When the selected
provider is a configured Meta/Chutes cloud model, the image goes straight
into the agent's first chat message as an OpenAI ``image_url`` part and the
model sees the pixels itself. Otherwise a separate one-shot ``vision_chat``
call describes the photo and the description rides along as text.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

MAX_VIEWED_IMAGES = 4
IMAGE_SUFFIXES = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}


def is_image_path(path: str) -> bool:
    """True when the filename looks like a still image the vision model can open."""
    return Path(path or "").suffix.lower() in IMAGE_SUFFIXES


def is_image_record(record: Dict[str, Any]) -> bool:
    """True when a shared-file record is a photo."""
    mime = str(record.get("mime") or "")
    if mime.startswith("image/") and mime != "image/svg+xml":
        return True
    return is_image_path(str(record.get("name") or record.get("path") or ""))


def image_file_to_jpeg_base64(path: str) -> str:
    """Resize a local image and return JPEG base64 for the vision model."""
    from PIL import Image, ImageOps

    from eidos.perception.screen import ScreenCapture

    with Image.open(path) as raw:
        image = ImageOps.exif_transpose(raw)
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.thumbnail((1280, 1280))
        return ScreenCapture.to_base64(image, format="JPEG", quality=80)


def image_data_uri(path: str) -> str:
    """Local image file as a ``data:image/jpeg;base64,...`` URI."""
    return f"data:image/jpeg;base64,{image_file_to_jpeg_base64(path)}"


def build_native_image_parts(
    records: List[Dict[str, Any]],
    limit: int = MAX_VIEWED_IMAGES,
) -> List[Dict[str, Any]]:
    """OpenAI-style multimodal parts for attached photos, skipping unreadable files."""
    parts: List[Dict[str, Any]] = []
    for rec in records or []:
        if len(parts) >= limit:
            break
        path = str(rec.get("path") or "")
        if not path or not os.path.isfile(path):
            logger.warning("Attached image missing on disk: %s", path)
            continue
        try:
            uri = image_data_uri(path)
        except Exception as exc:
            logger.warning("Could not read attached image %s: %s", path, exc)
            continue
        parts.append({"type": "image_url", "image_url": {"url": uri}})
    return parts


def supports_native_images(router: Any) -> bool:
    """True when ``router.chat`` goes straight to a vision-capable cloud model.

    Duck-typed so dispatchers can pass the real router or a stand-in: only an
    explicit ``supports_native_images()`` returning True counts. Local and
    auto modes keep the text-notes fallback because their reasoning model is
    Ollama, which takes images through a different payload shape.
    """
    fn = getattr(router, "supports_native_images", None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def observe_attached_images(
    router: Any,
    records: List[Dict[str, Any]],
    user_text: str,
) -> str:
    """Look at attached photos and return notes the agent can reason from."""
    images = [rec for rec in records if is_image_record(rec)]
    if not images:
        return ""
    if router is None or not hasattr(router, "vision_chat"):
        names = ", ".join(str(rec.get("name") or "image") for rec in images)
        return (
            "Vision notes: the photos were saved, but no vision model is available "
            f"to look at them ({names})."
        )

    viewed = images[:MAX_VIEWED_IMAGES]
    skipped = images[MAX_VIEWED_IMAGES:]
    question = (user_text or "Describe this image in detail.").strip()[:1000]
    notes: List[str] = []
    for rec in viewed:
        name = str(rec.get("name") or "image")
        path = str(rec.get("path") or "")
        try:
            image_b64 = image_file_to_jpeg_base64(path)
            response = router.vision_chat(
                prompt=(
                    "The user attached this image in the desktop chat. "
                    "Describe what is visible so you can answer them: objects, people, "
                    "readable text, layout, colors, and any data shown in the image. "
                    f"User message: {question}"
                ),
                image_base64=image_b64,
            )
            text = (getattr(response, "content", "") or "").strip()
            if not text or text.startswith("Error communicating"):
                detail = text or "The vision model returned no description."
                notes.append(f"{name}: could not view this image. {detail}")
            else:
                notes.append(f"{name}:\n{text[:1500]}")
        except Exception as exc:
            logger.warning("Could not view attached image %s: %s", path, exc)
            notes.append(f"{name}: could not view this image ({exc}).")

    lines = [
        "What you can see in the attached photos:",
        "These notes are your view of the photos. The file paths above are the originals.",
        "",
        "\n\n".join(notes),
    ]
    if skipped:
        extra = ", ".join(str(rec.get("name") or "image") for rec in skipped)
        lines.append("")
        lines.append(f"Additional photos were saved but not opened in this turn: {extra}.")
    return "\n".join(lines).strip()


def resolve_attachment_turn(
    router: Any,
    records: List[Dict[str, Any]],
    user_text: str,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Build the text prompt for an attachment turn plus any native image parts.

    Returns ``(prompt, image_parts)``. ``image_parts`` is non-empty only when
    the router sends chat straight to a vision-capable cloud model (Meta /
    Chutes) and at least one photo could be read; callers pass it to
    ``run_task`` so the model sees the pixels. In every other case the photos
    are described by a fallback ``vision_chat`` call and the description is
    appended to the prompt as text, with ``image_parts`` empty.
    """
    from eidos.gateway.files import attachment_prompt

    prompt = attachment_prompt(user_text, records)
    has_non_image = any(not is_image_record(rec) for rec in records)
    if has_non_image:
        prompt += "\n\nRead the attached files from the paths above before you answer."

    image_records = [rec for rec in records if is_image_record(rec)]
    if not image_records:
        return prompt, []

    if supports_native_images(router):
        parts = build_native_image_parts(image_records)
        if parts:
            return prompt, parts

    notes = observe_attached_images(router, image_records, user_text)
    if notes:
        prompt = attachment_prompt(user_text, records, notes)
        if has_non_image:
            prompt += "\n\nRead the attached files from the paths above before you answer."
    return prompt, []
