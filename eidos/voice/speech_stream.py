"""Queued TTS pipeline: synthesize the next clip while the current one plays."""

from __future__ import annotations

from collections import deque
import logging
import os
import queue
import threading
import time
from typing import Deque, List, Optional, Tuple, Union

from eidos.voice.providers.base import BaseTTSProvider
from eidos.voice.tts import KokoroTTS
from eidos.voice.tts_service import prepare_stream

logger = logging.getLogger(__name__)

_SENTINEL = object()


class SpeechStreamer:
    """Progressive audio playback pipeline supporting both native and OpenAI TTS providers."""

    def __init__(self, tts: Union[KokoroTTS, BaseTTSProvider]):
        self.tts = tts
        self._lock = threading.Lock()
        self._generation = 0
        self._synth_q: queue.Queue = queue.Queue()
        self._play_q: queue.Queue = queue.Queue()
        self._feed_buffer = ""
        self._feed_stage = 0
        self._started = False
        self._is_synthesizing = False
        self._is_playing = False
        self._feed_voice: Optional[str] = None
        self._feed_speed: Optional[float] = None
        self._low_latency: bool = False
        self._utterance_q: Deque[Tuple[str, Optional[str], Optional[float], List[str]]] = deque()
        self._utterance_active: bool = False
        self._stt_active: bool = False

    def _session(self):
        playback = getattr(self.tts, "_playback", None)
        return getattr(playback, "session", None)

    def _use_session(self) -> bool:
        playback = getattr(self.tts, "_playback", None)
        session = self._session()
        return bool(
            playback is not None
            and getattr(playback, "uses_native_audio", False)
            and session is not None
            and session.available
        )

    def is_speaking(self) -> bool:
        """Return True if speech streaming is actively synthesizing, playing, or holding queued speech."""
        session = self._session()
        if session is not None and session.active:
            if session.busy():
                return True
            return (
                self._utterance_active
                or self._is_synthesizing
                or (not self._synth_q.empty())
                or (not self._play_q.empty())
            )
        return (
            self._utterance_active
            or self._is_synthesizing
            or self._is_playing
            or (not self._synth_q.empty())
            or (not self._play_q.empty())
            or getattr(self.tts, "is_playing", False)
        )

    def queued_count(self) -> int:
        with self._lock:
            return len(self._utterance_q)

    def set_stt_active(self, active: bool) -> None:
        """Hold new assistant TTS in queue while STT recording/transcription is active."""
        should_flush = False
        with self._lock:
            self._stt_active = bool(active)
            if not self._stt_active and not self._utterance_active and self._utterance_q:
                should_flush = True
        if should_flush:
            self._dispatch_next_utterance()

    def _ensure_workers(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._synth_loop, name="eidos-tts-synth", daemon=True).start()
        threading.Thread(target=self._play_loop, name="eidos-tts-play", daemon=True).start()

    def _enqueue_or_start_utterance(
        self,
        text: str,
        voice: Optional[str],
        speed: Optional[float],
        pieces: List[str],
        interrupt: bool = False,
    ) -> bool:
        if interrupt:
            self.stop()

        queued = False
        gen = 0
        session = self._session()
        session_busy = bool(session is not None and session.active and session.busy())
        with self._lock:
            busy = (
                self._stt_active
                or self._utterance_active
                or self._is_synthesizing
                or self._is_playing
                or session_busy
                or (not self._synth_q.empty())
                or (not self._play_q.empty())
            )
            if not interrupt and busy:
                self._utterance_q.append((text, voice, speed, pieces))
                queued = True
                q_len = len(self._utterance_q)
            else:
                self._utterance_active = True
                gen = self._generation

        if queued:
            logger.info(
                "Queued TTS utterance (%d chars; queue=%d, stt_active=%s).",
                len(text),
                q_len,
                self._stt_active,
            )
            return True

        self._ensure_workers()
        if self._use_session():
            self._session().begin()
        logger.info(
            "Speaking reply in %d TTS piece(s) (first %d chars, voice=%s, speed=%s).",
            len(pieces),
            len(pieces[0]),
            voice,
            speed,
        )
        self._synth_q.put((gen, text, voice, speed, pieces, True))
        return True

    def _dispatch_next_utterance(self) -> None:
        item = None
        gen = 0
        with self._lock:
            if self._stt_active or self._utterance_active or not self._utterance_q:
                return
            item = self._utterance_q.popleft()
            self._utterance_active = True
            gen = self._generation

        if item is None:
            return
        text, voice, speed, pieces = item
        self._ensure_workers()
        if self._use_session():
            self._session().begin()
        logger.info(
            "Starting queued TTS utterance in %d piece(s) (first %d chars, voice=%s, speed=%s).",
            len(pieces),
            len(pieces[0]),
            voice,
            speed,
        )
        self._synth_q.put((gen, text, voice, speed, pieces, True))

    def speak_text(
        self,
        text: str,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        interrupt: bool = False,
    ) -> bool:
        """Chunk a reply and play it, queuing behind active TTS or active STT unless interrupt=True."""
        prepared = prepare_stream(
            text,
            voice=voice,
            speed=speed,
            default_voice=self.tts.default_voice,
            default_speed=self.tts.default_speed,
        )
        if not prepared or not prepared.pieces:
            logger.debug("Speech streamer skipped empty/non-spoken text.")
            return False

        return self._enqueue_or_start_utterance(
            text=prepared.text,
            voice=prepared.voice,
            speed=prepared.speed,
            pieces=prepared.pieces,
            interrupt=interrupt,
        )

    def begin(
        self,
        voice: Optional[str] = None,
        speed: Optional[float] = None,
        low_latency: bool = False,
    ) -> None:
        """Start a streaming utterance (feed tokens, then finish)."""
        self.stop()
        self._ensure_workers()
        with self._lock:
            self._feed_voice = voice
            self._feed_speed = speed
            self._feed_stage = 0
            self._low_latency = low_latency

    def feed(self, delta: str) -> None:
        """Append streaming text and emit clips when window targets are met."""
        if not delta:
            return
        self._ensure_workers()
        with self._lock:
            self._feed_buffer += delta
            voice = self._feed_voice
            speed = self._feed_speed
            low_latency = self._low_latency
            gen = self._generation
            emitted: List[str] = []
            while True:
                piece, remainder, stage = self._take_feed_piece(
                    self._feed_buffer,
                    self._feed_stage,
                    low_latency=low_latency,
                )
                if not piece:
                    break
                self._feed_buffer = remainder
                self._feed_stage = stage
                emitted.append(piece)
        for piece in emitted:
            self._synth_q.put((gen, piece, voice, speed, [piece], False))

    def finish(self) -> None:
        """Flush remaining buffered stream text as final clip(s)."""
        with self._lock:
            voice = self._feed_voice
            speed = self._feed_speed
            gen = self._generation
            buffer = self._feed_buffer
            low_latency = self._low_latency
            self._feed_buffer = ""
            self._feed_stage = 0

        prepared = prepare_stream(
            buffer,
            voice=voice,
            speed=speed,
            default_voice=self.tts.default_voice,
            default_speed=self.tts.default_speed,
        )
        if not prepared:
            return

        from eidos.voice.chunker import split_for_conversational_playback

        pieces = (
            split_for_conversational_playback(prepared.text)
            if low_latency
            else prepared.pieces
        ) or prepared.pieces

        last = len(pieces) - 1
        for index, piece in enumerate(pieces):
            self._synth_q.put(
                (gen, piece, prepared.voice, prepared.speed, [piece], index == last)
            )

    def stop(self) -> None:
        """Cancel queued clips and stop the current player (instant barge-in)."""
        self._is_synthesizing = False
        self._is_playing = False
        with self._lock:
            self._generation += 1
            self._utterance_active = False
            self._utterance_q.clear()
            self._feed_buffer = ""
            self._feed_stage = 0
            self._feed_voice = None
            self._feed_speed = None
        self._drain(self._synth_q)
        self._drain(self._play_q)
        self.tts.stop()

    def abort_speech(self) -> None:
        """Explicit instant barge-in cutoff: silence audio immediately."""
        self.stop()

    @staticmethod
    def _drain(q: queue.Queue) -> None:
        while True:
            try:
                q.get_nowait()
            except queue.Empty:
                break

    def _take_feed_piece(
        self,
        buffer: str,
        stage: int,
        low_latency: bool = False,
    ) -> tuple[str, str, int]:
        from eidos.voice.chunker import (
            BODY_MAX,
            CONVERSATIONAL_BODY_MAX,
            CONVERSATIONAL_WINDOWS,
            WINDOWS,
            take_conversational_window,
            take_window,
        )

        text = (buffer or "").strip()
        if not text:
            return "", "", stage

        windows = CONVERSATIONAL_WINDOWS if low_latency else WINDOWS
        body_max = CONVERSATIONAL_BODY_MAX if low_latency else BODY_MAX

        if stage < len(windows):
            min_chars, max_chars = windows[stage]
        else:
            min_chars, max_chars = 1, body_max

        if len(text) < min_chars:
            return "", buffer, stage

        if low_latency:
            piece = take_conversational_window(text, min_chars, max_chars)
        else:
            piece = take_window(text, min_chars, max_chars)

        if not piece:
            return "", buffer, stage
        remainder = text[len(piece) :].lstrip()
        next_stage = stage + 1 if stage < len(windows) else stage
        return piece, remainder, next_stage

    def _synth_loop(self) -> None:
        while True:
            item = self._synth_q.get()
            if item is _SENTINEL:
                return
            gen, text, voice, speed, pieces, final = item
            if gen != self._generation:
                continue
            self._is_synthesizing = True
            try:
                # Stream each Kokoro chunk to the play queue as soon as it is ready
                # (OptimalX speakStream onChunk — do NOT buffer the full utterance first).
                for wav_path in self.tts.synthesize_stream(
                    text=text,
                    voice=voice,
                    speed=speed,
                    pieces=pieces,
                ):
                    if gen != self._generation:
                        self._cleanup_wav(wav_path)
                        break
                    self._play_q.put((gen, wav_path))
            except Exception as e:
                logger.error("TTS clip synthesis failed: %s", e)
                continue
            finally:
                self._is_synthesizing = False
                if final and gen == self._generation:
                    self._play_q.put((gen, None))

    def _play_loop(self) -> None:
        """Play Kokoro stream chunks back-to-back as they arrive."""
        while True:
            item = self._play_q.get()
            if item is _SENTINEL:
                return
            gen, wav_path = item
            if wav_path is None:
                if gen == self._generation:
                    session = self._session()
                    if session is not None and session.active:
                        session.mark_complete()
                        while gen == self._generation and session.busy() and not self._stt_active:
                            time.sleep(0.05)
                    with self._lock:
                        if gen == self._generation:
                            self._utterance_active = False
                    self._dispatch_next_utterance()
                continue
            if gen != self._generation:
                self._cleanup_wav(wav_path)
                continue
            self._is_playing = True
            try:
                playback = self.tts._playback
                session = self._session()
                if self._use_session():
                    pcm, sample_rate = playback.load_pcm(wav_path)
                    if gen != self._generation:
                        continue
                    session = self._session()
                    if session is not None and session.active:
                        session.append(pcm, sample_rate)
                elif playback.uses_native_audio:
                    pcm, sample_rate = playback.load_pcm(wav_path)
                    playback.play_pcm(pcm, sample_rate, blocking=True)
                else:
                    self.tts.play_audio(wav_path, blocking=True, interrupt=False)
            except Exception as e:
                logger.error("TTS clip playback failed: %s", e)
                self._seal_recording(gen)
            finally:
                if not self._use_session():
                    self._is_playing = False
                self._cleanup_wav(wav_path)

    def _seal_recording(self, gen: int) -> None:
        """Keep audio already recorded when a later chunk fails and nothing else is queued."""
        if gen != self._generation or self._is_synthesizing:
            return
        if not self._synth_q.empty() or not self._play_q.empty():
            return
        session = self._session()
        if session is not None and session.active:
            session.mark_complete()

    @staticmethod
    def _cleanup_wav(wav_path: str) -> None:
        try:
            if wav_path and os.path.exists(wav_path):
                os.remove(wav_path)
        except Exception:
            pass
