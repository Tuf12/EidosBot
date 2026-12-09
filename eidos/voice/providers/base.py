"""Abstract base interfaces for Speech-to-Text and Text-to-Speech providers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


class BaseTTSProvider(ABC):
    """Abstract interface for text-to-speech synthesis providers."""

    default_voice: str
    default_speed: float

    @abstractmethod
    def synthesize(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        out_path: Optional[str] = None,
    ) -> str:
        """Synthesize text into a WAV file and return the absolute file path."""
        ...

    @abstractmethod
    def synthesize_stream(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        pieces: Optional[List[str]] = None,
    ) -> Iterator[str]:
        """Synthesize text progressively, yielding WAV file paths for each chunk."""
        ...

    @abstractmethod
    def list_voices(self) -> List[Dict[str, Any]]:
        """Return catalog of available voices with metadata (id, label, locale, gender)."""
        ...

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Check whether the provider backend is reachable and initialized."""
        ...

    @property
    def is_playing(self) -> bool:
        """Check whether audio playback is actively playing sound."""
        return False

    def play_audio(self, wav_path: str, blocking: bool = False, interrupt: bool = True) -> bool:
        """Play a WAV audio file."""
        return False

    def speak(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        blocking: bool = False,
    ) -> bool:
        """Synthesize and play an audio clip."""
        try:
            wav_path = self.synthesize(text=text, voice=voice, speed=speed)
            return self.play_audio(wav_path, blocking=blocking, interrupt=True)
        except Exception:
            return False

    def stop(self) -> None:
        """Cancel active or queued synthesis operations if supported."""
        pass

    def shutdown(self) -> None:
        """Release any background workers, sockets, or audio resources."""
        self.stop()


class BaseSTTProvider(ABC):
    """Abstract interface for speech-to-text transcription providers."""

    @abstractmethod
    def transcribe(
        self,
        audio_data: str | Path | bytes,
        language: Optional[str] = None,
    ) -> str:
        """Transcribe an audio file (path) or raw bytes into text."""
        ...

    @property
    @abstractmethod
    def is_available(self) -> bool:
        """Check whether the STT provider backend is reachable and ready."""
        ...
