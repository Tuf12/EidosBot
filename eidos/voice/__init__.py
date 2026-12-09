"""Voice I/O package for EidosBot (Kokoro-82M TTS + Parakeet TDT INT8 STT)."""

from eidos.voice.audio_capture import AudioRecorder
from eidos.voice.chunker import (
    CONVERSATIONAL_WINDOWS,
    DEFAULT_TTS_CHUNK_SIZES,
    split_for_conversational_playback,
    split_for_tts_playback,
    split_speech_chunks,
    take_conversational_window,
    text_for_speech,
)
from eidos.voice.factory import create_stt_provider, create_tts_provider
from eidos.voice.intercom import IntercomSession
from eidos.voice.providers.base import BaseSTTProvider, BaseTTSProvider
from eidos.voice.providers.native_kokoro import KokoroNativeProvider
from eidos.voice.providers.native_parakeet import ParakeetNativeProvider
from eidos.voice.providers.openai_speech import (
    OpenAICompatibleSTTProvider,
    OpenAICompatibleTTSProvider,
)
from eidos.voice.sanitize import sanitize_for_tts
from eidos.voice.speech_stream import SpeechStreamer
from eidos.voice.stt import ParakeetSTT
from eidos.voice.tts import KokoroTTS
from eidos.voice.voice_manager import VoiceManager

__all__ = [
    "AudioRecorder",
    "BaseSTTProvider",
    "BaseTTSProvider",
    "CONVERSATIONAL_WINDOWS",
    "DEFAULT_TTS_CHUNK_SIZES",
    "IntercomSession",
    "KokoroNativeProvider",
    "KokoroTTS",
    "OpenAICompatibleSTTProvider",
    "OpenAICompatibleTTSProvider",
    "ParakeetNativeProvider",
    "ParakeetSTT",
    "SpeechStreamer",
    "VoiceManager",
    "create_stt_provider",
    "create_tts_provider",
    "sanitize_for_tts",
    "split_for_conversational_playback",
    "split_for_tts_playback",
    "split_speech_chunks",
    "take_conversational_window",
    "text_for_speech",
]
