"""Native in-process Parakeet STT provider adapter."""

from __future__ import annotations

import logging
import os
from pathlib import Path
import tempfile
from typing import Optional

from eidos.voice.providers.base import BaseSTTProvider
from eidos.voice.stt import ParakeetSTT

logger = logging.getLogger(__name__)


class ParakeetNativeProvider(BaseSTTProvider):
    """Wraps in-process Parakeet TDT INT8 transcriber into BaseSTTProvider interface."""

    def __init__(
        self,
        python_path: Optional[str] = None,
        voice_dir: Optional[str] = None,
        model_name: str = "parakeet-tdt-0.6b-v2-int8",
        device: str = "cpu",
        stt_instance: Optional[ParakeetSTT] = None,
    ):
        self._stt = stt_instance or ParakeetSTT(
            python_path=python_path,
            voice_dir=voice_dir,
            model_name=model_name,
            device=device,
        )

    @property
    def stt(self) -> ParakeetSTT:
        """Underlying ParakeetSTT instance."""
        return self._stt

    @property
    def is_available(self) -> bool:
        return self._stt.is_available

    def transcribe(
        self,
        audio_data: str | Path | bytes,
        language: Optional[str] = None,  # noqa: ARG002
    ) -> str:
        if isinstance(audio_data, bytes):
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tf.write(audio_data)
                temp_path = tf.name
            try:
                return self._stt.transcribe(temp_path)
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.unlink(temp_path)
                    except OSError:
                        pass
        return self._stt.transcribe(str(audio_data))
