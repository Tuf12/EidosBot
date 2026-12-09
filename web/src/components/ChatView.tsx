import React, { useState, useRef, useEffect, useLayoutEffect, useCallback } from 'react';
import { ChatMessage, SharedFile, WorkerTelemetry } from '../types/gateway';
import { ThoughtAccordion } from './ThoughtAccordion';
import { MarkdownRenderer, copyToClipboard, markdownToPlainText } from './MarkdownRenderer';
import {
  Send,
  Volume2,
  VolumeX,
  Loader2,
  Square,
  Mic,
  MicOff,
  Bot,
  User,
  Copy,
  Check,
  AlertCircle,
  X,
  Maximize2,
  Minimize2,
  Plus,
  RefreshCw,
  Paperclip,
  Pencil,
  Pause,
  Play,
  RotateCcw,
  RotateCw,
  SkipBack,
  SkipForward,
  ChevronDown,
  ChevronUp,
  Radio,
  Pin,
} from 'lucide-react';
import { SharedFiles } from './SharedFiles';

function formatClock(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return '0:00';
  const whole = Math.floor(seconds);
  const minutes = Math.floor(whole / 60);
  const remain = whole % 60;
  return `${minutes}:${remain.toString().padStart(2, '0')}`;
}

interface ChatViewProps {
  messages: ChatMessage[];
  sharedFiles?: SharedFile[];
  onSendMessage: (text: string) => void;
  onEditRetry?: (messageIndex: number, prompt: string, messageId: string) => void;
  retryNotice?: string | null;
  onDismissRetryNotice?: () => void;
  token: string;
  isThinking: boolean;
  /** Cloud API mode: speech and a second conversation can run while this chat works. */
  parallelActions?: boolean;
  isPlaying?: boolean;
  playbackActive?: boolean;
  isPaused?: boolean;
  position?: number;
  duration?: number;
  playingMessageId?: string | null;
  isBuffering?: boolean;
  autoSpeak?: boolean;
  onToggleAutoSpeak?: () => void;
  onPlayAudio?: (text: string, messageId: string) => void;
  onStopAudio?: () => void;
  onPauseAudio?: () => void;
  onResumeAudio?: () => void;
  onSeekBy?: (seconds: number) => void;
  onSkipChunk?: (direction: -1 | 1) => void;
  /** Start the background audio session in the send gesture, before the reply exists. */
  onPreparePlayback?: () => void;
  /** Drop that session when the send is cancelled or fails before a reply. */
  onReleasePreparedPlayback?: () => void;
  onStopTask?: () => void;
  playbackError?: string | null;
  conversationId?: string | null;
  conversationTitle?: string;
  onNewChat?: () => void;
  onRefreshSync?: () => void;
  isSyncing?: boolean;
  onRecordingChange?: (isRecording: boolean) => void;
  onSttActiveChange?: (active: boolean) => void;
  workerTelemetry?: WorkerTelemetry | null;
  onSendIntercom?: (text: string) => void;
  onSteerTask?: (directive: string) => void;
  onPromoteIntercom?: (messageId: string) => void;
  onViewScreen?: () => void;
}

function parseEmbeddedThoughts(
  content: string,
  existingThoughts: string[] = []
): { cleanContent: string; allThoughts: string[] } {
  let clean = content || '';
  const extracted: string[] = [...existingThoughts];

  // Extract <thought>...</thought> or <thinking>...</thinking>
  clean = clean.replace(/<(?:thought|thinking)>([\s\S]*?)<\/(?:thought|thinking)>/gi, (_, thoughtText) => {
    if (thoughtText.trim()) extracted.push(thoughtText.trim());
    return '';
  });

  // Extract <recall>...</recall>
  clean = clean.replace(/<recall>([\s\S]*?)<\/recall>/gi, (_, recallText) => {
    if (recallText.trim()) extracted.push(`[Memory Recall] ${recallText.trim()}`);
    return '';
  });

  // Extract unclosed <thought>... to end of string if generation cut off
  clean = clean.replace(/<(?:thought|thinking)>([\s\S]*)$/gi, (_, thoughtText) => {
    if (thoughtText.trim()) extracted.push(thoughtText.trim());
    return '';
  });

  return { cleanContent: clean.trim(), allThoughts: extracted };
}

export const ChatView: React.FC<ChatViewProps> = ({
  messages,
  sharedFiles = [],
  onSendMessage,
  onEditRetry,
  retryNotice,
  onDismissRetryNotice,
  token,
  isThinking,
  parallelActions = false,
  isPlaying = false,
  playbackActive = false,
  isPaused = false,
  position = 0,
  duration = 0,
  playingMessageId = null,
  isBuffering = false,
  autoSpeak = false,
  onToggleAutoSpeak,
  onPlayAudio,
  onStopAudio,
  onPauseAudio,
  onResumeAudio,
  onSeekBy,
  onSkipChunk,
  onPreparePlayback,
  onReleasePreparedPlayback,
  onStopTask,
  playbackError,
  conversationId = null,
  conversationTitle = 'New Chat',
  onNewChat,
  onRefreshSync,
  isSyncing = false,
  onRecordingChange,
  onSttActiveChange,
  workerTelemetry = null,
  onSendIntercom,
  onSteerTask,
  onPromoteIntercom,
  onViewScreen,
}) => {
  const [inputText, setInputText] = useState('');
  const [activeChannel, setActiveChannel] = useState<'task' | 'intercom'>('task');
  const [intercomOpen, setIntercomOpen] = useState(false);
  const [intercomHeight, setIntercomHeight] = useState<number>(() => {
    try {
      const saved = Number(localStorage.getItem('eidos_intercom_height'));
      if (Number.isFinite(saved) && saved >= 96 && saved <= 700) return saved;
    } catch {
      /* ignore */
    }
    return 220;
  });
  const intercomHeightRef = useRef(intercomHeight);
  intercomHeightRef.current = intercomHeight;
  const [promotedIntercomIds, setPromotedIntercomIds] = useState<Record<string, boolean>>({});
  const [isExpanded, setIsExpanded] = useState(false);
  const [composerCollapsed, setComposerCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem('eidos_composer_collapsed') === 'true';
    } catch {
      return false;
    }
  });
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [isRecording, setIsRecording] = useState(false);
  const [pendingSttCount, setPendingSttCount] = useState(0);
  const isTranscribing = pendingSttCount > 0;
  const isRecordingRef = useRef(false);
  isRecordingRef.current = isRecording;
  const pendingSttCountRef = useRef(0);
  pendingSttCountRef.current = pendingSttCount;

  useEffect(() => {
    onRecordingChange?.(isRecording);
  }, [isRecording, onRecordingChange]);

  useEffect(() => {
    onSttActiveChange?.(isRecording || pendingSttCount > 0);
  }, [isRecording, pendingSttCount, onSttActiveChange]);

  const workerMessages = React.useMemo(
    () => messages.filter((m) => m.thread !== 'intercom'),
    [messages]
  );
  const intercomMessages = React.useMemo(
    () => messages.filter((m) => m.thread === 'intercom'),
    [messages]
  );
  const intercomScrollRef = useRef<HTMLDivElement>(null);
  const prevIntercomCountRef = useRef<number | null>(null);
  const prevConvForIntercomRef = useRef<string | null | undefined>(conversationId);

  useEffect(() => {
    if (prevConvForIntercomRef.current !== conversationId) {
      prevConvForIntercomRef.current = conversationId;
      prevIntercomCountRef.current = null;
      setIntercomOpen(false);
      setPromotedIntercomIds({});
    }
  }, [conversationId]);

  useEffect(() => {
    if (prevIntercomCountRef.current === null) {
      prevIntercomCountRef.current = intercomMessages.length;
      return;
    }
    if (intercomMessages.length > prevIntercomCountRef.current) {
      setIntercomOpen(true);
    }
    prevIntercomCountRef.current = intercomMessages.length;
  }, [intercomMessages.length]);

  useEffect(() => {
    if (!intercomOpen) return;
    const el = intercomScrollRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [intercomOpen, intercomMessages.length]);

  const startIntercomResize = useCallback((e: React.PointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    const startY = e.clientY;
    const startH = intercomHeightRef.current;
    const maxH = typeof window !== 'undefined' ? Math.max(240, Math.round(window.innerHeight * 0.65)) : 520;

    const onMove = (ev: PointerEvent) => {
      const next = Math.max(96, Math.min(maxH, Math.round(startH + (ev.clientY - startY))));
      setIntercomHeight(next);
    };

    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      try {
        localStorage.setItem('eidos_intercom_height', String(intercomHeightRef.current));
      } catch {
        /* ignore */
      }
    };

    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  }, []);
  const [recordingDuration, setRecordingDuration] = useState(0);
  const [autoSubmitVoice, setAutoSubmitVoice] = useState<boolean>(() => {
    return localStorage.getItem('eidos_auto_submit_voice') !== 'false';
  });
  const [micNotice, setMicNotice] = useState<string | null>(null);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [isUploading, setIsUploading] = useState(false);
  const [attachNotice, setAttachNotice] = useState<string | null>(null);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editDraft, setEditDraft] = useState('');

  const messagesContainerRef = useRef<HTMLDivElement>(null);
  const stickToBottomRef = useRef(true);
  const programmaticScrollRef = useRef(false);
  const lastScrollTopRef = useRef(0);
  const seenConversationRef = useRef<string | null | undefined>(undefined);
  const touchStartYRef = useRef(0);
  const [pinnedToBottom, setPinnedToBottom] = useState(true);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const editRef = useRef<HTMLTextAreaElement>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const mediaStreamRef = useRef<MediaStream | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);
  const cancelledRef = useRef<boolean>(false);
  const activeCancelFlagRef = useRef<{ cancelled: boolean }>({ cancelled: false });
  const startingRecordingRef = useRef<boolean>(false);
  const sttQueueRef = useRef<Promise<void>>(Promise.resolve());
  const recordingTimerRef = useRef<number | null>(null);
  const micArmedPlaybackRef = useRef(false);
  const preparePlaybackRef = useRef(onPreparePlayback);
  const releasePlaybackRef = useRef(onReleasePreparedPlayback);
  const autoSpeakRef = useRef(autoSpeak);
  const autoSubmitVoiceRef = useRef(autoSubmitVoice);
  preparePlaybackRef.current = onPreparePlayback;
  releasePlaybackRef.current = onReleasePreparedPlayback;
  autoSpeakRef.current = autoSpeak;
  autoSubmitVoiceRef.current = autoSubmitVoice;

  const releaseMicPlayback = () => {
    if (!micArmedPlaybackRef.current) return;
    micArmedPlaybackRef.current = false;
    releasePlaybackRef.current?.();
  };

  const scrollMessagesToBottom = useCallback(() => {
    const el = messagesContainerRef.current;
    if (!el) return;
    programmaticScrollRef.current = true;
    el.scrollTop = el.scrollHeight;
    lastScrollTopRef.current = el.scrollTop;
    programmaticScrollRef.current = false;
  }, []);

  const followLatest = useCallback(() => {
    stickToBottomRef.current = true;
    setPinnedToBottom(true);
    scrollMessagesToBottom();
  }, [scrollMessagesToBottom]);

  const handleMessagesScroll = () => {
    const el = messagesContainerRef.current;
    if (!el) return;
    if (programmaticScrollRef.current) {
      lastScrollTopRef.current = el.scrollTop;
      return;
    }
    const previous = lastScrollTopRef.current;
    const top = el.scrollTop;
    lastScrollTopRef.current = top;
    const distance = el.scrollHeight - top - el.clientHeight;
    if (top < previous - 2) {
      stickToBottomRef.current = false;
      setPinnedToBottom(false);
      return;
    }
    if (distance <= 48) {
      stickToBottomRef.current = true;
      setPinnedToBottom(true);
    }
  };

  const handleMessagesWheel = (event: React.WheelEvent<HTMLDivElement>) => {
    if (event.deltaY >= 0) return;
    const el = messagesContainerRef.current;
    if (!el || el.scrollTop <= 0) return;
    stickToBottomRef.current = false;
    setPinnedToBottom(false);
  };

  const handleMessagesTouchStart = (event: React.TouchEvent<HTMLDivElement>) => {
    touchStartYRef.current = event.touches[0]?.clientY ?? 0;
  };

  const handleMessagesTouchMove = (event: React.TouchEvent<HTMLDivElement>) => {
    const y = event.touches[0]?.clientY ?? 0;
    if (y <= touchStartYRef.current + 12) return;
    const el = messagesContainerRef.current;
    if (!el || el.scrollTop <= 0) return;
    stickToBottomRef.current = false;
    setPinnedToBottom(false);
  };

  useLayoutEffect(() => {
    const previous = seenConversationRef.current;
    const nextId = conversationId ?? null;
    seenConversationRef.current = nextId;
    if (previous === undefined || previous === nextId) return;
    if (!previous && nextId) {
      if (stickToBottomRef.current) scrollMessagesToBottom();
      return;
    }
    stickToBottomRef.current = true;
    setPinnedToBottom(true);
    scrollMessagesToBottom();
  }, [conversationId, scrollMessagesToBottom]);

  useLayoutEffect(() => {
    if (!stickToBottomRef.current) return;
    scrollMessagesToBottom();
  }, [messages, isThinking, scrollMessagesToBottom]);

  // Recording duration timer
  useEffect(() => {
    if (isRecording) {
      setRecordingDuration(0);
      recordingTimerRef.current = window.setInterval(() => {
        setRecordingDuration((prev) => prev + 1);
      }, 1000);
    } else {
      if (recordingTimerRef.current) {
        clearInterval(recordingTimerRef.current);
        recordingTimerRef.current = null;
      }
      setRecordingDuration(0);
    }
    return () => {
      if (recordingTimerRef.current) {
        clearInterval(recordingTimerRef.current);
        recordingTimerRef.current = null;
      }
    };
  }, [isRecording]);

  // Cleanup active audio tracks on unmount
  useEffect(() => {
    return () => {
      if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
        try {
          mediaRecorderRef.current.stop();
        } catch {}
      }
      if (mediaStreamRef.current) {
        mediaStreamRef.current.getTracks().forEach((track) => track.stop());
      }
    };
  }, []);

  const formatDuration = (seconds: number) => {
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${secs < 10 ? '0' : ''}${secs}`;
  };

  const adjustTextareaHeight = useCallback(() => {
    const el = textareaRef.current;
    if (!el) return;
    if (composerCollapsed) {
      el.style.height = '40px';
      return;
    }
    el.style.height = 'auto';
    const minHeight = isExpanded ? 160 : 40;
    const maxHeight = isExpanded ? 320 : 180;
    const targetHeight = Math.max(minHeight, Math.min(el.scrollHeight, maxHeight));
    el.style.height = `${targetHeight}px`;
  }, [isExpanded, composerCollapsed]);

  useEffect(() => {
    adjustTextareaHeight();
  }, [inputText, isExpanded, adjustTextareaHeight]);

  useEffect(() => {
    if (!editingId) return;
    const el = editRef.current;
    if (!el) return;
    el.focus();
    const end = el.value.length;
    el.setSelectionRange(end, end);
  }, [editingId]);

  useEffect(() => {
    if (editingId && !messages.some((message) => message.id === editingId)) {
      setEditingId(null);
      setEditDraft('');
    }
  }, [messages, editingId]);

  const beginEdit = (message: ChatMessage) => {
    if (isThinking || !onEditRetry) return;
    setEditingId(message.id);
    setEditDraft(message.content);
  };

  const cancelEdit = () => {
    setEditingId(null);
    setEditDraft('');
  };

  const submitEdit = (messageIndex: number, messageId: string) => {
    const text = editDraft.trim();
    if (!text || !onEditRetry || isThinking) return;
    if (autoSpeak) onPreparePlayback?.();
    followLatest();
    onEditRetry(messageIndex, text, messageId);
    setEditingId(null);
    setEditDraft('');
  };

  const retryFrom = (messageIndex: number) => {
    if (isThinking || !onEditRetry) return;
    let userIndex = messageIndex;
    const selected = messages[messageIndex];
    if (!selected || selected.role !== 'user') {
      for (let index = messageIndex; index >= 0; index -= 1) {
        if (messages[index]?.role === 'user' && messages[index].content.trim()) {
          userIndex = index;
          break;
        }
      }
    }
    const user = messages[userIndex];
    if (!user || user.role !== 'user' || !user.content.trim()) return;
    if (autoSpeak) onPreparePlayback?.();
    followLatest();
    onEditRetry(userIndex, user.content, user.id);
  };

  const applyComposerCollapse = useCallback(() => {
    textareaRef.current?.blur();
    setIsExpanded(false);
    setComposerCollapsed(true);
    if (textareaRef.current) {
      textareaRef.current.style.height = '40px';
    }
    try {
      localStorage.setItem('eidos_composer_collapsed', 'true');
    } catch {
      /* ignore private-mode storage failures */
    }
  }, []);

  const submitText = useCallback(
    (rawText: string, skipFiles: boolean = false) => {
      if ((isThinking && activeChannel !== 'intercom' && !parallelActions && !onSendIntercom) || isUploading) return;
      const text = rawText.trim();
      if (!text && (skipFiles || pendingFiles.length === 0)) return;
      followLatest();

      const isSlashIntercom = text.startsWith('/intercom ') || text.startsWith('/chat ');
      const isSlashSteer = text.startsWith('/steer ');

      if (isSlashIntercom) {
        const clean = text.replace(/^\/(?:intercom|chat)\s+/, '').trim();
        setIntercomOpen(true);
        onSendIntercom?.(clean);
        setInputText('');
        applyComposerCollapse();
        return;
      }

      if (isSlashSteer) {
        const directive = text.slice(7).trim();
        setIntercomOpen(true);
        onSteerTask?.(directive);
        onSendIntercom?.(`Please tell the worker: ${directive}`);
        setInputText('');
        applyComposerCollapse();
        return;
      }

      if (activeChannel === 'intercom' || (isThinking && onSendIntercom && !parallelActions)) {
        setIntercomOpen(true);
        onSendIntercom?.(text);
        setInputText('');
        applyComposerCollapse();
        return;
      }

      if (autoSpeak) onPreparePlayback?.();
      if (skipFiles || pendingFiles.length === 0) {
        onSendMessage(text);
        setInputText('');
        applyComposerCollapse();
        return;
      }
      void uploadAndSend(text);
    },
    [
      isThinking,
      activeChannel,
      parallelActions,
      onSendIntercom,
      onSteerTask,
      isUploading,
      pendingFiles.length,
      followLatest,
      applyComposerCollapse,
      autoSpeak,
      onPreparePlayback,
      onSendMessage,
    ]
  );

  const submitTextRef = useRef(submitText);
  submitTextRef.current = submitText;

  const handleSubmit = (e?: React.FormEvent) => {
    if (e) e.preventDefault();
    submitText(inputText);
  };

  const uploadAndSend = async (text: string) => {
    setIsUploading(true);
    setAttachNotice(null);
    try {
      const form = new FormData();
      if (text) form.append('message', text);
      pendingFiles.forEach((file) => form.append('file', file, file.name));
      const res = await fetch('/api/files', {
        method: 'POST',
        headers: token ? { Authorization: `Bearer ${token}` } : undefined,
        body: form,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.ok === false) {
        setAttachNotice(data.error || `Upload failed (${res.status})`);
        if (autoSpeak) onReleasePreparedPlayback?.();
        return;
      }
      setInputText('');
      setPendingFiles([]);
      applyComposerCollapse();
    } catch (err) {
      setAttachNotice(err instanceof Error ? err.message : 'Upload failed');
      if (autoSpeak) onReleasePreparedPlayback?.();
    } finally {
      setIsUploading(false);
    }
  };

  const handleCopy = async (id: string, text: string) => {
    await copyToClipboard(markdownToPlainText(text));
    setCopiedId(id);
    setTimeout(() => setCopiedId(null), 2000);
  };

  const toggleAutoSubmitVoice = () => {
    setAutoSubmitVoice((prev) => {
      const next = !prev;
      localStorage.setItem('eidos_auto_submit_voice', String(next));
      return next;
    });
  };

  // Continuous audio capture via MediaRecorder -> Gateway STT provider
  const startRecording = useCallback(async () => {
    if (startingRecordingRef.current) return;
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia) {
      setMicNotice('Audio recording is not supported in this browser. Ensure HTTPS is active.');
      return;
    }

    startingRecordingRef.current = true;
    try {
      cancelledRef.current = false;
      const sessionCancel = { cancelled: false };
      activeCancelFlagRef.current = sessionCancel;

      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      mediaStreamRef.current = stream;
      const sessionChunks: Blob[] = [];
      audioChunksRef.current = sessionChunks;

      // Handle physical track termination (e.g. mic hardware disconnect)
      stream.getAudioTracks().forEach((track) => {
        track.onended = () => {
          if (mediaRecorderRef.current === recorder && recorder.state !== 'inactive') {
            stopRecording();
          }
        };
      });

      let mimeType = '';
      if (typeof MediaRecorder !== 'undefined') {
        if (MediaRecorder.isTypeSupported('audio/webm;codecs=opus')) {
          mimeType = 'audio/webm;codecs=opus';
        } else if (MediaRecorder.isTypeSupported('audio/webm')) {
          mimeType = 'audio/webm';
        } else if (MediaRecorder.isTypeSupported('audio/ogg;codecs=opus')) {
          mimeType = 'audio/ogg;codecs=opus';
        } else if (MediaRecorder.isTypeSupported('audio/mp4')) {
          mimeType = 'audio/mp4';
        }
      }

      const recorder = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      mediaRecorderRef.current = recorder;

      recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) {
          sessionChunks.push(event.data);
        }
      };

      recorder.onerror = (event: any) => {
        console.error('MediaRecorder error:', event?.error || event);
        stream.getTracks().forEach((track) => track.stop());
        setIsRecording(false);
        if (pendingSttCountRef.current === 0) {
          releaseMicPlayback();
        }
        setMicNotice(`Microphone recording error: ${event?.error?.message || 'Could not record audio.'}`);
      };

      recorder.onstop = () => {
        // Stop physical microphone hardware tracks
        stream.getTracks().forEach((track) => track.stop());
        if (mediaStreamRef.current === stream) {
          mediaStreamRef.current = null;
        }
        if (mediaRecorderRef.current === recorder) {
          mediaRecorderRef.current = null;
        }
        setIsRecording(false);

        if (sessionCancel.cancelled || cancelledRef.current) {
          cancelledRef.current = false;
          sessionChunks.length = 0;
          if (pendingSttCountRef.current === 0) {
            releaseMicPlayback();
          }
          return;
        }

        if (sessionChunks.length === 0) {
          if (pendingSttCountRef.current === 0) {
            releaseMicPlayback();
          }
          setMicNotice('No microphone audio was captured. Check mic input or hold slightly longer.');
          setTimeout(() => setMicNotice(null), 4000);
          return;
        }

        const blobType = mimeType || recorder.mimeType || 'audio/webm';
        const audioBlob = new Blob(sessionChunks, {
          type: blobType,
        });
        sessionChunks.length = 0;

        // Check if recording was too short / empty (< 200 bytes)
        if (audioBlob.size < 200) {
          setMicNotice('Recording was too short to transcribe.');
          setTimeout(() => setMicNotice(null), 3000);
          if (pendingSttCountRef.current === 0) {
            releaseMicPlayback();
          }
          return;
        }

        // Queue STT transcription strictly FIFO so a new dictation never cuts off an active STT.
        pendingSttCountRef.current += 1;
        setPendingSttCount((n) => n + 1);
        sttQueueRef.current = sttQueueRef.current
          .catch(() => undefined)
          .then(async () => {
            try {
              const ext = blobType.includes('ogg')
                ? 'ogg'
                : blobType.includes('mp4')
                ? 'mp4'
                : blobType.includes('wav')
                ? 'wav'
                : 'webm';
              const formData = new FormData();
              formData.append('audio', audioBlob, `recording.${ext}`);

              const sttUrl = token ? `/api/stt?token=${encodeURIComponent(token)}` : '/api/stt';
              const res = await fetch(sttUrl, {
                method: 'POST',
                headers: token ? { Authorization: `Bearer ${token}` } : undefined,
                body: formData,
              });

              if (!res.ok) {
                const err = await res.json().catch(() => ({}));
                throw new Error(err.error || `STT transcription failed (${res.status})`);
              }

              const data = await res.json();
              const transcribed = (data.text || '').trim();
              if (transcribed) {
                if (autoSubmitVoiceRef.current) {
                  setInputText('');
                  micArmedPlaybackRef.current = false;
                  followLatest();
                  submitTextRef.current(transcribed, true);
                  applyComposerCollapse();
                } else {
                  setInputText((prev) => (prev ? `${prev} ${transcribed}` : transcribed));
                  if (!isRecordingRef.current && pendingSttCountRef.current <= 1) {
                    releaseMicPlayback();
                  }
                }
              } else {
                setMicNotice('No speech detected in audio.');
                setTimeout(() => setMicNotice(null), 3000);
                if (!isRecordingRef.current && pendingSttCountRef.current <= 1) {
                  releaseMicPlayback();
                }
              }
            } catch (err: any) {
              console.error('Speech-to-text error:', err);
              setMicNotice(`Speech-to-text error: ${err.message || 'Transcription failed'}`);
              if (!isRecordingRef.current && pendingSttCountRef.current <= 1) {
                releaseMicPlayback();
              }
            } finally {
              pendingSttCountRef.current = Math.max(0, pendingSttCountRef.current - 1);
              setPendingSttCount((n) => Math.max(0, n - 1));
            }
          });
      };

      // Request slices every 250ms so even brief recordings flush chunks reliably
      recorder.start(250);
      setIsRecording(true);
      setMicNotice(null);
    } catch (err: any) {
      console.error('Microphone capture error:', err);
      setIsRecording(false);
      if (err.name === 'NotAllowedError' || err.name === 'PermissionDeniedError') {
        const host = window.location.host;
        setMicNotice(
          `Microphone permission denied. In Chrome on Android, open chrome://flags/#unsafely-treat-insecure-origin-as-secure, enter http://${host}, tap Relaunch, and reload.`
        );
      } else {
        setMicNotice(`Could not access microphone: ${err.message}`);
      }
    } finally {
      startingRecordingRef.current = false;
    }
  }, [token, applyComposerCollapse, followLatest]);

  const stopRecording = useCallback(() => {
    const shouldArmPlayback =
      autoSpeakRef.current &&
      autoSubmitVoiceRef.current &&
      mediaRecorderRef.current &&
      mediaRecorderRef.current.state !== 'inactive';

    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      try {
        if (mediaRecorderRef.current.state === 'recording') {
          mediaRecorderRef.current.requestData();
        }
      } catch {}
      try {
        mediaRecorderRef.current.stop();
      } catch {}
    }

    if (shouldArmPlayback) {
      micArmedPlaybackRef.current = true;
      preparePlaybackRef.current?.();
    }
  }, []);

  const cancelRecording = useCallback(() => {
    cancelledRef.current = true;
    activeCancelFlagRef.current.cancelled = true;
    audioChunksRef.current = [];
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      try {
        mediaRecorderRef.current.stop();
      } catch {}
    }
    if (mediaStreamRef.current) {
      mediaStreamRef.current.getTracks().forEach((track) => track.stop());
      mediaStreamRef.current = null;
    }
    setIsRecording(false);
  }, []);

  const toggleRecording = useCallback(() => {
    if (isRecording) {
      stopRecording();
    } else {
      void startRecording();
    }
  }, [isRecording, stopRecording, startRecording]);

  const expandComposer = useCallback(() => {
    setComposerCollapsed((current) => {
      if (!current) return current;
      try {
        localStorage.setItem('eidos_composer_collapsed', 'false');
      } catch {
        /* ignore private-mode storage failures */
      }
      return false;
    });
  }, []);

  const collapseComposer = useCallback(() => {
    if (isRecording || isTranscribing || isUploading) return;
    applyComposerCollapse();
  }, [isRecording, isTranscribing, isUploading, applyComposerCollapse]);

  const handleCollapsedMic = useCallback(() => {
    expandComposer();
    if (!isRecording) {
      void startRecording();
    }
  }, [expandComposer, isRecording, startRecording]);

  const handleStopSpeech = useCallback(() => {
    onStopAudio?.();
  }, [onStopAudio]);

  const handleStopTask = useCallback(() => {
    onStopTask?.();
  }, [onStopTask]);

  useEffect(() => {
    const isMobile =
      typeof navigator !== 'undefined' &&
      (/android|iphone|ipad|ipod/i.test(navigator.userAgent) ||
        ('maxTouchPoints' in navigator && navigator.maxTouchPoints > 1));

    const handleGlobalKeyDown = (e: KeyboardEvent) => {
      // NEVER allow mobile/Android back gestures or virtual keyboard dismissals
      // (which emit Escape keydown events) to kill running tasks or cancel recordings!
      if (isMobile) return;

      if (e.key !== 'Escape') return;
      if (isThinking) {
        e.preventDefault();
        if (isRecording) stopRecording();
        handleStopTask();
        return;
      }
      if (isPlaying || isRecording) {
        e.preventDefault();
        if (isRecording) stopRecording();
        if (isPlaying) handleStopSpeech();
      }
    };
    window.addEventListener('keydown', handleGlobalKeyDown);
    return () => window.removeEventListener('keydown', handleGlobalKeyDown);
  }, [isThinking, isPlaying, isRecording, handleStopSpeech, handleStopTask, stopRecording]);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Escape') {
      if (editingId) {
        e.preventDefault();
        cancelEdit();
        return;
      }
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      handleSubmit();
    }
  };

  return (
    <div className="flex flex-col h-full bg-[#1e1f29]">
      {/* Top Banner for Error/Permissions if active */}
      {micNotice && (
        <div className="mx-3 mt-3 p-2.5 rounded-xl bg-[#ff5555]/15 border border-[#ff5555]/40 text-[11px] text-[#f8f8f2] flex items-start justify-between gap-2 shadow-lg animate-fadeIn">
          <div className="flex items-start gap-2">
            <AlertCircle className="w-4 h-4 text-[#ff5555] shrink-0 mt-0.5" />
            <span className="leading-relaxed">{micNotice}</span>
          </div>
          <button
            onClick={() => setMicNotice(null)}
            className="text-[#6272a4] hover:text-[#f8f8f2] text-xs font-bold px-1"
          >
            ✕
          </button>
        </div>
      )}

      {/* Live Worker Telemetry Banner */}
      {workerTelemetry && workerTelemetry.is_active && (
        <div className="mx-3 mt-2 px-3 py-2 rounded-xl bg-[#21222c] border border-[#bd93f9]/40 flex items-center justify-between gap-2 shadow-md animate-fadeIn text-xs">
          <div className="flex items-center gap-2 overflow-hidden min-w-0">
            <span className="inline-block w-2 h-2 rounded-full bg-[#50fa7b] animate-pulse shrink-0"></span>
            <span className="text-[#bd93f9] font-bold shrink-0">
              Worker Step {workerTelemetry.step_number}/{workerTelemetry.step_ceiling}:
            </span>
            <span className="text-[#f8f8f2]/90 truncate">{workerTelemetry.status_label}</span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            <span className="text-[#6272a4] font-mono text-[11px]">{Math.round(workerTelemetry.elapsed_seconds)}s</span>
            {onViewScreen && (
              <button
                type="button"
                onClick={onViewScreen}
                className="px-2 py-0.5 rounded bg-[#bd93f9]/20 text-[#bd93f9] hover:bg-[#bd93f9]/30 font-medium text-[10px] transition"
              >
                Screen
              </button>
            )}
          </div>
        </div>
      )}

      {/* Collapsible Dropdown Intercom Screen */}
      <div className="mx-3 mt-2 rounded-xl border border-[#bd93f9]/40 bg-[#191a24] shadow-md overflow-hidden shrink-0">
        <button
          type="button"
          onClick={() => setIntercomOpen((prev) => !prev)}
          className="w-full flex items-center justify-between gap-2 px-3 py-2 bg-[#21222c] hover:bg-[#282a36] transition text-left"
        >
          <div className="flex items-center gap-2 min-w-0">
            <Radio className="w-3.5 h-3.5 text-[#bd93f9] shrink-0" />
            <span className="text-xs font-bold text-[#bd93f9] shrink-0">
              Intercom ({intercomMessages.length})
            </span>
            {!intercomOpen && intercomMessages.length > 0 && (
              <span className="text-[11px] text-[#6272a4] truncate">
                · {intercomMessages[intercomMessages.length - 1]?.content.replace(/\s+/g, ' ').trim()}
              </span>
            )}
            {!intercomOpen && intercomMessages.length === 0 && (
              <span className="text-[11px] text-[#6272a4] truncate">
                · Side-channel chat & steering
              </span>
            )}
          </div>
          {intercomOpen ? (
            <ChevronUp className="w-4 h-4 text-[#bd93f9] shrink-0" />
          ) : (
            <ChevronDown className="w-4 h-4 text-[#6272a4] shrink-0" />
          )}
        </button>

        {intercomOpen && (
          <>
          <div
            ref={intercomScrollRef}
            style={{ height: `${intercomHeight}px` }}
            className="overflow-y-auto p-3 space-y-2.5 border-t border-[#44475a]/50 bg-[#181922]"
          >
            {intercomMessages.length === 0 ? (
              <p className="text-[11px] text-[#6272a4] text-center py-4">
                No Intercom messages yet. Use the chat box or Mic below in Intercom mode (or while Worker is busy) to chat here without cluttering the Worker log.
              </p>
            ) : (
              intercomMessages.map((msg) => {
                const isIcUser = msg.role === 'user';
                const { cleanContent } = isIcUser
                  ? { cleanContent: msg.content }
                  : parseEmbeddedThoughts(msg.content, msg.thoughts || []);
                const isIcBuffering = isBuffering && playingMessageId === msg.id;
                const isIcActive = Boolean(
                  playbackActive && playingMessageId === msg.id && (isPlaying || isPaused || isBuffering)
                );
                const isIcPlaying = isIcActive && !isIcBuffering;
                const isPromoted = Boolean(promotedIntercomIds[msg.id]);

                return (
                  <div
                    key={msg.id}
                    className={`flex gap-2 ${isIcUser ? 'justify-end' : 'justify-start'}`}
                  >
                    {!isIcUser && (
                      <div className="w-6 h-6 rounded-lg bg-[#bd93f9]/20 border border-[#bd93f9]/40 flex items-center justify-center text-[#bd93f9] shrink-0 mt-0.5">
                        <Radio className="w-3.5 h-3.5" />
                      </div>
                    )}
                    <div
                      className={`max-w-[85%] rounded-xl px-3 py-2 text-xs shadow-sm ${
                        isIcUser
                          ? 'bg-[#2a283e] border border-[#bd93f9]/40 text-[#f8f8f2] rounded-tr-none'
                          : 'bg-[#21222c] border border-[#44475a] text-[#f8f8f2] rounded-tl-none'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2 mb-1">
                        <span className="text-[10px] font-bold uppercase tracking-wider text-[#bd93f9]">
                          {isIcUser ? 'You → Intercom' : 'Intercom'}
                        </span>
                        <div className="flex items-center gap-1.5 text-[#6272a4]">
                          {onPromoteIntercom && (
                            <button
                              type="button"
                              disabled={isPromoted}
                              onClick={() => {
                                setPromotedIntercomIds((prev) => ({ ...prev, [msg.id]: true }));
                                onPromoteIntercom(msg.id);
                              }}
                              className={`px-1.5 py-0.5 rounded text-[10px] font-semibold transition flex items-center gap-0.5 ${
                                isPromoted
                                  ? 'text-[#50fa7b]'
                                  : 'text-[#bd93f9] hover:text-[#50fa7b] hover:bg-[#bd93f9]/10'
                              }`}
                              title="Promote into Worker task workflow"
                            >
                              <Pin className="w-3 h-3" />
                              <span>{isPromoted ? 'Promoted' : 'Promote'}</span>
                            </button>
                          )}
                          <button
                            type="button"
                            onClick={() => handleCopy(msg.id, cleanContent || msg.content)}
                            className="p-0.5 hover:text-[#f8f8f2] transition"
                            title="Copy message"
                          >
                            {copiedId === msg.id ? (
                              <Check className="w-3 h-3 text-[#50fa7b]" />
                            ) : (
                              <Copy className="w-3 h-3" />
                            )}
                          </button>
                          {!isIcUser && onPlayAudio && (
                            <button
                              type="button"
                              onClick={() => {
                                if (isIcActive) {
                                  onStopAudio?.();
                                } else {
                                  onPlayAudio(cleanContent || msg.content, msg.id);
                                }
                              }}
                              className={`p-0.5 rounded transition ${
                                isIcPlaying
                                  ? 'text-[#ff5555]'
                                  : isIcBuffering
                                  ? 'text-[#bd93f9]'
                                  : 'hover:text-[#bd93f9]'
                              }`}
                              title={isIcPlaying ? 'Stop speech playback' : 'Read aloud on this device'}
                            >
                              {isIcBuffering ? (
                                <Loader2 className="w-3 h-3 animate-spin" />
                              ) : isIcPlaying ? (
                                <Square className="w-3 h-3 fill-current" />
                              ) : (
                                <Volume2 className="w-3 h-3" />
                              )}
                            </button>
                          )}
                        </div>
                      </div>
                      <div className="select-text">
                        {isIcUser ? (
                          <div className="whitespace-pre-wrap leading-relaxed">{msg.content}</div>
                        ) : (
                          <MarkdownRenderer content={cleanContent || msg.content} />
                        )}
                      </div>
                    </div>
                  </div>
                );
              })
            )}
          </div>
          <div
            role="separator"
            aria-orientation="horizontal"
            title="Drag to resize Intercom window (double-click to reset)"
            onPointerDown={startIntercomResize}
            onDoubleClick={() => {
              setIntercomHeight(220);
              try {
                localStorage.setItem('eidos_intercom_height', '220');
              } catch {}
            }}
            className="h-3 w-full cursor-row-resize touch-none flex items-center justify-center bg-[#21222c] hover:bg-[#2a2c3d] border-t border-[#44475a]/60 transition select-none"
          >
            <span className="w-10 h-1 rounded-full bg-[#6272a4]/70" />
          </div>
          </>
        )}
      </div>

      {/* Messages Scroll Area (Worker Thread) */}
      <div className="relative flex-1 min-h-0">
      <div
        ref={messagesContainerRef}
        onScroll={handleMessagesScroll}
        onWheel={handleMessagesWheel}
        onTouchStart={handleMessagesTouchStart}
        onTouchMove={handleMessagesTouchMove}
        className="h-full overflow-y-auto overflow-anchor-none p-4 space-y-4"
      >
        {workerMessages.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-full text-center p-6 text-[#6272a4]">
            <div className="w-14 h-14 rounded-2xl bg-[#282a36] border border-[#44475a] flex items-center justify-center text-[#bd93f9] mb-3 shadow-lg">
              <Bot className="w-8 h-8" />
            </div>
            <h3 className="text-sm font-bold text-[#f8f8f2] mb-1">
              {conversationTitle || 'New Conversation'}
            </h3>
            <p className="text-xs max-w-xs leading-relaxed mb-4">
              Send a message, attach a document, or review the files Eidos puts together.
            </p>
            <div className="flex items-center gap-2">
              {onNewChat && (
                <button
                  type="button"
                  onClick={onNewChat}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-[#282a36] border border-[#44475a] text-xs font-semibold text-[#50fa7b] hover:border-[#50fa7b] hover:bg-[#44475a]/30 transition active:scale-95"
                >
                  <Plus className="w-3.5 h-3.5" />
                  <span>Start Fresh Chat</span>
                </button>
              )}
              {onRefreshSync && (
                <button
                  type="button"
                  onClick={onRefreshSync}
                  disabled={isSyncing}
                  className="flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-[#282a36] border border-[#44475a] text-xs font-semibold text-[#bd93f9] hover:border-[#bd93f9] hover:bg-[#44475a]/30 transition active:scale-95"
                >
                  <RefreshCw className={`w-3.5 h-3.5 ${isSyncing ? 'animate-spin' : ''}`} />
                  <span>Sync with Desktop</span>
                </button>
              )}
            </div>
          </div>
        ) : (
          workerMessages.map((msg) => {
            const messageIndex = messages.indexOf(msg);
            const isUser = msg.role === 'user';
            const isIntercom = msg.thread === 'intercom';
            const isEditing = isUser && editingId === msg.id;
            const { cleanContent, allThoughts } = isUser
              ? { cleanContent: msg.content, allThoughts: [] }
              : parseEmbeddedThoughts(msg.content, msg.thoughts || []);

            const isThisMsgBuffering = isBuffering && playingMessageId === msg.id;
            const isThisMsgActive = Boolean(
              playbackActive && playingMessageId === msg.id && (isPlaying || isPaused || isBuffering)
            );
            const isThisMsgPlaying = isThisMsgActive && !isThisMsgBuffering;
            const isErrorMsg = !isUser && (
              cleanContent.startsWith('Error communicating with') ||
              cleanContent.includes('429 Client Error') ||
              cleanContent.includes('Rate limit or concurrency quota exceeded') ||
              cleanContent.includes('Rate Limit Exceeded')
            );

            return (
              <div
                key={msg.id}
                className={`flex gap-2.5 ${isUser ? 'justify-end' : 'justify-start'} animate-fadeIn`}
              >
                {!isUser && (
                  <div className={`w-7 h-7 rounded-lg flex items-center justify-center shrink-0 mt-0.5 ${
                    isIntercom
                      ? 'bg-[#bd93f9]/30 border border-[#bd93f9] text-[#bd93f9]'
                      : 'bg-[#bd93f9]/20 border border-[#bd93f9]/40 text-[#bd93f9]'
                  }`}>
                    {isIntercom ? <Radio className="w-4 h-4" /> : <Bot className="w-4 h-4" />}
                  </div>
                )}

                <div
                  className={`min-w-0 rounded-2xl px-4 py-3 text-xs leading-relaxed relative group ${
                    isUser
                      ? isIntercom
                        ? 'max-w-[88%] sm:max-w-xl bg-[#232236] border border-[#bd93f9] text-[#f8f8f2] font-medium rounded-tr-none'
                        : 'max-w-[88%] sm:max-w-xl bg-[#bd93f9] text-[#1e1f29] font-medium rounded-tr-none'
                      : isIntercom
                      ? 'max-w-[calc(100%-2.75rem)] bg-[#232236] border border-[#bd93f9] text-[#f8f8f2] rounded-tl-none shadow-md'
                      : 'max-w-[calc(100%-2.75rem)] bg-[#282a36] border border-[#44475a] text-[#f8f8f2] rounded-tl-none shadow-md'
                  }`}
                >
                  {/* Collapsible Thoughts (for assistant messages) */}
                  {!isUser && allThoughts.length > 0 && (
                    <ThoughtAccordion
                      thoughts={allThoughts}
                      playbackId={`${msg.id}:reasoning`}
                      isPlaying={isPlaying && playingMessageId === `${msg.id}:reasoning`}
                      isBuffering={isBuffering && playingMessageId === `${msg.id}:reasoning`}
                      onPlayAudio={onPlayAudio}
                      onStopAudio={onStopAudio}
                    />
                  )}

                  {!isUser && (msg.actions?.length || 0) > 0 && (
                    <div className="mb-2 space-y-1">
                      {msg.actions!.map((action, index) => (
                        <div
                          key={`${action.tool}-${index}`}
                          className="rounded-lg border border-[#44475a] bg-[#1e1f29] px-2.5 py-1.5 text-[11px]"
                        >
                          <div className="font-semibold text-[#8be9fd]">{action.tool}</div>
                          {action.arguments ? (
                            <div className="text-[#6272a4] break-words whitespace-pre-wrap">{action.arguments}</div>
                          ) : null}
                          {action.result ? (
                            <div className="mt-0.5 text-[#f8f8f2]/80 break-words whitespace-pre-wrap">{action.result}</div>
                          ) : action.pending ? (
                            <div className="italic text-[#6272a4]">Running…</div>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  )}

                  {/* Message Body with Rich Markdown */}
                  <div className="select-text font-sans text-xs">
                    {isEditing ? (
                      <textarea
                        ref={editRef}
                        value={editDraft}
                        onChange={(event) => setEditDraft(event.target.value)}
                        onKeyDown={(event) => {
                          if (event.key === 'Escape') {
                            event.preventDefault();
                            event.stopPropagation();
                            cancelEdit();
                            return;
                          }
                          if (event.key === 'Enter' && !event.shiftKey) {
                            event.preventDefault();
                            submitEdit(messageIndex, msg.id);
                          }
                        }}
                        className="w-full min-h-[72px] max-h-48 bg-[#1e1f29] text-[#f8f8f2] rounded-lg px-2.5 py-2 text-xs leading-relaxed resize-none focus:outline-none"
                      />
                    ) : isUser ? (
                      <div className="whitespace-pre-wrap break-words">{msg.content}</div>
                    ) : isErrorMsg ? (
                      <div className="p-2.5 rounded-lg bg-[#ff5555]/15 border border-[#ff5555]/40 text-[#ff5555] space-y-1">
                        <div className="font-semibold flex items-center gap-1.5 text-xs text-[#ff5555]">
                          <AlertCircle className="w-3.5 h-3.5 shrink-0" />
                          <span>Model Execution Error</span>
                        </div>
                        <div className="text-[11px] leading-relaxed break-words font-mono text-[#f8f8f2]/90">
                          {cleanContent}
                        </div>
                      </div>
                    ) : cleanContent ? (
                      <MarkdownRenderer
                        content={cleanContent}
                        playbackPrefix={msg.id}
                        playingMessageId={playingMessageId}
                        playbackActive={Boolean(playbackActive && (isPlaying || isPaused || isBuffering))}
                        isBuffering={isBuffering}
                        onPlayAudio={onPlayAudio}
                        onStopAudio={onStopAudio}
                      />
                    ) : msg.streaming && isThinking ? (
                      <span className="italic text-[#6272a4] animate-pulse">Deliberating response...</span>
                    ) : allThoughts.length > 0 ? (
                      <span className="italic text-[#6272a4]">Deliberation finished (no output message produced).</span>
                    ) : (
                      <span className="italic text-[#6272a4]">No response content.</span>
                    )}
                  </div>

                  {isUser && onEditRetry && (
                    isEditing ? (
                      <div className="mt-2 space-y-1.5">
                        <div className="flex items-center justify-end gap-2">
                          <button
                            type="button"
                            onClick={cancelEdit}
                            className="px-2 py-1 rounded-lg text-[11px] font-semibold text-[#1e1f29]/70 hover:bg-[#1e1f29]/10"
                          >
                            Cancel
                          </button>
                          <button
                            type="button"
                            onClick={() => submitEdit(messageIndex, msg.id)}
                            disabled={!editDraft.trim() || isThinking}
                            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-[#1e1f29] text-[#f8f8f2] text-[11px] font-semibold disabled:opacity-40"
                          >
                            <RotateCcw className="w-3 h-3" />
                            Save &amp; Retry
                          </button>
                        </div>
                        <p className="text-[10px] text-[#1e1f29]/60 text-right">
                          Enter to retry · Shift+Enter for a new line · Esc to cancel
                        </p>
                      </div>
                    ) : (
                      <div className="flex items-center justify-end gap-1 mt-2 pt-1 border-t border-[#1e1f29]/15">
                        <button
                          type="button"
                          onClick={() => beginEdit(msg)}
                          disabled={isThinking}
                          title={isThinking ? 'Wait for the current reply to finish' : 'Edit this prompt and run it again. Later messages in this chat are replaced.'}
                          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[11px] font-semibold text-[#1e1f29]/80 hover:bg-[#1e1f29]/10 disabled:opacity-40 disabled:cursor-not-allowed"
                        >
                          <Pencil className="w-3 h-3" />
                          Edit
                        </button>
                        <button
                          type="button"
                          onClick={() => retryFrom(messageIndex)}
                          disabled={isThinking}
                          title={isThinking ? 'Wait for the current reply to finish' : 'Run this prompt again. Later messages in this chat are replaced.'}
                          className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[11px] font-semibold text-[#1e1f29]/80 hover:bg-[#1e1f29]/10 disabled:opacity-40 disabled:cursor-not-allowed"
                        >
                          <RotateCcw className="w-3 h-3" />
                          Retry
                        </button>
                        {isIntercom && onPromoteIntercom && (
                          <button
                            type="button"
                            onClick={() => onPromoteIntercom(msg.id)}
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md text-[11px] font-semibold text-[#bd93f9] hover:bg-[#bd93f9]/20"
                            title="Promote into task workflow"
                          >
                            <Pin className="w-3 h-3" />
                            Promote
                          </button>
                        )}
                      </div>
                    )
                  )}

                  {/* Action Row for Assistant Messages */}
                  {!isUser && !msg.streaming && (
                    <div className="flex items-center justify-end gap-2.5 mt-2 pt-1 border-t border-[#44475a]/40 text-[#6272a4]">
                      {isIntercom && onPromoteIntercom && (
                        <button
                          type="button"
                          onClick={() => onPromoteIntercom(msg.id)}
                          className="px-1.5 py-0.5 rounded text-[11px] font-semibold text-[#bd93f9] hover:text-[#50fa7b] hover:bg-[#bd93f9]/10 transition active:scale-95 flex items-center gap-1"
                          title="Promote into task workflow"
                        >
                          <Pin className="w-3 h-3" />
                          <span>Promote</span>
                        </button>
                      )}
                      {onEditRetry && (
                        <button
                          type="button"
                          onClick={() => retryFrom(messageIndex)}
                          disabled={isThinking}
                          className="p-1 hover:text-[#f8f8f2] transition active:scale-95 disabled:opacity-40 disabled:cursor-not-allowed"
                          title={isThinking ? 'Wait for the current reply to finish' : 'Run the prompt above again. Later messages in this chat are replaced.'}
                        >
                          <RotateCcw className="w-3.5 h-3.5" />
                        </button>
                      )}
                      {/* Copy message text */}
                      <button
                        onClick={() => handleCopy(msg.id, cleanContent || msg.content)}
                        className="p-1 hover:text-[#f8f8f2] transition active:scale-95"
                        title="Copy message as shown"
                      >
                        {copiedId === msg.id ? (
                          <Check className="w-3.5 h-3.5 text-[#50fa7b]" />
                        ) : (
                          <Copy className="w-3.5 h-3.5" />
                        )}
                      </button>

                      {/* TTS Playback on Phone */}
                      {onPlayAudio && (
                        <button
                          onClick={() => {
                            if (isThisMsgActive) {
                              onStopAudio?.();
                            } else {
                              onPlayAudio(cleanContent || msg.content, msg.id);
                            }
                          }}
                          className={`p-1 rounded transition active:scale-95 flex items-center gap-1 ${
                            isThisMsgPlaying
                              ? 'text-[#ff5555] bg-[#ff5555]/10'
                              : isThisMsgBuffering
                              ? 'text-[#bd93f9]'
                              : 'hover:text-[#bd93f9]'
                          }`}
                          title={
                            isThisMsgBuffering
                              ? 'Synthesizing speech...'
                              : isThisMsgPlaying
                              ? 'Stop speech playback'
                              : 'Read aloud on this device'
                          }
                        >
                          {isThisMsgBuffering ? (
                            <Loader2 className="w-3.5 h-3.5 animate-spin text-[#bd93f9]" />
                          ) : isThisMsgPlaying ? (
                            <Square className="w-3.5 h-3.5 fill-current text-[#ff5555]" />
                          ) : (
                            <Volume2 className="w-3.5 h-3.5" />
                          )}
                        </button>
                      )}
                    </div>
                  )}
                </div>

                {isUser && (
                  <div className="w-7 h-7 rounded-lg bg-[#50fa7b]/20 border border-[#50fa7b]/40 flex items-center justify-center text-[#50fa7b] shrink-0 mt-0.5">
                    <User className="w-4 h-4" />
                  </div>
                )}
              </div>
            );
          })
        )}

        {/* Live Typing / Thinking Indicator */}
        {isThinking && (
          <div className="flex items-center gap-2 text-xs text-[#6272a4] pl-2 animate-pulse">
            <span className="w-2 h-2 rounded-full bg-[#bd93f9]" />
            <span>EidosBot is thinking...</span>
          </div>
        )}

        {/* Transcribing audio indicator */}
        {isTranscribing && (
          <div className="flex items-center gap-2 text-xs text-[#50fa7b] pl-2 animate-pulse">
            <Loader2 className="w-3.5 h-3.5 animate-spin text-[#50fa7b]" />
            <span>
              {pendingSttCount > 1
                ? `Transcribing your speech (${pendingSttCount} queued)...`
                : 'Transcribing your speech...'}
            </span>
          </div>
        )}

        {playbackError && (
          <div className="text-[11px] text-[#ff5555] bg-[#ff5555]/10 border border-[#ff5555]/30 rounded-lg p-2 text-center">
            {playbackError}
          </div>
        )}

      </div>
      {!pinnedToBottom && workerMessages.length > 0 && (
        <button
          type="button"
          onClick={followLatest}
          className="absolute bottom-3 left-1/2 z-10 inline-flex -translate-x-1/2 items-center gap-1.5 rounded-full border border-[#44475a] bg-[#282a36]/95 px-3 py-1.5 text-[11px] font-semibold text-[#f8f8f2] shadow-lg hover:border-[#bd93f9] hover:text-[#bd93f9] transition active:scale-95"
        >
          <ChevronDown className="w-3.5 h-3.5" />
          Latest
        </button>
      )}
      </div>

      <SharedFiles
        files={sharedFiles}
        token={token}
        readAloud={{
          playingMessageId,
          playbackActive: Boolean(playbackActive && (isPlaying || isPaused || isBuffering)),
          isBuffering,
          onPlayAudio,
          onStopAudio,
        }}
      />

      {/* Voice Controls Bar & Input Form */}
      <div className="bg-[#1e1f29] border-t border-[#44475a]">
        {!composerCollapsed && (
          <button
            type="button"
            onClick={collapseComposer}
            disabled={isRecording || isTranscribing || isUploading}
            title="Collapse the composer so the conversation can use the screen"
            className="w-full flex items-center justify-center gap-1.5 py-2 bg-[#282a36] border-b border-[#44475a] text-[11px] font-semibold text-[#6272a4] hover:text-[#f8f8f2] hover:bg-[#44475a]/40 transition disabled:opacity-40 disabled:cursor-not-allowed"
          >
            <ChevronDown className="w-3.5 h-3.5" />
            <span>Collapse</span>
          </button>
        )}
        <div className={`space-y-2 ${composerCollapsed ? 'px-3 py-2' : 'p-3'}`}>

        {/* Quick Voice Bar */}
        {!composerCollapsed && (
        <div className="flex items-center justify-between text-[11px] text-[#6272a4] px-1">
          <div className="flex items-center gap-3">
            {/* Auto-Read responses toggle */}
            {onToggleAutoSpeak && (
              <button
                type="button"
                onClick={onToggleAutoSpeak}
                className={`flex items-center gap-1.5 transition active:scale-95 ${
                  autoSpeak ? 'text-[#50fa7b] font-medium' : 'hover:text-[#f8f8f2]'
                }`}
                title="Automatically read assistant responses aloud"
              >
                {autoSpeak ? <Volume2 className="w-3.5 h-3.5" /> : <VolumeX className="w-3.5 h-3.5" />}
                <span>Auto-Read: {autoSpeak ? 'ON' : 'OFF'}</span>
              </button>
            )}

            {/* Auto-Submit speech toggle */}
            <button
              type="button"
              onClick={toggleAutoSubmitVoice}
              className={`flex items-center gap-1.5 transition active:scale-95 ${
                autoSubmitVoice ? 'text-[#bd93f9] font-medium' : 'hover:text-[#f8f8f2]'
              }`}
              title="Send prompt automatically once dictation stops"
            >
              <span>Auto-Send Voice: {autoSubmitVoice ? 'ON' : 'OFF'}</span>
            </button>
          </div>
        </div>
        )}

        {/* Active Recording / Transcription Banner */}
        {isRecording && (
          <div className="flex items-center justify-between px-3 py-2 bg-[#ff5555]/15 border border-[#ff5555]/40 rounded-xl text-xs text-[#f8f8f2] shadow-sm animate-fadeIn">
            <div className="flex items-center gap-2">
              <span className="w-2.5 h-2.5 rounded-full bg-[#ff5555] animate-ping" />
              <span className="font-semibold text-[#ff5555]">Recording ({formatDuration(recordingDuration)})</span>
              <span className="text-[#6272a4] text-[11px] hidden sm:inline">• Continuous STT (won't cut out)</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={cancelRecording}
                className="px-2.5 py-1 rounded-lg bg-[#282a36] hover:bg-[#44475a] text-[#6272a4] hover:text-[#ff5555] text-[11px] font-medium transition active:scale-95"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={stopRecording}
                className="px-3 py-1 rounded-lg bg-[#ff5555] hover:bg-[#ff5555]/90 text-white font-semibold text-[11px] shadow-sm transition active:scale-95 flex items-center gap-1"
              >
                <Square className="w-3 h-3 fill-current" /> Finish
              </button>
            </div>
          </div>
        )}

        {isTranscribing && (
          <div className="flex items-center gap-2 px-3 py-2 bg-[#50fa7b]/15 border border-[#50fa7b]/40 rounded-xl text-xs text-[#50fa7b] animate-fadeIn">
            <Loader2 className="w-4 h-4 animate-spin text-[#50fa7b] shrink-0" />
            <span className="font-medium">
              {pendingSttCount > 1
                ? `Transcribing audio (${pendingSttCount} in queue — tap Dictate to queue another)...`
                : 'Transcribing audio (tap Dictate to queue another)...'}
            </span>
          </div>
        )}

        {retryNotice && (
          <div className="text-[11px] text-[#ffb86c] bg-[#ffb86c]/10 border border-[#ffb86c]/30 rounded-lg p-2 flex items-start justify-between gap-2">
            <span>{retryNotice}</span>
            {onDismissRetryNotice && (
              <button
                type="button"
                onClick={onDismissRetryNotice}
                className="text-[#6272a4] hover:text-[#f8f8f2] font-bold px-1"
              >
                ✕
              </button>
            )}
          </div>
        )}

        {attachNotice && (
          <div className="text-[11px] text-[#ff5555] bg-[#ff5555]/10 border border-[#ff5555]/30 rounded-lg p-2">
            {attachNotice}
          </div>
        )}

        {/* Input Form Bar */}
        <form
          onSubmit={handleSubmit}
          className="max-w-3xl mx-auto bg-[#282a36] border border-[#44475a] focus-within:border-[#bd93f9] focus-within:ring-1 focus-within:ring-[#bd93f9]/40 rounded-2xl shadow-lg transition-all flex flex-col overflow-hidden"
        >
          {/* Channel Selector: Task vs Intercom */}
          <div className="flex items-center gap-1.5 px-3 pt-2">
            <button
              type="button"
              onClick={() => setActiveChannel('task')}
              className={`text-[11px] px-2.5 py-0.5 rounded-full font-semibold transition ${
                activeChannel === 'task'
                  ? 'bg-[#bd93f9] text-[#282a36]'
                  : 'bg-[#44475a]/40 text-[#6272a4] hover:text-[#f8f8f2]'
              }`}
            >
              ⚡ Task
            </button>
            <button
              type="button"
              onClick={() => {
                setActiveChannel('intercom');
                setIntercomOpen(true);
              }}
              className={`text-[11px] px-2.5 py-0.5 rounded-full font-semibold flex items-center gap-1 transition ${
                activeChannel === 'intercom'
                  ? 'bg-[#bd93f9] text-[#282a36]'
                  : 'bg-[#44475a]/40 text-[#bd93f9] hover:bg-[#bd93f9]/20'
              }`}
            >
              <Radio className="w-3 h-3" />
              <span>Intercom</span>
            </button>
            {isThinking && (
              <span className="text-[10px] text-[#50fa7b] ml-auto animate-pulse flex items-center gap-1 font-medium">
                <span className="w-1.5 h-1.5 rounded-full bg-[#50fa7b]"></span>
                Worker busy
              </span>
            )}
          </div>

          {pendingFiles.length > 0 && (
            <div className="flex flex-wrap gap-1.5 px-3 pt-2">
              {pendingFiles.map((file, index) => (
                <span
                  key={`${file.name}-${index}`}
                  className="inline-flex items-center gap-1 max-w-full px-2 py-1 rounded-lg bg-[#44475a]/50 text-[11px] text-[#f8f8f2]"
                >
                  <Paperclip className="w-3 h-3 text-[#bd93f9] shrink-0" />
                  <span className="truncate">{file.name}</span>
                  <button
                    type="button"
                    title="Remove file"
                    onClick={() => setPendingFiles((prev) => prev.filter((_, i) => i !== index))}
                    className="text-[#6272a4] hover:text-[#ff5555]"
                  >
                    <X className="w-3 h-3" />
                  </button>
                </span>
              ))}
            </div>
          )}
          <div className={composerCollapsed ? 'flex items-center gap-1.5 px-1.5 py-1.5' : 'flex flex-col'}>
          {composerCollapsed && (
            <button
              type="button"
              onClick={handleCollapsedMic}
              disabled={isThinking && !parallelActions && activeChannel !== 'intercom' && !onSendIntercom}
              title={
                isTranscribing
                  ? `Transcribing (${pendingSttCount} queued) — tap to dictate another`
                  : activeChannel === 'intercom' || (isThinking && onSendIntercom && !parallelActions)
                  ? 'Dictate message to Intercom'
                  : isThinking && !parallelActions
                  ? 'Dictation waits until the local model is free.'
                  : 'Dictate and open the composer'
              }
              className={`shrink-0 p-2 rounded-xl transition active:scale-95 ${
                isTranscribing
                  ? 'text-[#50fa7b]'
                  : 'text-[#bd93f9] hover:bg-[#bd93f9]/10'
              }`}
            >
              {isTranscribing ? (
                <Loader2 className="w-4 h-4 animate-spin" />
              ) : (
                <Mic className="w-4 h-4" />
              )}
            </button>
          )}

          {/* Text input area */}
          <div className={composerCollapsed ? 'flex-1 min-w-0' : 'px-3.5 pt-2.5 pb-1 relative'}>
            <textarea
              ref={textareaRef}
              rows={1}
              value={inputText}
              onChange={(e) => setInputText(e.target.value)}
              onFocus={expandComposer}
              onKeyDown={handleKeyDown}
              placeholder={
                composerCollapsed
                  ? activeChannel === 'intercom'
                    ? 'Message Intercom...'
                    : 'Message EidosBot...'
                  : isRecording
                  ? 'Listening... Speak freely at your pace (tap Finish when done)'
                  : isTranscribing
                  ? 'Transcribing with STT...'
                  : activeChannel === 'intercom' || (isThinking && !parallelActions)
                  ? 'Chat with Intercom (brainstorm, ask questions, or steer worker)...'
                  : 'Message EidosBot... (Shift+Enter for newline)'
              }
              className={`w-full bg-transparent text-sm text-[#f8f8f2] placeholder-[#6272a4] leading-relaxed resize-none focus:outline-none transition-[height] duration-100 ease-out ${
                composerCollapsed
                  ? 'h-10 max-h-10 overflow-hidden py-2'
                  : isExpanded
                  ? 'min-h-[160px] max-h-80 overflow-y-auto'
                  : 'min-h-[40px] max-h-48 overflow-y-auto'
              }`}
            />
          </div>

          {composerCollapsed && isThinking && (
            <button
              type="button"
              onClick={handleStopTask}
              title="Stop the current task"
              className="shrink-0 p-2 rounded-xl bg-[#ff5555] text-white transition active:scale-95"
            >
              <Square className="w-4 h-4 fill-current" />
            </button>
          )}

          {/* Action Toolbar */}
          {!composerCollapsed && (
          <div className="flex items-center justify-between px-2.5 py-1.5 border-t border-[#44475a]/30 bg-[#21232d]/50">
            {/* Left Actions */}
            <div className="flex items-center gap-1">
              <input
                ref={fileInputRef}
                type="file"
                multiple
                className="hidden"
                onChange={(e) => {
                  const chosen = Array.from(e.target.files || []);
                  if (chosen.length) {
                    setPendingFiles((prev) => [...prev, ...chosen]);
                    setAttachNotice(null);
                  }
                  e.target.value = '';
                }}
              />
              <button
                type="button"
                onClick={() => fileInputRef.current?.click()}
                disabled={isUploading}
                title="Attach a file for Eidos to read"
                className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl text-xs font-medium text-[#8be9fd] hover:bg-[#8be9fd]/10 transition active:scale-95 disabled:opacity-40"
              >
                <Paperclip className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">Attach</span>
              </button>
              {/* Dictate Button */}
              <button
                type="button"
                onClick={toggleRecording}
                disabled={isThinking && !parallelActions && activeChannel !== 'intercom' && !onSendIntercom}
                title={
                  isRecording
                    ? 'Recording in progress... Tap to finish and transcribe'
                    : isTranscribing
                    ? `Transcribing (${pendingSttCount} queued) — tap to record next clip in queue`
                    : activeChannel === 'intercom' || (isThinking && onSendIntercom && !parallelActions)
                    ? 'Dictate message to Intercom'
                    : isThinking && !parallelActions
                    ? 'Dictation waits until the local model is free.'
                    : 'Push to Dictate'
                }
                className={`flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl text-xs font-medium transition active:scale-95 ${
                  isRecording
                    ? 'bg-[#ff5555] text-white animate-pulse shadow-[0_0_10px_#ff5555]'
                    : isTranscribing
                    ? 'bg-[#44475a]/60 text-[#50fa7b]'
                    : 'text-[#bd93f9] hover:bg-[#bd93f9]/10'
                }`}
              >
                {isRecording ? (
                  <>
                    <Square className="w-3.5 h-3.5 fill-current" />
                    <span>Stop ({formatDuration(recordingDuration)})</span>
                  </>
                ) : isTranscribing ? (
                  <>
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    <span className="hidden sm:inline">
                      {pendingSttCount > 1 ? `Queued (${pendingSttCount})` : 'Transcribing...'}
                    </span>
                  </>
                ) : (
                  <>
                    <Mic className="w-3.5 h-3.5" />
                    <span className="hidden sm:inline">Dictate</span>
                  </>
                )}
              </button>
            </div>

            {/* Right Actions */}
            <div className="flex items-center gap-1.5">
              {/* Character count */}
              {inputText.length > 0 && (
                <span className="text-[11px] text-[#6272a4] hidden sm:inline mr-1">
                  {inputText.length} chars
                </span>
              )}

              {/* Expand / Minimize Toggle */}
              <button
                type="button"
                onClick={() => setIsExpanded((prev) => !prev)}
                title={isExpanded ? 'Collapse editor' : 'Expand editor for multi-line drafting'}
                className={`p-2 rounded-xl transition active:scale-95 ${
                  isExpanded
                    ? 'text-[#bd93f9] bg-[#bd93f9]/15'
                    : 'text-[#6272a4] hover:text-[#f8f8f2] hover:bg-[#44475a]/40'
                }`}
              >
                {isExpanded ? <Minimize2 className="w-4 h-4" /> : <Maximize2 className="w-4 h-4" />}
              </button>

              {/* Stop audio, stop this chat's task, and send stay independent. */}
              {isPlaying && (
                <button
                  type="button"
                  onClick={handleStopSpeech}
                  title="Stop audio playback. The reply stays in the chat."
                  className="flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-[#44475a] text-[#f8f8f2] font-bold text-xs hover:bg-[#6272a4] transition active:scale-95 shadow-md"
                >
                  <VolumeX className="w-3.5 h-3.5" />
                  <span>Stop audio</span>
                </button>
              )}
              {isThinking && (
                <button
                  type="button"
                  onClick={handleStopTask}
                  title="Stop active worker task (Esc)"
                  className="flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-[#ff5555] text-white font-bold text-xs hover:bg-[#ff5555]/90 transition active:scale-95 shadow-md animate-pulse"
                >
                  <Square className="w-3.5 h-3.5 fill-current" />
                  <span>Stop Worker</span>
                </button>
              )}
              {(!isThinking || activeChannel === 'intercom' || parallelActions) && (
                <button
                  type="submit"
                  disabled={(!inputText.trim() && pendingFiles.length === 0) || isUploading}
                  title={activeChannel === 'intercom' ? 'Send to Intercom' : pendingFiles.length ? 'Send message and files' : 'Send Message (Enter)'}
                  className="flex items-center gap-1.5 px-3.5 py-2 rounded-xl bg-[#bd93f9] text-[#1e1f29] font-medium text-xs hover:bg-[#bd93f9]/90 disabled:opacity-30 disabled:cursor-not-allowed transition active:scale-95 shadow-md"
                >
                  <span>{activeChannel === 'intercom' ? 'Intercom' : isUploading ? 'Sending…' : 'Send'}</span>
                  <Send className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
          </div>
          )}
          </div>
        </form>
        </div>
      </div>
    </div>
  );
};
