"""Read local Ollama generation options from config."""

from __future__ import annotations

from typing import Any, Dict, Optional

DEFAULT_NUM_CTX = 16384


def local_num_ctx(local_cfg: Optional[Dict[str, Any]]) -> Optional[int]:
    """Return chat ``num_ctx`` for Ollama, or ``None`` to leave Ollama's model default."""
    cfg = local_cfg or {}
    raw = cfg.get("num_ctx")
    if raw is None or raw == "":
        return DEFAULT_NUM_CTX
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_NUM_CTX
    return max(0, value) or None


def chat_generation_options(num_ctx: Optional[int]) -> Dict[str, Any]:
    """Sampling and context options sent on every Ollama chat request."""
    options: Dict[str, Any] = {
        "repeat_penalty": 1.15,
        "temperature": 0.7,
    }
    if num_ctx is not None:
        options["num_ctx"] = num_ctx
    return options


def keep_alive_for_model(model_name: Optional[str]) -> Any:
    """Ollama top-level ``keep_alive`` for a model payload.

    Bounds residency so a loaded model does not hold VRAM indefinitely between
    calls. 30B-class models (which spill on a 16GB card) unload immediately;
    everything else gets a short 5-minute window.
    """
    if model_name and "30b" in str(model_name).lower():
        return 0
    return "5m"


def embedding_num_gpu(mem_cfg: Optional[Dict[str, Any]]) -> Optional[int]:
    """GPU layers for embedding models; ``0`` keeps nomic on CPU."""
    cfg = mem_cfg or {}
    if "embedding_num_gpu" not in cfg:
        return 0
    raw = cfg.get("embedding_num_gpu")
    if raw is None or raw == "":
        return 0
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0
