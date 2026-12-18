import { useState, useRef, useCallback, useEffect } from 'react';

interface UseAudioPlaybackOptions {
  token: string;
  defaultVoice?: string;
  onAutoSpeakFailed?: (messageId: string) => void;
  onPlaybackStarted?: (messageId: string) => void;
}

export type SpeechQueueResult = 'started' | 'queued' | 'skipped';

interface SpeechRequest {
  text: string;
  messageId?: string;
  voice?: string;
  autoAttempt?: boolean;
}

interface LiveMeta {
  ok?: boolean;
  title?: string;
  cues?: number[];
  duration?: number;
  speechStart?: number;
  complete?: boolean;
  error?: string | null;
}

const SEEK_SEC = 5;

// Ultra-short silent WAV data URI to unlock audio on mobile / Safari user gesture without network
const SILENT_AUDIO_URI = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQQAAAAAAA==';

function cleanSpeechText(text: string): string {
  return text
    .replace(/<(?:thought|thinking)>[\s\S]*?<\/(?:thought|thinking)>/gi, '')
    .replace(/<recall>[\s\S]*?<\/recall>/gi, '')
    .replace(/<(?:thought|thinking)>[\s\S]*$/gi, '')
    .replace(/<recall>[\s\S]*$/gi, '')
    .replace(/<[^>]+>/g, ' ')
    .replace(/```[\s\S]*?```/g, ' Code snippet omitted. ')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/[#*_~>]/g, '')
    .replace(/[\u{1F300}-\u{1F9FF}\u{2600}-\u{26FF}\u{2700}-\u{27BF}]/gu, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function clipTitle(text: string): string {
  const flat = text.replace(/\s+/g, ' ').trim();
  if (!flat) return 'EidosBot';
  if (flat.length <= 80) return flat;
  return `${flat.slice(0, 77)}…`;
}

function authHeaders(token: string): HeadersInit {
  return token ? { Authorization: `Bearer ${token}` } : {};
}

function liveUrl(id: string, token: string): string {
  const tokenQuery = token ? `?token=${encodeURIComponent(token)}` : '';
  return `/api/tts/live/${encodeURIComponent(id)}${tokenQuery}`;
}

function fileUrl(id: string, token: string, version?: number): string {
  const params = new URLSearchParams();
  if (token) params.set('token', token);
  if (version !== undefined) {
    params.set('v', String(Math.max(0, Math.round(version * 1000))));
  }
  return `/api/tts/live/${encodeURIComponent(id)}/file?${params.toString()}`;
}

function setPlaybackSessionType() {
  const nav = navigator as Navigator & { audioSession?: { type: string } };
  try {
    if (nav.audioSession) nav.audioSession.type = 'playback';
  } catch {
    /* ignore */
  }
}

export function useAudioPlayback({
  token,
  defaultVoice = 'bm_george',
  onAutoSpeakFailed,
  onPlaybackStarted,
}: UseAudioPlaybackOptions) {
  const [isPlaying, setIsPlaying] = useState(false);
  const [playbackActive, setPlaybackActive] = useState(false);
  const [isPaused, setIsPaused] = useState(false);
  const [playingMessageId, setPlayingMessageId] = useState<string | null>(null);
  const [isBuffering, setIsBuffering] = useState(false);
  const [position, setPosition] = useState(0);
  const [duration, setDuration] = useState(0);
  const [autoSpeak, setAutoSpeak] = useState<boolean>(() => localStorage.getItem('eidos_auto_speak') === 'true');
  const [playbackError, setPlaybackError] = useState<string | null>(null);

  const tokenRef = useRef(token);
  const voiceRef = useRef(defaultVoice);
  tokenRef.current = token;
  voiceRef.current = defaultVoice;

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const sessionRef = useRef<string | null>(null);
  const messageIdRef = useRef<string | null>(null);
  const cuesRef = useRef<number[]>([]);
  const durationRef = useRef(0);
  const positionRef = useRef(0);
  const pollRef = useRef<number | null>(null);
  const titleRef = useRef('EidosBot');
  const isActualSpeechRef = useRef(false);
  const isBufferingRef = useRef(false);
  const activeUtteranceRef = useRef(false);
  const isPausedRef = useRef(false);
  const sttActiveRef = useRef(false);
  const playbackErrorRef = useRef<string | null>(null);
  const lastRequestRef = useRef<{ text: string; messageId?: string; voice?: string } | null>(null);
  const pendingQueueRef = useRef<SpeechRequest[]>([]);
  const startPlaybackRef = useRef<
    (text: string, messageId?: string, voice?: string, autoAttempt?: boolean) => void
  >(() => {});
  const onAutoSpeakFailedRef = useRef(onAutoSpeakFailed);
  onAutoSpeakFailedRef.current = onAutoSpeakFailed;
  const onPlaybackStartedRef = useRef(onPlaybackStarted);
  onPlaybackStartedRef.current = onPlaybackStarted;
  const sessionAutoRef = useRef<Map<string, { messageId?: string; auto: boolean }>>(new Map());
  const reportAutoFailureRef = useRef<(sessionId: string | null) => void>(() => {});
  reportAutoFailureRef.current = (sessionId) => {
    if (!sessionId) return;
    const meta = sessionAutoRef.current.get(sessionId);
    if (!meta?.auto || !meta.messageId) return;
    sessionAutoRef.current.delete(sessionId);
    onAutoSpeakFailedRef.current?.(meta.messageId);
  };

  const setBufferingState = useCallback((val: boolean) => {
    isBufferingRef.current = val;
    setIsBuffering(val);
  }, []);

  const setPlaybackErrorState = useCallback((val: string | null) => {
    playbackErrorRef.current = val;
    setPlaybackError(val);
  }, []);

  const drainNextQueued = useCallback(() => {
    if (sttActiveRef.current || (activeUtteranceRef.current && !isPausedRef.current)) return false;
    const next = pendingQueueRef.current.shift();
    if (!next) return false;
    startPlaybackRef.current(next.text, next.messageId, next.voice, next.autoAttempt);
    return true;
  }, []);

  const ensureAudio = useCallback(() => {
    if (audioRef.current) return audioRef.current;
    const audio = document.createElement('audio');
    audio.setAttribute('playsinline', 'true');
    audio.setAttribute('webkit-playsinline', 'true');
    audio.preload = 'auto';
    audio.style.cssText = 'position:fixed;width:0;height:0;opacity:0;pointer-events:none;';

    audio.ontimeupdate = () => {
      if (!isActualSpeechRef.current) return;
      const cur = audio.currentTime || 0;
      positionRef.current = cur;
      setPosition(cur);
      if (Number.isFinite(audio.duration) && audio.duration > 0) {
        durationRef.current = audio.duration;
        setDuration(audio.duration);
      }
      publishMedia('playing');
    };

    audio.ondurationchange = () => {
      if (!isActualSpeechRef.current) return;
      if (Number.isFinite(audio.duration) && audio.duration > 0) {
        durationRef.current = audio.duration;
        setDuration(audio.duration);
      }
    };

    audio.onplaying = () => {
      if (!isActualSpeechRef.current) return;
      activeUtteranceRef.current = true;
      isPausedRef.current = false;
      setBufferingState(false);
      setIsPlaying(true);
      setIsPaused(false);
      if (messageIdRef.current) onPlaybackStartedRef.current?.(messageIdRef.current);
      publishMedia('playing');
    };

    audio.onpause = () => {
      if (!isActualSpeechRef.current) return;
      if (audio.ended) return;
      isPausedRef.current = true;
      setIsPlaying(false);
      setIsPaused(true);
      publishMedia('paused');
    };

    audio.onwaiting = () => {
      if (!isActualSpeechRef.current) return;
      if (!audio.paused && !audio.ended) {
        setBufferingState(true);
      }
    };

    audio.onended = () => {
      if (!isActualSpeechRef.current) return;
      activeUtteranceRef.current = false;
      isPausedRef.current = true;
      setIsPlaying(false);
      setIsPaused(true);
      setBufferingState(false);
      const total = durationRef.current || audio.duration || positionRef.current;
      setPosition(total);
      positionRef.current = total;

      // If another utterance (e.g. Worker or Intercom) is queued, play it next
      if (drainNextQueued()) {
        return;
      }

      // Switch to the saved /file endpoint so all future seeks / replay are instant on the completed file
      const sid = sessionRef.current;
      if (sid && !audio.src.includes('/file')) {
        audio.src = fileUrl(sid, tokenRef.current, total);
        audio.currentTime = total;
      }
      publishMedia('paused');
    };

    audio.onerror = () => {
      if (!isActualSpeechRef.current) return;
      setBufferingState(false);
      const sid = sessionRef.current;
      // If live stream had an issue, try falling back to the saved file at the paused position
      if (sid && !audio.src.includes('/file') && durationRef.current > 0) {
        const savedPos = positionRef.current || 0;
        audio.src = fileUrl(sid, tokenRef.current, durationRef.current);
        if (savedPos > 0) {
          audio.currentTime = savedPos;
        }
        void audio.play().catch(() => {
          activeUtteranceRef.current = false;
          isPausedRef.current = true;
          setIsPlaying(false);
          setIsPaused(true);
          setPlaybackErrorState('Could not resume audio. Tap Play to try again.');
          reportAutoFailureRef.current(sid);
        });
        return;
      }
      activeUtteranceRef.current = false;
      isPausedRef.current = true;
      setIsPlaying(false);
      setIsPaused(true);
      reportAutoFailureRef.current(sid);
      if (!drainNextQueued()) {
        setPlaybackErrorState('Could not play audio. Tap Play to try again.');
      }
    };

    document.body.appendChild(audio);
    audioRef.current = audio;
    return audio;
  }, []);

  const publishMedia = (state: 'playing' | 'paused' | 'none') => {
    try {
      if (!('mediaSession' in navigator)) return;
      if (state === 'none') {
        navigator.mediaSession.playbackState = 'none';
        return;
      }
      const origin = window.location.origin;
      navigator.mediaSession.metadata = new MediaMetadata({
        title: titleRef.current || 'EidosBot',
        artist: 'EidosBot',
        album: 'Voice',
        artwork: [
          { src: `${origin}/icons/icon-192.png`, sizes: '192x192', type: 'image/png' },
          { src: `${origin}/icons/icon-512.png`, sizes: '512x512', type: 'image/png' },
        ],
      });
      navigator.mediaSession.playbackState = state;
      const audio = audioRef.current;
      const total = durationRef.current || (audio && Number.isFinite(audio.duration) ? audio.duration : 0);
      const pos = Math.max(0, audio?.currentTime || 0);
      if (total > 0 && 'setPositionState' in navigator.mediaSession) {
        navigator.mediaSession.setPositionState({
          duration: total,
          playbackRate: audio?.playbackRate || 1,
          position: Math.min(pos, total),
        });
      }
    } catch {
      /* ignore */
    }
  };

  const stopPolling = () => {
    if (pollRef.current != null) {
      window.clearInterval(pollRef.current);
      pollRef.current = null;
    }
  };

  const cancelSession = (id: string | null) => {
    if (!id) return;
    const auth = tokenRef.current;
    void fetch(liveUrl(id, auth), { method: 'DELETE', headers: authHeaders(auth) }).catch(() => {});
  };

  const startPolling = (id: string) => {
    stopPolling();
    const tick = async () => {
      if (sessionRef.current !== id) return;
      try {
        const res = await fetch(`/api/tts/live/${encodeURIComponent(id)}/meta`, {
          headers: authHeaders(tokenRef.current),
        });
        if (!res.ok || sessionRef.current !== id) return;
        const meta = (await res.json()) as LiveMeta;

        if (Array.isArray(meta.cues)) {
          cuesRef.current = meta.cues;
        }
        if (typeof meta.duration === 'number' && meta.duration > 0) {
          durationRef.current = meta.duration;
          setDuration(meta.duration);
        }
        if (meta.title) {
          titleRef.current = meta.title;
        }
        if (meta.error) {
          activeUtteranceRef.current = false;
          isPausedRef.current = true;
          setIsPlaying(false);
          setIsPaused(true);
          setPlaybackErrorState(meta.error);
          setBufferingState(false);
          stopPolling();
          reportAutoFailureRef.current(id);
          drainNextQueued();
          return;
        }

        if (meta.complete) {
          stopPolling();
          setBufferingState(false);
          if (typeof meta.duration === 'number' && meta.duration > 0) {
            durationRef.current = meta.duration;
            setDuration(meta.duration);
          }
          // If paused while the live stream finished, proactively switch to the seekable /file URL
          const audio = audioRef.current;
          if (audio && audio.paused && !audio.src.includes('/file') && durationRef.current > 0) {
            const savedPos = positionRef.current || audio.currentTime || 0;
            audio.src = fileUrl(id, tokenRef.current, durationRef.current);
            if (savedPos > 0) {
              audio.currentTime = savedPos;
            }
          }
        }
      } catch {
        /* ignore polling errors */
      }
    };
    void tick();
    pollRef.current = window.setInterval(() => void tick(), 600);
  };

  // Pre-arm mobile audio element on user tap without any network latency or dead air
  const armBackgroundPlayback = useCallback(() => {
    const audio = ensureAudio();
    if (
      sttActiveRef.current ||
      (activeUtteranceRef.current && !isPausedRef.current) ||
      (isActualSpeechRef.current && audio && !audio.paused && !audio.ended)
    ) {
      return;
    }
    try {
      audio.src = SILENT_AUDIO_URI;
      void audio.play().catch(() => {});
    } catch {
      /* ignore */
    }
  }, [ensureAudio]);

  const releaseBackgroundArm = useCallback(() => {
    if (!isActualSpeechRef.current && !activeUtteranceRef.current) {
      const audio = audioRef.current;
      if (audio) {
        audio.pause();
        audio.src = '';
      }
    }
  }, []);

  const startNewPlayback = useCallback(
    (text: string, messageId?: string, voice?: string, autoAttempt = false) => {
      const clean = cleanSpeechText(text);
      if (!clean) return;
      if (voice) voiceRef.current = voice;

      setPlaybackSessionType();
      const audio = ensureAudio();

      // Starting NEW audio: cancel old session and stop polling
      if (sessionRef.current) {
        cancelSession(sessionRef.current);
      }
      stopPolling();

      const id = crypto.randomUUID();
      sessionRef.current = id;
      messageIdRef.current = messageId || null;
      sessionAutoRef.current.set(id, { messageId, auto: autoAttempt });
      lastRequestRef.current = { text, messageId, voice: voiceRef.current };
      isActualSpeechRef.current = true;
      activeUtteranceRef.current = true;
      isPausedRef.current = false;
      cuesRef.current = [];
      durationRef.current = 0;
      positionRef.current = 0;

      titleRef.current = clipTitle(clean);
      setPlayingMessageId(messageId || null);
      setPlaybackActive(true);
      setBufferingState(true);
      setIsPlaying(false);
      setIsPaused(false);
      setPlaybackErrorState(null);
      setPosition(0);
      setDuration(0);
      publishMedia('playing');

      // 1. Submit text to server
      fetch(liveUrl(id, tokenRef.current), {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...authHeaders(tokenRef.current),
        },
        body: JSON.stringify({ text: clean, voice: voiceRef.current }),
      })
        .then(async (res) => {
          if (!res.ok) {
            const data = (await res.json().catch(() => ({}))) as { error?: string };
            throw new Error(data.error || `Voice server error (${res.status})`);
          }
        })
        .catch((err) => {
          if (sessionRef.current === id) {
            activeUtteranceRef.current = false;
            isPausedRef.current = true;
            setIsPlaying(false);
            setIsPaused(true);
            setBufferingState(false);
            setPlaybackErrorState(err instanceof Error ? err.message : 'Could not reach voice server');
            reportAutoFailureRef.current(id);
            drainNextQueued();
          }
        });

      // 2. Play live stream from 0:00 (starts outputting audio as soon as sentence 1 is synthesized)
      audio.src = liveUrl(id, tokenRef.current);
      void audio.play().catch(() => {
        if (sessionRef.current !== id) return;
        activeUtteranceRef.current = false;
        isPausedRef.current = true;
        setIsPlaying(false);
        setIsPaused(true);
        setBufferingState(false);
        setPlaybackErrorState('Playback was blocked. Tap Play to listen.');
        reportAutoFailureRef.current(id);
        drainNextQueued();
      });

      // 3. Poll for metadata and completion
      startPolling(id);
    },
    [ensureAudio, setBufferingState, setPlaybackErrorState, drainNextQueued]
  );

  startPlaybackRef.current = startNewPlayback;

  const queueText = useCallback(
    (text: string, messageId?: string, voice?: string, autoAttempt = false): SpeechQueueResult => {
      const clean = cleanSpeechText(text);
      if (!clean) return 'skipped';
      const audio = audioRef.current;
      const isBusy =
        sttActiveRef.current ||
        (activeUtteranceRef.current && !isPausedRef.current) ||
        (isActualSpeechRef.current &&
          (isBufferingRef.current || Boolean(audio && !audio.paused && !audio.ended)));

      if (isBusy) {
        if (messageId) {
          if (messageId === messageIdRef.current) return 'queued';
          if (pendingQueueRef.current.some((item) => item.messageId === messageId)) return 'queued';
        }
        pendingQueueRef.current.push({ text, messageId, voice, autoAttempt });
        return 'queued';
      }

      startNewPlayback(text, messageId, voice, autoAttempt);
      return 'started';
    },
    [startNewPlayback]
  );

  const playText = useCallback(
    (text: string, messageId?: string, voice?: string) => {
      const clean = cleanSpeechText(text);
      if (!clean) return;
      if (voice) voiceRef.current = voice;

      setPlaybackSessionType();
      const audio = ensureAudio();

      // If user clicked read-aloud on the currently loaded healthy audio:
      if (
        messageId &&
        messageId === messageIdRef.current &&
        sessionRef.current &&
        !playbackErrorRef.current &&
        !audio.error &&
        audio.readyState > 0
      ) {
        if (!audio.paused && !audio.ended) {
          audio.pause();
          return;
        }
        // If finished or near end, rewind to start and replay
        if (audio.ended || (audio.currentTime >= (audio.duration || 1) - 0.3)) {
          audio.currentTime = 0;
        }
        activeUtteranceRef.current = true;
        isPausedRef.current = false;
        setPlaybackErrorState(null);
        void audio.play().catch(() => {
          // Fallback to fresh session if existing element playback failed
          startNewPlayback(text, messageId, voice);
        });
        return;
      }

      // Queue behind active TTS/STT instead of cutting off active speech
      if (
        sttActiveRef.current ||
        (activeUtteranceRef.current && !isPausedRef.current) ||
        (isActualSpeechRef.current &&
          (isBufferingRef.current || Boolean(audio && !audio.paused && !audio.ended)))
      ) {
        queueText(text, messageId, voice);
        return;
      }

      pendingQueueRef.current = [];
      startNewPlayback(text, messageId, voice);
    },
    [ensureAudio, queueText, startNewPlayback]
  );

  const setSttActive = useCallback(
    (active: boolean) => {
      sttActiveRef.current = active;
      if (active) {
        // Stop/pause active TTS on mic start so speakers don't bleed into mic, while keeping pending queue
        activeUtteranceRef.current = false;
        isPausedRef.current = true;
        const audio = audioRef.current;
        if (isActualSpeechRef.current && audio && !audio.paused && !audio.ended) {
          audio.pause();
          setIsPlaying(false);
          setIsPaused(true);
          setBufferingState(false);
          publishMedia('paused');
        }
      } else {
        if (!activeUtteranceRef.current || isPausedRef.current) {
          drainNextQueued();
        }
      }
    },
    [setBufferingState, drainNextQueued]
  );

  const pauseAudio = useCallback(() => {
    const audio = audioRef.current;
    if (audio) {
      audio.pause();
    }
  }, []);

  const resumeAudio = useCallback(() => {
    const audio = ensureAudio();
    const last = lastRequestRef.current;

    // If previous stream errored or expired, transparently restart a fresh session
    if (playbackErrorRef.current || audio.error || !sessionRef.current) {
      if (last) {
        startNewPlayback(last.text, last.messageId, last.voice);
      }
      return;
    }

    // If paused on an unbounded /live stream that dropped, switch to the saved /file endpoint
    if (
      !audio.src.includes('/file') &&
      durationRef.current > 0 &&
      (audio.readyState === 0 || audio.networkState === HTMLMediaElement.NETWORK_NO_SOURCE)
    ) {
      const savedPos = positionRef.current || 0;
      audio.src = fileUrl(sessionRef.current, tokenRef.current, durationRef.current);
      if (savedPos > 0) {
        audio.currentTime = savedPos;
      }
    }

    // If at end, replay from beginning
    if (audio.ended || (audio.currentTime >= (audio.duration || 1) - 0.2)) {
      audio.currentTime = 0;
    }
    setPlaybackErrorState(null);
    activeUtteranceRef.current = true;
    isPausedRef.current = false;
    void audio.play().catch(() => {
      activeUtteranceRef.current = false;
      isPausedRef.current = true;
      setPlaybackErrorState('Playback was blocked. Tap Play to listen.');
    });
  }, [ensureAudio, setPlaybackErrorState, startNewPlayback]);

  const seekTo = useCallback((target: number) => {
    const audio = audioRef.current;
    if (!audio || !sessionRef.current) return;
    const maxDur = durationRef.current || audio.duration || Infinity;
    const clamped = Math.max(0, Math.min(maxDur, target));
    audio.currentTime = clamped;
    positionRef.current = clamped;
    setPosition(clamped);
  }, []);

  const seekBy = useCallback(
    (delta: number) => {
      const audio = audioRef.current;
      if (!audio || !sessionRef.current) return;
      const cur = audio.ended ? (durationRef.current || audio.duration || positionRef.current) : (audio.currentTime || 0);
      const next = Math.max(0, Math.min(durationRef.current || audio.duration || Infinity, cur + delta));
      audio.currentTime = next;
      positionRef.current = next;
      setPosition(next);
      if (audio.paused && !audio.ended && delta !== 0) {
        void audio.play().catch(() => {});
      }
    },
    []
  );

  const skipChunk = useCallback(
    (direction: -1 | 1) => {
      const audio = audioRef.current;
      if (!audio || !sessionRef.current) return;
      const cues = cuesRef.current;
      const cur = audio.currentTime || 0;
      if (!cues.length) {
        seekBy(direction * SEEK_SEC);
        return;
      }
      if (direction > 0) {
        const next = cues.find((c) => c > cur + 0.35);
        seekTo(next ?? cur + SEEK_SEC);
      } else {
        const prev = [...cues].reverse().find((c) => c < cur - 0.35);
        seekTo(prev ?? cues[0] ?? 0);
      }
    },
    [seekBy, seekTo]
  );

  const stopAudio = useCallback(() => {
    pendingQueueRef.current = [];
    activeUtteranceRef.current = false;
    isPausedRef.current = true;
    const audio = audioRef.current;
    if (audio) {
      audio.pause();
      audio.currentTime = 0;
    }
    positionRef.current = 0;
    setPosition(0);
    setIsPlaying(false);
    setIsPaused(true);
    setBufferingState(false);
    setPlaybackErrorState(null);
    // Keep playbackActive = true so the player bar remains visible and the user can replay!
    publishMedia('paused');
  }, [setBufferingState, setPlaybackErrorState]);

  const toggleAutoSpeak = useCallback(() => {
    const next = !autoSpeak;
    localStorage.setItem('eidos_auto_speak', String(next));
    if (next) {
      setPlaybackSessionType();
      armBackgroundPlayback();
    }
    setAutoSpeak(next);
  }, [autoSpeak, armBackgroundPlayback]);

  useEffect(() => {
    const onSeekBack = (details?: MediaSessionActionDetails) => seekBy(-(details?.seekOffset || SEEK_SEC));
    const onSeekForward = (details?: MediaSessionActionDetails) => seekBy(details?.seekOffset || SEEK_SEC);
    if (!('mediaSession' in navigator)) return;
    try {
      navigator.mediaSession.setActionHandler('play', () => resumeAudio());
      navigator.mediaSession.setActionHandler('pause', () => pauseAudio());
      navigator.mediaSession.setActionHandler('stop', () => stopAudio());
      navigator.mediaSession.setActionHandler('seekbackward', onSeekBack);
      navigator.mediaSession.setActionHandler('seekforward', onSeekForward);
      navigator.mediaSession.setActionHandler('seekto', (details) => {
        if (typeof details?.seekTime === 'number') seekTo(details.seekTime);
      });
      navigator.mediaSession.setActionHandler('previoustrack', () => skipChunk(-1));
      navigator.mediaSession.setActionHandler('nexttrack', () => skipChunk(1));
    } catch {
      /* ignore */
    }
  }, [pauseAudio, resumeAudio, seekBy, seekTo, skipChunk, stopAudio]);

  useEffect(() => {
    return () => {
      stopPolling();
      cancelSession(sessionRef.current);
      if (audioRef.current) {
        audioRef.current.pause();
        audioRef.current.remove();
        audioRef.current = null;
      }
    };
  }, []);

  return {
    isPlaying,
    playbackActive,
    isPaused,
    playingMessageId,
    isBuffering,
    position,
    duration,
    autoSpeak,
    toggleAutoSpeak,
    playbackError,
    playText,
    queueText,
    setSttActive,
    stopAudio,
    pauseAudio,
    resumeAudio,
    seekBy,
    skipChunk,
    seekTo,
    armBackgroundPlayback,
    releaseBackgroundArm,
  };
}
