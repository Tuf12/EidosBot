"""Factory functions for creating STT and TTS speech providers from configuration."""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from eidos.voice.providers.base import BaseSTTProvider, BaseTTSProvider
from eidos.voice.providers.native_kokoro import KokoroNativeProvider
from eidos.voice.providers.native_parakeet import ParakeetNativeProvider
from eidos.voice.providers.openai_speech import (
    DEFAULT_STT_BASE_URL,
    DEFAULT_TTS_BASE_URL,
    OpenAICompatibleSTTProvider,
    OpenAICompatibleTTSProvider,
)
from eidos.voice.voices import DEFAULT_VOICE_ID

logger = logging.getLogger(__name__)


def create_tts_provider(
    config: Optional[Dict[str, Any]] = None,
    fallback_to_native: bool = True,
) -> BaseTTSProvider:
    """Instantiate a BaseTTSProvider according to config.yaml voice settings."""
    cfg = config or {}
    voice_cfg = cfg.get("voice", {})
    tts_cfg = voice_cfg.get("tts") or {}

    backend = str(tts_cfg.get("backend") or "native").strip().lower()
    default_voice = (
        tts_cfg.get("voice")
        or voice_cfg.get("tts_voice")
        or DEFAULT_VOICE_ID
    )
    default_speed = float(
        tts_cfg.get("speed")
        if tts_cfg.get("speed") is not None
        else (voice_cfg.get("tts_speed") or 1.0)
    )

    if backend in ("openai", "openai_compatible", "fastapi", "remote"):
        base_url = str(tts_cfg.get("base_url") or DEFAULT_TTS_BASE_URL).strip()
        api_key = str(tts_cfg.get("api_key") or "none").strip()
        model = str(tts_cfg.get("model") or "kokoro").strip()
        timeout = float(tts_cfg.get("timeout_seconds") or 45.0)

        logger.info(
            "Initializing OpenAI-compatible TTS provider at %s (model=%s, voice=%s)",
            base_url,
            model,
            default_voice,
        )
        provider = OpenAICompatibleTTSProvider(
            base_url=base_url,
            api_key=api_key,
            model=model,
            default_voice=default_voice,
            default_speed=default_speed,
            timeout=timeout,
        )

        if fallback_to_native and not provider.is_available:
            logger.warning(
                "OpenAI TTS provider at %s is not currently reachable; native Kokoro will be ready as fallback.",
                base_url,
            )
        return provider

    # Default to native in-process Kokoro
    python_path = voice_cfg.get("python_path")
    voice_dir = voice_cfg.get("optimalx_voice_dir")
    device = str(tts_cfg.get("device") or voice_cfg.get("device") or "cpu").strip().lower()

    logger.info("Initializing Native Kokoro TTS provider (device=%s, voice=%s)", device, default_voice)
    return KokoroNativeProvider(
        python_path=python_path,
        voice_dir=voice_dir,
        default_voice=default_voice,
        default_speed=default_speed,
        device=device,
    )


def create_stt_provider(
    config: Optional[Dict[str, Any]] = None,
    fallback_to_native: bool = True,
) -> BaseSTTProvider:
    """Instantiate a BaseSTTProvider according to config.yaml voice settings."""
    cfg = config or {}
    voice_cfg = cfg.get("voice", {})
    stt_cfg = voice_cfg.get("stt") or {}

    backend = str(stt_cfg.get("backend") or "native").strip().lower()

    if backend in ("openai", "openai_compatible", "fastapi", "remote"):
        base_url = str(stt_cfg.get("base_url") or DEFAULT_STT_BASE_URL).strip()
        api_key = str(stt_cfg.get("api_key") or "none").strip()
        model = str(stt_cfg.get("model") or "whisper-large-v3-turbo").strip()
        language = stt_cfg.get("language") or "en"
        timeout = float(stt_cfg.get("timeout_seconds") or 60.0)

        logger.info(
            "Initializing OpenAI-compatible STT provider at %s (model=%s)",
            base_url,
            model,
        )
        provider = OpenAICompatibleSTTProvider(
            base_url=base_url,
            api_key=api_key,
            model=model,
            default_language=language,
            timeout=timeout,
        )

        if fallback_to_native and not provider.is_available:
            logger.warning(
                "OpenAI STT provider at %s is not currently reachable; native Parakeet will be ready as fallback.",
                base_url,
            )
        return provider

    # Default to native in-process Parakeet
    python_path = voice_cfg.get("python_path")
    voice_dir = voice_cfg.get("optimalx_voice_dir")
    device = str(stt_cfg.get("device") or voice_cfg.get("stt_device") or "cpu").strip().lower()
    model_name = str(stt_cfg.get("model") or "parakeet-tdt-0.6b-v2-int8").strip()

    logger.info("Initializing Native Parakeet STT provider (device=%s, model=%s)", device, model_name)
    return ParakeetNativeProvider(
        python_path=python_path,
        voice_dir=voice_dir,
        model_name=model_name,
        device=device,
    )
