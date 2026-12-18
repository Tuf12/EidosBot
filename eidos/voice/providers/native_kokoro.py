"""Native in-process Kokoro TTS provider adapter."""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterator, List, Optional

from eidos.voice.providers.base import BaseTTSProvider
from eidos.voice.tts import KokoroTTS
from eidos.voice.voices import DEFAULT_VOICE_ID, list_voices as catalog_voices

logger = logging.getLogger(__name__)


class KokoroNativeProvider(BaseTTSProvider):
    """Wraps in-process Kokoro-82M worker into BaseTTSProvider interface."""

    def __init__(
        self,
        python_path: Optional[str] = None,
        voice_dir: Optional[str] = None,
        default_voice: str = DEFAULT_VOICE_ID,
        default_speed: float = 1.0,
        device: str = "cpu",
        tts_instance: Optional[KokoroTTS] = None,
    ):
        self._tts = tts_instance or KokoroTTS(
            python_path=python_path,
            voice_dir=voice_dir,
            default_voice=default_voice,
            default_speed=default_speed,
            device=device,
        )

    @property
    def tts(self) -> KokoroTTS:
        """Underlying KokoroTTS instance."""
        return self._tts

    @property
    def default_voice(self) -> str:
        return self._tts.default_voice

    @default_voice.setter
    def default_voice(self, val: str) -> None:
        self._tts.default_voice = val

    @property
    def default_speed(self) -> float:
        return self._tts.default_speed

    @default_speed.setter
    def default_speed(self, val: float) -> None:
        self._tts.default_speed = val

    @property
    def _playback(self):
        return getattr(self._tts, "_playback", None)

    @property
    def is_available(self) -> bool:
        return self._tts.is_available

    @property
    def is_playing(self) -> bool:
        return self._tts.is_playing

    def play_audio(self, wav_path: str, blocking: bool = False, interrupt: bool = True) -> bool:
        return self._tts.play_audio(wav_path, blocking=blocking, interrupt=interrupt)

    def warm(self) -> None:
        """Pre-warm Kokoro model."""
        self._tts.warm()

    def synthesize(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        out_path: Optional[str] = None,
    ) -> str:
        return self._tts.synthesize(text=text, voice=voice, speed=speed, out_path=out_path)

    def synthesize_stream(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        pieces: Optional[List[str]] = None,
        owner: Optional[str] = None,
    ) -> Iterator[str]:
        yield from self._tts.synthesize_stream(
            text=text,
            voice=voice,
            speed=speed,
            pieces=pieces,
            owner=owner,
        )

    def cancel_synth_owner(self, owner: str) -> None:
        """Cancel a live web session without stopping a desktop utterance."""
        cancel = getattr(self._tts, "cancel_owner", None)
        if callable(cancel):
            cancel(owner)

    def list_voices(self) -> List[Dict[str, Any]]:
        return catalog_voices()

    def stop(self) -> None:
        self._tts.stop()

    def speak(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        blocking: bool = False,
    ) -> bool:
        return self._tts.speak(text=text, voice=voice, speed=speed, blocking=blocking)

    def shutdown(self) -> None:
        self._tts.shutdown()
