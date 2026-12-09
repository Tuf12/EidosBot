# Implementation Plan: Live Intercom & Pluggable Speech Architecture

**Specification:** [`docs/specs/SPEC_LIVE_INTERCOM_CONVERSATION.md`](../specs/SPEC_LIVE_INTERCOM_CONVERSATION.md)  
**Related Specs:** [`docs/specs/SPEC_LIVE_CONVERSATION.md`](../specs/SPEC_LIVE_CONVERSATION.md), [`docs/specs/SPEC_COMPUTE_RESOURCE_POLICY.md`](../specs/SPEC_COMPUTE_RESOURCE_POLICY.md)  
**Target Modules:** `eidos/voice/`, `eidos/core/`, `eidos/ui/`, `eidos/memory/conversation_store.py`, `eidos/gateway/server.py`, `web/src/`  
**Status:** Completed  
**Estimated Complexity:** High (cross-cutting: speech abstraction, concurrent agent session, live steering queue, dual-surface UI on PyQt and React PWA)

---

## 1. Objectives & Architectural Guardrails

### Primary Goal
Enable concurrent, low-latency conversational interaction ("Track B Intercom") while EidosBot executes autonomous multi-step desktop tasks ("Track A Worker"). Unlock speech synthesis (TTS) and speech-to-text (STT) through pluggable OpenAI-compatible API providers (running on the local RTX 5060 Ti 16GB GPU or remote servers), with mid-run steering and context promotion.

### Non-Negotiable Guardrails
1. **Workstation Stability & No Back-to-Back Heavy App Tests:**  
   *Per user rule*, never run tests that boot the full desktop app or local LLM back-to-back, as this risks thermal overload, force-closing Cursor, and system shutdowns. All automated tests MUST be fast, isolated unit tests using mock API clients and stubs.
2. **Strict Compute Partitioning:**  
   Reasoning models for both Track A and Track B use Cloud/API providers (Meta Muse, Chutes Kimi/Qwen, etc.). The local RTX 5060 Ti GPU is reserved strictly for lightweight, blazing-fast speech inference (Faster-Whisper STT and Kokoro-FastAPI TTS), keeping total local VRAM usage under 3.5GB.
3. **Strict Context Isolation (Zero Chatter Bleed):**  
   Intercom discussions (brainstorming, vocabulary questions, banter) are stored with `thread = 'intercom'` and `isMainThread = 0`. Casual chatter is NEVER injected into Track A's ReAct prompt. Track A only receives explicitly promoted directives.
4. **Sandboxed Track B Execution:**  
   Intercom Eidos has read-only perception of worker telemetry. It has NO access to desktop manipulation tools (mouse clicks, shell execution, file writes). It interacts with the environment exclusively by queueing steering directives for Track A.
5. **Zero-Regression Fallbacks:**  
   If an OpenAI-compatible speech endpoint is unavailable or misconfigured, the voice engine must automatically fall back to in-process native Kokoro and Parakeet without crashing.

---

## 2. File Modification & Creation Inventory

| File | Change Type | Responsibility |
|---|---|---|
| `eidos/voice/providers/base.py` | **New File** | Abstract base classes `BaseTTSProvider` and `BaseSTTProvider`. |
| `eidos/voice/providers/openai_speech.py` | **New File** | OpenAI-compatible TTS (`/v1/audio/speech`) and STT (`/v1/audio/transcriptions`) implementations. |
| `eidos/voice/providers/native_kokoro.py` | **New File** | Adapter wrapping existing in-process Kokoro worker into `BaseTTSProvider`. |
| `eidos/voice/providers/native_parakeet.py` | **New File** | Adapter wrapping existing in-process Parakeet STT into `BaseSTTProvider`. |
| `eidos/voice/factory.py` | **New File** | Factory functions to instantiate TTS/STT providers from config with fallback logic. |
| `eidos/core/telemetry.py` | **New File** | Thread-safe `AgentTelemetryObserver` and `WorkerTelemetrySnapshot`. |
| `eidos/voice/intercom.py` | **New File** | `IntercomSession` controller managing Track B persona, telemetry injection, and streaming dialogue. |
| `eidos/core/loop.py` | Modification | Hook telemetry updates into step lifecycle; add `_steering_queue` and pre-step directive injection; register `review_intercom_history` tool. |
| `eidos/voice/voice_manager.py` | Modification | Integrate provider factory; coordinate dual-track voice capture and playback. |
| `eidos/voice/speech_stream.py` | Modification | Support streaming chunks via `BaseTTSProvider`; low-latency early clause flush; instant barge-in cancel. |
| `eidos/memory/conversation_store.py` | Modification | Add `thread` column to `Message` table; methods for storing and fetching Intercom history. |
| `eidos/ui/pill.py` | Modification | Dual status indicators (Worker + Intercom); Intercom mic toggle action & shortcut. |
| `eidos/ui/chat.py` | Modification | Intercom message bubble rendering, `📌 Promote to Task` action button, and steering links. |
| `eidos/ui/settings_dialog.py` | Modification | "Speech & Intercom" tab with provider selection, endpoints, and live test buttons. |
| `eidos/gateway/server.py` | Modification | Add REST endpoints and WebSocket events for telemetry, Intercom streaming, steering, and promotion. |
| `web/src/types/gateway.ts` | Modification | TypeScript types for Intercom messages, worker telemetry, and steering events. |
| `web/src/hooks/useEidosWS.ts` | Modification | WebSocket event listeners and dispatchers for Intercom and steering. |
| `web/src/components/ChatView.tsx` | Modification | Unlocked composer during tasks; `Task \| Intercom` toggle; Live Worker Telemetry banner; promote actions. |
| `web/src/components/ModelSettingsModal.tsx`| Modification | Speech & Intercom provider settings for the web dashboard. |
| `config.example.yaml` | Modification | Update `voice:` section with `tts:` and `stt:` provider blocks. |
| `tests/test_speech_providers.py` | **New File** | Fast unit tests for TTS/STT providers with HTTP mocks. |
| `tests/test_intercom_telemetry.py` | **New File** | Unit tests for telemetry snapshot, steering queue, and thread isolation. |

---

## 3. Detailed Phase-by-Phase Implementation Plan

### Phase 1: Pluggable Speech Engine Layer (STT & TTS) [COMPLETED]

#### 1.1. Base Provider Interfaces (`eidos/voice/providers/base.py`)
```python
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

class BaseTTSProvider(ABC):
    @abstractmethod
    def synthesize(self, text: str, voice: Optional[str] = None, speed: float = 1.0) -> bytes:
        """Synthesize text into complete WAV/MP3 audio bytes."""
        ...

    @abstractmethod
    def synthesize_stream(self, text: str, voice: Optional[str] = None, speed: float = 1.0) -> Iterator[bytes]:
        """Stream synthesized audio chunks as they become available."""
        ...

    @abstractmethod
    def list_voices(self) -> List[Dict[str, Any]]:
        """Return list of available voice dictionaries with 'id' and 'label'."""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if backend is reachable and initialized."""
        ...

class BaseSTTProvider(ABC):
    @abstractmethod
    def transcribe(self, audio_data: bytes | Path | str, language: Optional[str] = None) -> str:
        """Transcribe audio to text."""
        ...

    @abstractmethod
    def is_available(self) -> bool:
        ...
```

#### 1.2. OpenAI-Compatible Speech Implementation (`eidos/voice/providers/openai_speech.py`)
- `OpenAICompatibleTTSProvider`:
  - Connects to standard `POST {base_url}/audio/speech`.
  - Supports streaming response (`response.iter_content(chunk_size=4096)`).
  - Configurable `model` (e.g. `kokoro`), `voice` (e.g. `bm_george`), and `speed`.
  - Timeout handling and graceful connection failure detection.
- `OpenAICompatibleSTTProvider`:
  - Connects to standard `POST {base_url}/audio/transcriptions`.
  - Sends multipart form data with audio payload, `model` (e.g. `whisper-large-v3-turbo`), and `language`.
  - Returns `response.json().get("text", "")`.

#### 1.3. Native Adapters (`native_kokoro.py` & `native_parakeet.py`)
- Wrap existing `KokoroTTS` and `ParakeetSTT` into the `BaseTTSProvider` and `BaseSTTProvider` protocols.
- Retain backwards compatibility for zero-setup local deployments.

#### 1.4. Factory & Config Updates (`eidos/voice/factory.py`, `config.example.yaml`)
- `create_tts_provider(cfg)`: Instantiates `OpenAICompatibleTTSProvider` when configured, falling back to `KokoroNativeProvider` if offline or set to native.
- `create_stt_provider(cfg)`: Instantiates `OpenAICompatibleSTTProvider` when configured, falling back to `ParakeetNativeProvider`.
- Update `VoiceManager` in `eidos/voice/voice_manager.py` to use these providers.

---

### Phase 2: Agent Telemetry Bus & Mid-Run Steering Queue [COMPLETED]

#### 2.1. Telemetry Observer (`eidos/core/telemetry.py`)
```python
@dataclass
class WorkerTelemetrySnapshot:
    task_id: str = ""
    goal: str = ""
    step_number: int = 0
    step_ceiling: int = 0
    active_tool: Optional[str] = None
    active_tool_args: Optional[Dict[str, Any]] = None
    latest_thought: str = ""
    last_action_result: Optional[str] = None
    start_time: float = 0.0
    status_label: str = "Idle"
    is_active: bool = False

class AgentTelemetryObserver:
    def __init__(self):
        self._lock = threading.Lock()
        self._current = WorkerTelemetrySnapshot()
        self._listeners: List[Callable[[WorkerTelemetrySnapshot], None]] = []

    def update(self, **kwargs):
        with self._lock:
            for k, v in kwargs.items():
                if hasattr(self._current, k):
                    setattr(self._current, k, v)
            snapshot = copy.deepcopy(self._current)
        for listener in self._listeners:
            try:
                listener(snapshot)
            except Exception:
                pass

    def get_snapshot(self) -> WorkerTelemetrySnapshot:
        with self._lock:
            return copy.deepcopy(self._current)

    def format_for_prompt(self) -> str:
        snap = self.get_snapshot()
        if not snap.is_active:
            return "<worker_telemetry>\nWorker Status: Idle (No active task)\n</worker_telemetry>"
        elapsed = round(time.time() - snap.start_time, 1) if snap.start_time else 0
        return (
            f"<worker_telemetry>\n"
            f"Active Goal: {snap.goal}\n"
            f"Progress: Step {snap.step_number}/{snap.step_ceiling}\n"
            f"Current Action: {snap.status_label}\n"
            f"Latest Thought: {snap.latest_thought[:200]}\n"
            f"Elapsed: {elapsed}s\n"
            f"</worker_telemetry>"
        )
```

#### 2.2. Steering Queue Integration (`eidos/core/loop.py`)
- Add `self.telemetry = AgentTelemetryObserver()` to `AgentLoop`.
- Update telemetry at task start, thought emission, tool execution start/end, and task finish.
- Add thread-safe `_steering_queue = queue.Queue()` to `AgentLoop`.
- Add public method `AgentLoop.steer_task(directive: str) -> bool`.
- In `AgentLoop._run_task_body()`, before invoking the reasoning model on step $N$:
  ```python
  # Drain steering queue
  steering_notes = []
  while not self._steering_queue.empty():
      try:
          steering_notes.append(self._steering_queue.get_nowait())
      except queue.Empty:
          break
  if steering_notes:
      injected_text = "\n[USER MID-RUN STEERING DIRECTIVE]:\n" + "\n".join(f"- {n}" for n in steering_notes)
      user_turn_prompt += "\n" + injected_text
  ```

#### 2.3. Worker Review Tool (`review_intercom_history`)
- Define tool schema in `eidos/core/context.py`.
- Tool implementation in `eidos/core/loop.py`: fetches the last $N$ messages from `ConversationStore` where `thread = 'intercom'`, returning them cleanly formatted.

---

### Phase 3: Intercom Conversational Agent Core [COMPLETED]

#### 3.1. Database Schema Update (`eidos/memory/conversation_store.py`)
- Add `thread TEXT NOT NULL DEFAULT 'main'` to `Message` table (migrated via `PRAGMA table_info`).
- Add index on `(conversationId, thread)`.
- Add methods:
  - `add_intercom_message(conversation_id, role, content, metadata=None) -> str`
  - `get_intercom_messages(conversation_id, limit=20) -> List[Dict[str, Any]]`
  - `promote_intercom_message(message_id, conversation_id) -> bool` (copies content into a main-thread user/system message).

#### 3.2. Intercom Session Manager (`eidos/voice/intercom.py`)
- `IntercomSession`:
  - Maintains separate message history for the active conversation's Intercom thread.
  - Dynamically builds the system prompt:
    ```markdown
    You are Eidos Intercom, a versatile conversational peer and co-pilot.
    You converse naturally with the user while Worker Eidos carries out autonomous tasks.

    Key Traits:
    - You are a knowledgeable, thoughtful companion. You are NOT just a status reporter.
    - Freely discuss word definitions, brainstorm ideas, answer trivia, or chat casually.
    - When asked about the ongoing work, use the <worker_telemetry> block below.
    - If the user gives instructions intended for the active task, ask for confirmation:
      "Should I tell the worker to adopt that?" If they confirm, emit [STEER: <instruction>].
    - Keep spoken responses crisp, friendly, and conversational (avoid code walls or markdown tables).
    ```
  - Appends `<worker_telemetry>` dynamically before each generation pass.
  - Streams response tokens from cloud/API model router via generator.

---

### Phase 4: Sub-500ms Streaming Voice Pipeline [COMPLETED]

#### 4.1. Rapid Token & Clause Chunker
- Update `eidos/voice/chunker.py`:
  - Add early-flush logic: On the first chunk, break on the first clause boundary (`, `, `.`, `!`, `?`, `:`) once 5–8 words arrive, enabling sub-400ms audio output.
  - Subsequent chunks use standard sentence boundaries.

#### 4.2. Overlapped Synthesis in `SpeechStreamer` (`eidos/voice/speech_stream.py`)
- Connect `BaseTTSProvider.synthesize_stream` or rapid parallel chunk requests to the playback queue.
- While chunk 1 plays through audio output, chunk 2 synthesizes concurrently.
- Instant barge-in: `abort_speech()` immediately terminates active synthesis, drops buffered audio, and stops speaker output.

---

### Phase 5: Desktop PyQt GUI & Status Pill [COMPLETED]

#### 5.1. Status Pill Updates (`eidos/ui/pill.py`)
- Add secondary badge or toggle icon for Intercom status (`Intercom: Ready`, `Intercom: Speaking`).
- Add global hotkey listener (`<ctrl>+<alt>+<i>`) to activate Intercom push-to-talk.

#### 5.2. Chat View Enhancements (`eidos/ui/chat.py`)
- Style Intercom messages with a distinct purple Dracula accent and `[Intercom]` tag.
- Add `📌 Promote to Workflow` button on Intercom message bubbles.
- When clicked, invokes `promote_intercom_message` and appends a promoted record to the main chat.

#### 5.3. Settings Dialog ("Speech & Intercom" Tab) (`eidos/ui/settings_dialog.py`)
- Form inputs for:
  - TTS Provider (`OpenAI Compatible` / `Kokoro Native`)
  - TTS Base URL, API Key, Model, Voice ID, Speed
  - STT Provider (`OpenAI Compatible` / `Parakeet Native`)
  - STT Base URL, API Key, Model
- Live "Test TTS" and "Test STT" buttons with inline status labels.

---

### Phase 6: Remote Gateway WebApp & Mobile PWA Integration [COMPLETED]

#### 6.1. Gateway Protocol Extensions (`eidos/gateway/server.py`)
- WebSocket events:
  - Push `worker_telemetry` on state changes.
  - Stream `intercom_message` tokens to connected clients.
  - Handle `send_intercom_prompt`, `steer_task`, and `promote_intercom_message`.
- REST endpoints:
  - `POST /api/intercom/prompt`
  - `POST /api/intercom/stt`
  - `POST /api/intercom/steer`
  - `POST /api/intercom/promote`
  - `GET /api/intercom/telemetry`

#### 6.2. Web Frontend State & Types (`web/src/types/gateway.ts`, `web/src/hooks/useEidosWS.ts`)
- Add `WorkerTelemetry` and `IntercomMessage` interfaces.
- Add WebSocket message handlers and dispatch functions in `useEidosWS.ts`.

#### 6.3. Web UI Components (`web/src/components/ChatView.tsx`)
- **Unlocked Composer**: Remove `disabled={isThinking && !parallelActions}` restriction.
- **Channel Switcher**: Add `Task | Intercom` toggle buttons above the composer.
- **Live Worker Telemetry Banner**: Collapsible progress card pinned at top of the chat view displaying current step and tool, with `[View Screen]` quick action.
- **Intercom Drawer**: Slide-up drawer on mobile screens; side-by-side split view on tablet/desktop.
- **Actions**: Add `📌 Promote` button to Intercom bubbles and `⚡ Steer Worker` quick submit.
- **Settings Modal**: Add "Speech & Intercom" tab to `ModelSettingsModal.tsx`.

---

## 4. Testing & Verification Strategy

### CRITICAL SAFETY RULE: No Back-to-Back App Boots
To strictly respect the user's rule against overloading the PC:
- **NEVER** run integration tests that boot `eidos.main`, spin up the full PyQt GUI, or invoke heavy local models in rapid succession.
- All automated tests must run in isolated pytest suites using mocks and temporary SQLite databases.

### Targeted Test Suites
1. `tests/test_speech_providers.py`:
   - Unit tests for `OpenAICompatibleTTSProvider` and `OpenAICompatibleSTTProvider` using `unittest.mock` / `requests_mock`.
   - Verify payload formatting, streaming chunk handling, and timeout recovery.
2. `tests/test_intercom_telemetry.py`:
   - Test `AgentTelemetryObserver` snapshot thread safety.
   - Test `_steering_queue` drain and prompt injection.
   - Test `Message` table `thread` column isolation in `ConversationStore`.
3. `tests/test_gateway_intercom.py`:
   - Test REST endpoints (`/api/intercom/prompt`, `/api/intercom/steer`, `/api/intercom/promote`) via `aiohttp.test_utils`.

---

## 5. Risk Matrix & Mitigations

| Risk | Impact | Probability | Mitigation Strategy |
|---|---|---|---|
| Local TTS/STT server (Kokoro-FastAPI) offline | High | Medium | Automatic silent fallback to in-process native Kokoro/Parakeet with a user-visible pill warning. |
| User chatter leaking into Track A reasoning prompt | High | Low | Enforce database-level thread separation (`thread = 'intercom'`). The ReAct prompt query strictly selects `thread = 'main'`. |
| Audio feedback / echo during hands-free voice | Medium | Medium | Mute microphone input whenever TTS playback is active; instant barge-in cancels playback on new audio capture. |
| Workstation thermal overload | Critical | Low | Offload all LLM reasoning to Cloud APIs; keep local GPU tasks strictly bounded to lightweight speech inference (<3.5GB VRAM). |
