"""Meta Model API client for Muse Spark, Muse Wonder, and Muse Ember.

Chat Completions at https://api.meta.ai/v1 with a Model API key
(config ``models.meta.api_key`` or the ``MODEL_API_KEY`` environment variable).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional

import requests

from eidos.models.base import ImageResult, ModelResponse, VideoResult
from eidos.models.chutes_client import ChutesClient

logger = logging.getLogger(__name__)

META_BASE_URL = "https://api.meta.ai/v1"
DEFAULT_META_MODEL = "muse-spark-1.3"
DEFAULT_REASONING_EFFORT = "high"

# Agentic text models. Image, speech, and segmentation models are separate APIs.
# Contributor-mode Spark ids were removed from Model API on 2026-12-16.
META_CHAT_MODELS = [
    "muse-spark-1.3",
    "muse-wonder-1.0",
    "muse-ember-1.1",
    "muse-spark-1.2",
    "muse-spark-1.1",
]

# Media generation models. Image generation is synchronous at
# POST /v1/images/generations; video is async: POST /v1/videos queues a job,
# GET /v1/videos/{id} reports status, GET /v1/videos/{id}/content downloads it.
DEFAULT_IMAGE_MODEL = "muse-image-2.0"
DEFAULT_VIDEO_MODEL = "muse-video-2.0"
META_IMAGE_MODELS = ["muse-image-2.0", "muse-image-1.0"]
META_VIDEO_MODELS = ["muse-video-2.0"]
META_VIDEO_RATIOS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
DEFAULT_VIDEO_TIMEOUT_SECONDS = 900.0

# Requests to these ids 404. Map them onto the Standard-mode model that replaced them.
RETIRED_META_MODELS = {
    "muse-spark-1.3-contributor": "muse-spark-1.3",
    "muse-spark-1.2-contributor": "muse-spark-1.2",
}
_logged_retired_models: set = set()

META_REASONING_EFFORTS = ["minimal", "low", "medium", "high", "xhigh", "max"]

# ``max`` is rejected on older Spark versions. Spark 1.3, Wonder 1.0, and Ember 1.1 accept it.
META_MAX_EFFORT_MODELS = {"muse-wonder-1.0", "muse-spark-1.3", "muse-ember-1.1"}


def resolve_meta_model(model_name: Optional[str]) -> str:
    """Return a live Model API id, replacing Contributor ids Meta removed."""
    name = (model_name or "").strip()
    replacement = RETIRED_META_MODELS.get(name)
    if not replacement:
        return name
    if name not in _logged_retired_models:
        _logged_retired_models.add(name)
        logger.warning(
            "Meta removed %s from Model API; using %s",
            name,
            replacement,
        )
    return replacement


def prepare_meta_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Copy chat history into the shape Meta Chat Completions accepts.

    Tool-call arguments must be JSON strings, and each tool result needs the
    matching ``tool_call_id``. The live agent history is left unchanged.
    """
    prepared: List[Dict[str, Any]] = []
    pending_ids: List[tuple] = []

    for msg in messages:
        if not isinstance(msg, dict):
            prepared.append(msg)
            pending_ids = []
            continue

        cloned = dict(msg)
        role = cloned.get("role")
        if role == "assistant" and isinstance(cloned.get("tool_calls"), list):
            calls: List[Any] = []
            pending_ids = []
            for index, tc in enumerate(cloned["tool_calls"]):
                if not isinstance(tc, dict):
                    calls.append(tc)
                    continue
                tc_copy = dict(tc)
                fn = dict(tc_copy.get("function") or {})
                args = fn.get("arguments", "{}")
                if not isinstance(args, str):
                    fn["arguments"] = json.dumps(args, default=str)
                tc_copy["function"] = fn
                tc_copy.setdefault("type", "function")
                call_id = tc_copy.get("id") or f"call_{index}"
                tc_copy["id"] = call_id
                pending_ids.append((call_id, fn.get("name")))
                calls.append(tc_copy)
            cloned["tool_calls"] = calls
            if cloned.get("content") is None:
                cloned["content"] = ""
        elif role == "tool":
            content = cloned.get("content")
            if not isinstance(content, str):
                cloned["content"] = json.dumps(content, default=str)
            if not cloned.get("tool_call_id") and pending_ids:
                name = cloned.get("name")
                match_idx = 0
                for index, (_call_id, call_name) in enumerate(pending_ids):
                    if name and call_name == name:
                        match_idx = index
                        break
                call_id, _call_name = pending_ids.pop(match_idx)
                cloned["tool_call_id"] = call_id
        else:
            pending_ids = []
        prepared.append(cloned)
    return prepared


class MetaClient(ChutesClient):
    """
    Client for Meta Model API (https://api.meta.ai/v1).

    Muse Spark, Muse Wonder, and Muse Ember accept text, images, video, audio, and PDF,
    return text, and support OpenAI-style tool calling. Both reason on every
    request; ``reasoning_effort`` controls how long they think.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = META_BASE_URL,
        vision_model: str = DEFAULT_META_MODEL,
        reasoning_model: str = DEFAULT_META_MODEL,
        reasoning_effort: str = DEFAULT_REASONING_EFFORT,
        image_model: str = DEFAULT_IMAGE_MODEL,
        video_model: str = DEFAULT_VIDEO_MODEL,
        timeout: float = 300.0,
        stream: bool = True,
        recall_interceptor: Optional[Any] = None,
        on_recall_callback: Optional[Callable[[str, str], None]] = None,
    ):
        super().__init__(
            api_key=api_key,
            base_url=base_url or META_BASE_URL,
            vision_model=resolve_meta_model(vision_model) or DEFAULT_META_MODEL,
            reasoning_model=resolve_meta_model(reasoning_model) or DEFAULT_META_MODEL,
            timeout=timeout,
            stream=stream,
            recall_interceptor=recall_interceptor,
            on_recall_callback=on_recall_callback,
            api_key_env="MODEL_API_KEY",
        )
        self.service_name = "Meta Model API"
        self.key_config_hint = "models.meta.api_key in config.yaml or MODEL_API_KEY"
        self.invalid_api_keys = {"", "YOUR_MODEL_API_KEY_HERE", "YOUR_CHUTES_API_KEY_HERE"}
        self.reasoning_effort = (reasoning_effort or DEFAULT_REASONING_EFFORT).strip().lower()
        self._image_model = (image_model or "").strip() or DEFAULT_IMAGE_MODEL
        self._video_model = (video_model or "").strip() or DEFAULT_VIDEO_MODEL

    @property
    def reasoning_model(self) -> str:
        return self._reasoning_model

    @reasoning_model.setter
    def reasoning_model(self, value: str) -> None:
        self._reasoning_model = resolve_meta_model(value) or DEFAULT_META_MODEL

    @property
    def vision_model(self) -> str:
        return self._vision_model

    @vision_model.setter
    def vision_model(self, value: str) -> None:
        self._vision_model = resolve_meta_model(value) or DEFAULT_META_MODEL

    @property
    def image_model(self) -> str:
        return self._image_model

    @image_model.setter
    def image_model(self, value: str) -> None:
        self._image_model = (value or "").strip() or DEFAULT_IMAGE_MODEL

    @property
    def video_model(self) -> str:
        return self._video_model

    @video_model.setter
    def video_model(self, value: str) -> None:
        self._video_model = (value or "").strip() or DEFAULT_VIDEO_MODEL

    def _media_error_message(self, resp: requests.Response, what: str) -> str:
        detail = ""
        try:
            payload = resp.json()
            err = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("code") or "")
            elif isinstance(payload, dict) and payload.get("message"):
                detail = str(payload["message"])
        except Exception:
            detail = (resp.text or "")[:300]
        suffix = f": {detail}" if detail else ""
        return f"Meta {what} generation failed (HTTP {resp.status_code}){suffix}"

    def generate_image(
        self,
        prompt: str,
        n: int = 1,
        model_override: Optional[str] = None,
    ) -> List[ImageResult]:
        """Generate images with Muse Image (POST /v1/images/generations)."""
        if not self.is_configured:
            raise RuntimeError(self._missing_key_message())
        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("generate_image requires a non-empty prompt.")
        model_name = (model_override or "").strip() or self._image_model
        payload: Dict[str, Any] = {"model": model_name, "prompt": prompt}
        if n and int(n) != 1:
            payload["n"] = int(n)
        resp = requests.post(
            f"{self.base_url}/images/generations",
            headers=self._get_headers(),
            json=payload,
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise RuntimeError(self._media_error_message(resp, "image"))
        data = resp.json()
        results: List[ImageResult] = []
        for item in data.get("data") or []:
            blob: Optional[bytes] = None
            b64 = item.get("b64_json") if isinstance(item, dict) else None
            if b64:
                blob = base64.b64decode(b64)
            elif isinstance(item, dict) and item.get("url"):
                fetched = requests.get(item["url"], timeout=self.timeout)
                fetched.raise_for_status()
                blob = fetched.content
            if blob:
                results.append(ImageResult(data=blob, model=model_name, raw=data))
        if not results:
            raise RuntimeError("Meta image generation returned no image data.")
        return results

    def generate_video(
        self,
        prompt: str,
        output_path: str,
        duration: Optional[int] = None,
        ratio: Optional[str] = None,
        model_override: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        poll_interval: float = 5.0,
    ) -> VideoResult:
        """Generate a video with Muse Video and download it to ``output_path``.

        POST /v1/videos queues the job; poll GET /v1/videos/{id} until it
        completes, then download GET /v1/videos/{id}/content.
        """
        if not self.is_configured:
            raise RuntimeError(self._missing_key_message())
        prompt = (prompt or "").strip()
        if not prompt:
            raise ValueError("generate_video requires a non-empty prompt.")
        model_name = (model_override or "").strip() or self._video_model
        payload: Dict[str, Any] = {"model": model_name, "prompt": prompt}
        if duration is not None:
            payload["duration"] = int(duration)
        if ratio:
            payload["ratio"] = str(ratio).strip()
        resp = requests.post(
            f"{self.base_url}/videos",
            headers=self._get_headers(),
            json=payload,
            timeout=60.0,
        )
        if resp.status_code != 200:
            raise RuntimeError(self._media_error_message(resp, "video"))
        job = resp.json()
        video_id = str(job.get("id") or "")
        if not video_id:
            raise RuntimeError(f"Meta video generation returned no job id: {job!r}")
        deadline = time.monotonic() + (
            float(timeout_seconds) if timeout_seconds is not None else DEFAULT_VIDEO_TIMEOUT_SECONDS
        )
        status = str(job.get("status") or "")
        while status not in ("completed", "succeeded", "failed", "error", "cancelled"):
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Timed out waiting for Meta video {video_id} (status: {status or 'unknown'}). "
                    "The job may still finish server-side; check GET /v1/videos/"
                    f"{video_id} or list videos to retrieve it."
                )
            time.sleep(max(0.01, float(poll_interval)))
            poll = requests.get(
                f"{self.base_url}/videos/{video_id}",
                headers=self._get_headers(),
                timeout=30.0,
            )
            if poll.status_code != 200:
                raise RuntimeError(self._media_error_message(poll, "video status poll"))
            job = poll.json()
            status = str(job.get("status") or "")
        if status != "completed" and status != "succeeded":
            detail = job.get("error") or job.get("message") or status
            raise RuntimeError(f"Meta video generation failed for {video_id}: {detail}")
        parent = os.path.dirname(os.path.abspath(output_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        download = requests.get(
            f"{self.base_url}/videos/{video_id}/content",
            headers=self._get_headers(),
            timeout=self.timeout,
            stream=True,
        )
        if download.status_code != 200:
            raise RuntimeError(self._media_error_message(download, "video download"))
        with open(output_path, "wb") as fh:
            for chunk in download.iter_content(chunk_size=1024 * 256):
                if chunk:
                    fh.write(chunk)
        download.close()
        try:
            seconds = int(job.get("seconds") or duration or 0)
        except (TypeError, ValueError):
            seconds = 0
        return VideoResult(
            path=os.path.abspath(output_path),
            video_id=video_id,
            model=str(job.get("model") or model_name),
            seconds=seconds,
            raw=job,
        )

    def list_models(self) -> List[str]:
        resolved: List[str] = []
        for name in super().list_models():
            mapped = resolve_meta_model(name)
            if mapped and mapped not in resolved:
                resolved.append(mapped)
        return resolved

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        model_override: Optional[str] = None,
    ) -> ModelResponse:
        if model_override:
            model_override = resolve_meta_model(model_override)
        return super().chat(
            messages=prepare_meta_messages(messages),
            tools=tools,
            model_override=model_override,
        )

    def vision_chat(
        self,
        prompt: str,
        image_base64: str,
        system_prompt: Optional[str] = None,
        model_override: Optional[str] = None,
    ) -> ModelResponse:
        if model_override:
            model_override = resolve_meta_model(model_override)
        return super().vision_chat(
            prompt=prompt,
            image_base64=image_base64,
            system_prompt=system_prompt,
            model_override=model_override,
        )

    def _request_extras(self, model_name: str) -> Dict[str, Any]:
        effort = (self.reasoning_effort or "").strip().lower()
        if effort in ("", "none"):
            return {}
        if effort == "max" and model_name not in META_MAX_EFFORT_MODELS:
            effort = "xhigh"
        return {"reasoning_effort": effort}
