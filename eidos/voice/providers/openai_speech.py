"""OpenAI-compatible Speech API providers for TTS and STT.

Connects to standard endpoints:
  - POST {base_url}/audio/speech (TTS)
  - POST {base_url}/audio/transcriptions (STT)

Compatible with Kokoro-FastAPI, Faster-Whisper-Server, OpenedAI-Speech,
AllTalk, CosyVoice servers, and the official OpenAI audio API.
"""

from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple
import urllib.parse

import requests

from eidos.voice.playback import WavPlayback
from eidos.voice.providers.base import BaseSTTProvider, BaseTTSProvider
from eidos.voice.tts_service import (
    prepare_speech_text,
    prepare_stream,
    resolve_speed,
    resolve_voice,
)
from eidos.voice.voices import DEFAULT_VOICE_ID, list_voices as catalog_voices

logger = logging.getLogger(__name__)

DEFAULT_TTS_BASE_URL = "http://127.0.0.1:8880/v1"
DEFAULT_STT_BASE_URL = "http://127.0.0.1:8000/v1"


class OpenAICompatibleTTSProvider(BaseTTSProvider):
    """Synthesize speech using an OpenAI-compatible /v1/audio/speech HTTP endpoint."""

    def __init__(
        self,
        base_url: str = DEFAULT_TTS_BASE_URL,
        api_key: Optional[str] = None,
        model: str = "kokoro",
        default_voice: str = DEFAULT_VOICE_ID,
        default_speed: float = 1.0,
        timeout: float = 45.0,
        response_format: str = "wav",
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = model or "kokoro"
        self.default_voice = resolve_voice(default_voice)
        self.default_speed = resolve_speed(default_speed)
        self.timeout = timeout
        self.response_format = response_format

        self._playback = WavPlayback()
        self._active_sessions: list[requests.Session] = []
        self._lock = threading.Lock()
        self._avail_cache: Optional[Tuple[bool, float]] = None
        self._avail_ttl = 15.0  # seconds

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key and self.api_key.lower() not in ("none", ""):
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @property
    def is_available(self) -> bool:
        now = time.monotonic()
        if self._avail_cache is not None:
            cached_res, cache_time = self._avail_cache
            if now - cache_time < self._avail_ttl:
                return cached_res

        # Try health/models check with a short 2s timeout
        url = f"{self.base_url}/models"
        is_ok = False
        try:
            resp = requests.get(url, headers=self._headers(), timeout=2.5)
            is_ok = resp.status_code in (200, 401, 403)  # reachable endpoint
        except Exception:
            # Fallback: check base URL
            try:
                base_resp = requests.get(self.base_url, timeout=2.0)
                is_ok = base_resp.status_code < 500
            except Exception:
                is_ok = False

        self._avail_cache = (is_ok, now)
        return is_ok

    def refresh_availability(self) -> None:
        """Drop the short health-probe cache before a live read-aloud."""
        self._avail_cache = None

    @property
    def is_playing(self) -> bool:
        """Return True if Kokoro/OpenAI audio playback is actively playing sound."""
        return getattr(self._playback, "is_playing", False)

    def play_audio(self, wav_path: str, blocking: bool = False, interrupt: bool = True) -> bool:
        """Play a WAV clip using WavPlayback."""
        if interrupt:
            self.stop()
        return self._playback.play(wav_path, blocking=blocking)

    def warm(self) -> None:
        """Check availability to prime connection pools."""
        _ = self.is_available

    def synthesize(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        out_path: Optional[str] = None,
    ) -> str:
        clean_text = prepare_speech_text(text)
        if not clean_text:
            raise ValueError("Cannot synthesize empty text.")

        selected_voice = resolve_voice(voice, self.default_voice)
        selected_speed = resolve_speed(speed, self.default_speed)

        if not out_path:
            with tempfile.NamedTemporaryFile(suffix=f".{self.response_format}", delete=False) as tf:
                out_path = tf.name

        url = f"{self.base_url}/audio/speech"
        payload = {
            "model": self.model,
            "input": clean_text,
            "voice": selected_voice,
            "speed": selected_speed,
            "response_format": self.response_format,
        }

        session = requests.Session()
        with self._lock:
            self._active_sessions.append(session)

        try:
            logger.debug("POST %s (model=%s, voice=%s, speed=%.2f)", url, self.model, selected_voice, selected_speed)
            resp = session.post(
                url,
                json=payload,
                headers=self._headers(),
                timeout=self.timeout,
                stream=True,
            )
            if resp.status_code != 200:
                err_body = resp.text[:400]
                raise RuntimeError(
                    f"OpenAI TTS synthesis failed (HTTP {resp.status_code}): {err_body}"
                )

            with open(out_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)

            if not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
                raise RuntimeError(f"OpenAI TTS produced empty audio at {out_path}")

            return out_path
        finally:
            with self._lock:
                if session in self._active_sessions:
                    self._active_sessions.remove(session)
            session.close()

    def synthesize_stream(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        pieces: Optional[List[str]] = None,
        owner: Optional[str] = None,
    ) -> Iterator[str]:
        del owner
        prepared = prepare_stream(
            text,
            voice=voice,
            speed=speed,
            default_voice=self.default_voice,
            default_speed=self.default_speed,
        )
        if not prepared:
            return

        stream_pieces = pieces or prepared.pieces
        for piece in stream_pieces:
            yield self.synthesize(
                text=piece,
                voice=prepared.voice,
                speed=prepared.speed,
            )

    def list_voices(self) -> List[Dict[str, Any]]:
        # Attempt to query server for voices, otherwise fall back to catalog
        url = f"{self.base_url}/audio/voices"
        try:
            resp = requests.get(url, headers=self._headers(), timeout=2.5)
            if resp.status_code == 200:
                data = resp.json()
                voices = data.get("voices") or data.get("data")
                if isinstance(voices, list) and voices:
                    return voices
        except Exception:
            pass
        return catalog_voices()

    def stop(self) -> None:
        """Cancel active in-flight HTTP requests and halt playback."""
        with self._lock:
            for s in list(self._active_sessions):
                try:
                    s.close()
                except Exception:
                    pass
            self._active_sessions.clear()
        if hasattr(self._playback, "stop"):
            self._playback.stop()


class OpenAICompatibleSTTProvider(BaseSTTProvider):
    """Transcribe speech using an OpenAI-compatible /v1/audio/transcriptions HTTP endpoint."""

    def __init__(
        self,
        base_url: str = DEFAULT_STT_BASE_URL,
        api_key: Optional[str] = None,
        model: str = "whisper-large-v3-turbo",
        default_language: Optional[str] = "en",
        timeout: float = 60.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = model or "whisper-large-v3-turbo"
        self.default_language = default_language
        self.timeout = timeout

        self._avail_cache: Optional[Tuple[bool, float]] = None
        self._avail_ttl = 15.0

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        if self.api_key and self.api_key.lower() not in ("none", ""):
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @property
    def is_available(self) -> bool:
        now = time.monotonic()
        if self._avail_cache is not None:
            cached_res, cache_time = self._avail_cache
            if now - cache_time < self._avail_ttl:
                return cached_res

        url = f"{self.base_url}/models"
        is_ok = False
        try:
            resp = requests.get(url, headers=self._headers(), timeout=2.5)
            is_ok = resp.status_code in (200, 401, 403)
        except Exception:
            try:
                base_resp = requests.get(self.base_url, timeout=2.0)
                is_ok = base_resp.status_code < 500
            except Exception:
                is_ok = False

        self._avail_cache = (is_ok, now)
        return is_ok

    def transcribe(
        self,
        audio_data: str | Path | bytes,
        language: Optional[str] = None,
    ) -> str:
        filename = "audio.wav"
        raw_bytes: bytes

        if isinstance(audio_data, (str, Path)):
            audio_path = Path(audio_data)
            if not audio_path.exists():
                raise FileNotFoundError(f"Audio file does not exist: {audio_path}")
            filename = audio_path.name
            raw_bytes = audio_path.read_bytes()
        elif isinstance(audio_data, bytes):
            raw_bytes = audio_data
        else:
            raise TypeError(f"Unsupported audio_data type: {type(audio_data)}")

        if not raw_bytes:
            return ""

        url = f"{self.base_url}/audio/transcriptions"
        files = {
            "file": (filename, raw_bytes, "audio/wav"),
        }
        data: Dict[str, Any] = {
            "model": self.model,
        }
        lang = language or self.default_language
        if lang:
            data["language"] = lang

        logger.debug("POST %s (model=%s, size=%s bytes)", url, self.model, len(raw_bytes))
        resp = requests.post(
            url,
            files=files,
            data=data,
            headers=self._headers(),
            timeout=self.timeout,
        )

        if resp.status_code != 200:
            err_body = resp.text[:400]
            raise RuntimeError(
                f"OpenAI STT transcription failed (HTTP {resp.status_code}): {err_body}"
            )

        result_json = resp.json()
        transcript = result_json.get("text", "")
        return str(transcript).strip()
