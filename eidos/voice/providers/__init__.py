"""Voice providers package for EidosBot."""

from eidos.voice.providers.base import BaseSTTProvider, BaseTTSProvider
from eidos.voice.providers.native_kokoro import KokoroNativeProvider
from eidos.voice.providers.native_parakeet import ParakeetNativeProvider
from eidos.voice.providers.openai_speech import (
    OpenAICompatibleSTTProvider,
    OpenAICompatibleTTSProvider,
)

__all__ = [
    "BaseSTTProvider",
    "BaseTTSProvider",
    "KokoroNativeProvider",
    "ParakeetNativeProvider",
    "OpenAICompatibleSTTProvider",
    "OpenAICompatibleTTSProvider",
]
