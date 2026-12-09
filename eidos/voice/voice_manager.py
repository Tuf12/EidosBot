"""Unified Voice Manager coordinating Speech-to-Text and Text-to-Speech."""

from __future__ import annotations

from contextlib import contextmanager
import logging
import os
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional

from eidos.voice.audio_capture import AudioRecorder
from eidos.voice.factory import create_stt_provider, create_tts_provider
from eidos.voice.providers.base import BaseSTTProvider, BaseTTSProvider
from eidos.voice.providers.native_kokoro import KokoroNativeProvider
from eidos.voice.providers.native_parakeet import ParakeetNativeProvider
from eidos.voice.speech_stream import SpeechStreamer
from eidos.voice.stt import ParakeetSTT
from eidos.voice.tts import KokoroTTS
from eidos.voice.tts_service import resolve_speed
from eidos.voice.voices import DEFAULT_VOICE_ID, normalize_voice_id

logger = logging.getLogger(__name__)


class VoiceManager:
    """Coordinates microphone recording, STT transcription, and TTS playback across pluggable providers."""

    def __init__(
        self,
        python_path: Optional[str] = None,
        voice_dir: Optional[str] = None,
        default_voice: str = DEFAULT_VOICE_ID,
        default_speed: float = 1.0,
        device: str = "cpu",
        stt_device: str = "cpu",
        hotkey_str: Optional[str] = None,
        config: Optional[Dict[str, Any]] = None,
        tts_provider: Optional[BaseTTSProvider] = None,
        stt_provider: Optional[BaseSTTProvider] = None,
    ):
        self.config = config or {}

        # 1. TTS Provider initialization
        if tts_provider is not None:
            self.tts_provider = tts_provider
        elif config is not None and ("tts" in config.get("voice", {}) or "voice" in config):
            self.tts_provider = create_tts_provider(config)
        else:
            self.tts_provider = KokoroNativeProvider(
                python_path=python_path,
                voice_dir=voice_dir,
                default_voice=normalize_voice_id(default_voice),
                default_speed=resolve_speed(default_speed),
                device=device,
            )

        # For backwards compatibility with direct .tts references
        if isinstance(self.tts_provider, KokoroNativeProvider):
            self.tts = self.tts_provider.tts
        else:
            self.tts = self.tts_provider

        self.speech_stream = SpeechStreamer(self.tts_provider)
        if getattr(self.tts_provider, "is_available", False):
            if hasattr(self.tts_provider, "warm"):
                threading.Thread(target=self.tts_provider.warm, name="eidos-tts-warm", daemon=True).start()

        # 2. STT Provider initialization
        if stt_provider is not None:
            self.stt_provider = stt_provider
        elif config is not None and ("stt" in config.get("voice", {}) or "voice" in config):
            self.stt_provider = create_stt_provider(config)
        else:
            self.stt_provider = ParakeetNativeProvider(
                python_path=python_path,
                voice_dir=voice_dir,
                device=stt_device,
            )

        # For backwards compatibility with direct .stt references
        if isinstance(self.stt_provider, ParakeetNativeProvider):
            self.stt = self.stt_provider.stt
        else:
            self.stt = self.stt_provider

        self.recorder = AudioRecorder()

        self.hotkey_str = hotkey_str
        self._hotkey_listener = None

        self._on_transcribed_callbacks: List[Callable[[str], None]] = []
        self._on_state_change_callbacks: List[Callable[[bool], None]] = []
        self._stt_active = False
        self._stt_cond = threading.Condition()
        self._stt_next_ticket = 0
        self._stt_serving_ticket = 0
        self._stt_recording = False
        self._stt_pending_jobs = 0
        self._stt_forced_hold = False

        if hotkey_str:
            self._init_hotkey(hotkey_str)

    def _init_hotkey(self, hotkey_str: str):
        """Set up push-to-talk toggle hotkey."""
        try:
            from pynput import keyboard

            def on_toggle():
                if self.is_recording():
                    self.stop_listening()
                else:
                    self.start_listening()

            self._hotkey_listener = keyboard.GlobalHotKeys({hotkey_str: on_toggle})
            self._hotkey_listener.daemon = True
            self._hotkey_listener.start()
            logger.info("Voice push-to-talk hotkey active on %s", hotkey_str)
        except Exception as e:
            logger.warning("Could not initialize voice push-to-talk hotkey (%s)", e)

    def register_on_transcribed(self, callback: Callable[[str], None]):
        """Register callback for when speech transcription finishes."""
        self._on_transcribed_callbacks.append(callback)

    def register_on_state_change(self, callback: Callable[[bool], None]):
        """Register callback for recording state changes (recording started / stopped)."""
        self._on_state_change_callbacks.append(callback)

    def is_recording(self) -> bool:
        """Check if microphone recording is in progress."""
        return self.recorder.is_recording

    @property
    def is_available(self) -> bool:
        """Check whether voice capabilities (TTS or STT) are available."""
        return getattr(self.tts_provider, "is_available", False) or getattr(self.stt_provider, "is_available", False)

    def _sync_stt_active(self) -> None:
        with self._stt_cond:
            active_now = bool(
                self._stt_recording or self._stt_pending_jobs > 0 or self._stt_forced_hold
            )
        self._stt_active = active_now
        if hasattr(self.speech_stream, "set_stt_active"):
            self.speech_stream.set_stt_active(active_now)

    def set_stt_active(self, active: bool) -> None:
        """Coordinate STT activity so TTS utterances queue instead of talking over active dictation."""
        with self._stt_cond:
            self._stt_forced_hold = bool(active)
        self._sync_stt_active()

    def pending_stt_count(self) -> int:
        with self._stt_cond:
            return self._stt_pending_jobs

    @contextmanager
    def stt_turn(self) -> Iterator[None]:
        """FIFO queue turn for STT transcription so concurrent STTs wait instead of cutting each other off."""
        with self._stt_cond:
            ticket = self._stt_next_ticket
            self._stt_next_ticket += 1
            self._stt_pending_jobs += 1
            active_ahead = self._stt_pending_jobs - 1
        self._sync_stt_active()
        if active_ahead > 0:
            logger.info("STT transcription queued (position #%d in queue)", active_ahead + 1)
        with self._stt_cond:
            while ticket != self._stt_serving_ticket:
                self._stt_cond.wait()
        try:
            yield
        finally:
            with self._stt_cond:
                self._stt_serving_ticket += 1
                self._stt_pending_jobs = max(0, self._stt_pending_jobs - 1)
                self._stt_cond.notify_all()
            self._sync_stt_active()

    def start_listening(self) -> str:
        """Begin audio capture without cutting off an already-active mic recording or queued STT."""
        if self.recorder.is_recording is True:
            logger.warning("STT mic recording already active; ignoring duplicate start.")
            return getattr(self.recorder, "_current_path", "") or ""
        with self._stt_cond:
            self._stt_recording = True
        self._sync_stt_active()
        self.stop_speaking()
        path = self.recorder.start_recording()
        for cb in self._on_state_change_callbacks:
            try:
                cb(True)
            except Exception as e:
                logger.error("Error in state change callback: %s", e)
        return path

    def stop_listening(self) -> str:
        """Finish audio capture, queue for FIFO STT transcription, and release TTS when queue empties."""
        wav_path = self.recorder.stop_recording()

        for cb in self._on_state_change_callbacks:
            try:
                cb(False)
            except Exception as e:
                logger.error("Error in state change callback: %s", e)

        if not wav_path or not os.path.exists(wav_path):
            with self._stt_cond:
                self._stt_recording = False
            self._sync_stt_active()
            return ""

        try:
            with self.stt_turn():
                with self._stt_cond:
                    self._stt_recording = False
                self._sync_stt_active()
                text = self.stt_provider.transcribe(wav_path)
            logger.info("Transcribed speech: '%s'", text)
            for cb in self._on_transcribed_callbacks:
                try:
                    cb(text)
                except Exception as e:
                    logger.error("Error in transcribed callback: %s", e)
            return text
        except Exception as e:
            logger.error("Error during speech transcription: %s", e)
            return ""
        finally:
            with self._stt_cond:
                self._stt_recording = False
            self._sync_stt_active()
            try:
                if os.path.exists(wav_path):
                    os.remove(wav_path)
            except Exception:
                pass

    def is_speaking(self) -> bool:
        """Check if TTS playback or progressive synthesis is currently active."""
        if hasattr(self, "speech_stream") and hasattr(self.speech_stream, "is_speaking"):
            if self.speech_stream.is_speaking():
                return True
        if hasattr(self, "tts_provider") and getattr(self.tts_provider, "is_playing", False):
            return True
        if hasattr(self, "tts") and getattr(self.tts, "is_playing", False):
            return True
        return False

    def speak(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        blocking: bool = False,
        interrupt: bool = False,
    ) -> bool:
        """Speak an alert or short message, queuing behind active TTS/STT unless interrupt=True."""
        if not blocking:
            return self.speech_stream.speak_text(text=text, voice=voice, speed=speed, interrupt=interrupt)
        self.speech_stream.stop()
        if hasattr(self.tts_provider, "speak"):
            return self.tts_provider.speak(text=text, voice=voice, speed=speed, blocking=blocking)
        return self.tts.speak(text=text, voice=voice, speed=speed, blocking=blocking)

    def speak_response(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        interrupt: bool = False,
    ) -> bool:
        """Speak a chat reply using progressive clips, queuing behind active TTS/STT unless interrupt=True."""
        return self.speech_stream.speak_text(text=text, voice=voice, speed=speed, interrupt=interrupt)

    def playback_snapshot(self) -> dict:
        """Position and transport state for the desktop speech bar."""
        playback = getattr(self.tts_provider, "_playback", None) or getattr(self.tts, "_playback", None)
        session = getattr(playback, "session", None)
        if session is None:
            return {"active": False}
        return session.snapshot()

    def pause_playback(self) -> None:
        playback = getattr(self.tts_provider, "_playback", None) or getattr(self.tts, "_playback", None)
        session = getattr(playback, "session", None)
        if session is not None:
            session.pause()

    def resume_playback(self) -> None:
        playback = getattr(self.tts_provider, "_playback", None) or getattr(self.tts, "_playback", None)
        session = getattr(playback, "session", None)
        if session is not None:
            session.resume()

    def seek_playback(self, seconds: float) -> None:
        playback = getattr(self.tts_provider, "_playback", None) or getattr(self.tts, "_playback", None)
        session = getattr(playback, "session", None)
        if session is not None:
            session.seek_by(seconds)

    def stop_speaking(self):
        """Silence playback and cancel active synthesis."""
        self.speech_stream.stop()
        if hasattr(self.tts_provider, "stop"):
            self.tts_provider.stop()
        elif hasattr(self.tts, "stop"):
            self.tts.stop()

    def update_config(self, new_config: Dict[str, Any]) -> None:
        """Dynamically apply updated voice configuration (backends, voices, speed)."""
        self.config = new_config or {}
        voice_cfg = self.config.get("voice", {})
        tts_cfg = voice_cfg.get("tts") or {}
        stt_cfg = voice_cfg.get("stt") or {}

        # Re-create or update TTS provider if backend/settings provided
        if tts_cfg:
            try:
                new_tts = create_tts_provider(self.config)
                if hasattr(self.tts_provider, "shutdown"):
                    try:
                        self.tts_provider.shutdown()
                    except Exception:
                        pass
                self.tts_provider = new_tts
                if isinstance(new_tts, KokoroNativeProvider):
                    self.tts = new_tts.tts
                else:
                    self.tts = new_tts
                self.speech_stream.tts = self.tts_provider
                logger.info("VoiceManager dynamic TTS provider updated: %s", type(self.tts_provider).__name__)
            except Exception as exc:
                logger.error("Failed to dynamically update TTS provider: %s", exc)

        # Re-create or update STT provider if backend/settings provided
        if stt_cfg:
            try:
                new_stt = create_stt_provider(self.config)
                self.stt_provider = new_stt
                if isinstance(new_stt, ParakeetNativeProvider):
                    self.stt = new_stt.stt
                else:
                    self.stt = new_stt
                logger.info("VoiceManager dynamic STT provider updated: %s", type(self.stt_provider).__name__)
            except Exception as exc:
                logger.error("Failed to dynamically update STT provider: %s", exc)

    def shutdown(self):
        """Stop recordings, hotkey listeners, and playback."""
        self.recorder.cancel_recording()
        self.stop_speaking()
        if hasattr(self.tts_provider, "shutdown"):
            self.tts_provider.shutdown()
        elif hasattr(self.tts, "shutdown"):
            self.tts.shutdown()
        if self._hotkey_listener:
            try:
                self._hotkey_listener.stop()
            except Exception:
                pass
