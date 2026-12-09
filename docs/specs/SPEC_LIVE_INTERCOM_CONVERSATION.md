# Specification: Live Intercom & Pluggable Speech Architecture

**Document:** `docs/specs/SPEC_LIVE_INTERCOM_CONVERSATION.md`  
**Plan:** [`docs/plans/PLAN_LIVE_INTERCOM_CONVERSATION.md`](../plans/PLAN_LIVE_INTERCOM_CONVERSATION.md)  
**Status:** Draft / Specification  
**Primary Modules:** `eidos/voice/` (speech providers, live intercom controller), `eidos/core/loop.py` (telemetry & steering queue), `eidos/ui/` (pill, chat widget, settings dialog), `eidos/memory/conversation_store.py`  
**Related Specs:** [`SPEC_LIVE_CONVERSATION.md`](SPEC_LIVE_CONVERSATION.md), [`SPEC_CONVERSATION_RECALL.md`](SPEC_CONVERSATION_RECALL.md), [`SPEC_COMPUTE_RESOURCE_POLICY.md`](SPEC_COMPUTE_RESOURCE_POLICY.md)

---

## 1. Executive Summary

### 1.1. The Problem
In EidosBot today, executing an autonomous agent task (`AgentLoop.run_task`) locks the conversation. The UI marks the session as busy, and user input is blocked until the multi-step workflow completes. Users are forced into a "black box" waiting period. If a user has a question, wants to check what Eidos is doing, wants to brainstorm a subsequent step, or simply wants to chat or ask unrelated questions (e.g., word definitions, general knowledge), they are completely blocked.

Furthermore, speech synthesis (TTS) and speech-to-text (STT) are hard-coded to specific single-model implementations (Kokoro-82M on CPU and Parakeet on CPU), locking the system out of rapidly emerging open-source speech models and failing to leverage modern GPU acceleration.

### 1.2. The Solution
We introduce the **Live Intercom & Pluggable Speech Architecture**:
1. **Dual-Track Interaction Model**:
   - **Track A (Worker Eidos)**: Runs autonomous, multi-step ReAct agent tasks (tools, shell, browser, desktop GUI manipulation, code edits).
   - **Track B (Intercom Eidos)**: A lightweight, concurrent conversational companion. Users can chat via low-latency voice or text while Track A is working. The Intercom persona is versatile—it can answer questions about the ongoing work, brainstorm future steps, or engage in casual/general knowledge conversation.
2. **Pluggable OpenAI-Compatible Speech API (STT & TTS)**:
   - Unlocks the system from any single speech model. EidosBot can connect to any local or remote server implementing standard OpenAI endpoints (`/v1/audio/transcriptions` and `/v1/audio/speech`), such as **Kokoro-FastAPI**, **Faster-Whisper-Server**, **AllTalk**, **CosyVoice**, or **OpenedAI-Speech**.
   - Maintains built-in fallbacks (in-process Kokoro and Parakeet).
3. **Hardware & Compute Strategy (RTX 5060 Ti 16GB VRAM)**:
   - High-load reasoning models are offloaded to Cloud/API providers (Meta Muse, Chutes, OpenAI, etc.), eliminating local GPU thrashing and overheating.
   - The entire 16GB local GPU is unlocked for lightning-fast, ultra-low-latency local STT and TTS models.
4. **Context Hygiene & Steering Bridge**:
   - Strict separation between casual Intercom chat and Track A task execution prompts to prevent context pollution.
   - **Live Mid-Run Steering**: Ability to inject steering directives directly into the running worker's next step.
   - **Selective Promotion & Review**: Seamless mechanisms (voice confirmation, UI chips, or worker tools) to promote Intercom agreements into the main task workflow history.
5. **Sub-500ms Conversational Voice Pipeline**:
   - Streaming LLM token generation connected to progressive sentence chunking, parallel TTS synthesis, and gapless audio playback buffers.

---

## 2. Compute & Hardware Resource Allocation

### 2.1. Hardware Profile
- **GPU**: NVIDIA GeForce RTX 5060 Ti (16GB GDDR6/GDDR7 VRAM).
- **Workstation Stability Rule**: Heavy local LLM reasoning loads (such as running back-to-back 26B+ models locally on consumer power envelopes) risk thermal overload and application termination.

### 2.2. Workload Partitioning
```
┌────────────────────────────────────────────────────────────────────────┐
│                        COMPUTE ALLOCATION MAP                          │
├──────────────────────────────────┬─────────────────────────────────────┤
│ CLOUD / REMOTE API               │ LOCAL WORKSTATION (RTX 5060 Ti 16G) │
├──────────────────────────────────┼─────────────────────────────────────┤
│ • Track A Reasoning & Tools      │ • GPU STT (Faster-Whisper / Parakeet│
│   (Meta Muse, Chutes Kimi, etc.) │   CUDA: ~1.5 GB VRAM)               │
│ • Track B Intercom Dialogue      │ • GPU TTS (Kokoro-FastAPI / CUDA:   │
│   (Fast streaming cloud API)     │   ~400 MB to 1.5 GB VRAM)           │
│ • Episodic Reflection/Clustering │ • Desktop GUI & HUD Rendering       │
│                                  │ • Total VRAM Footprint: < 3.5 GB    │
│                                  │ • GPU Headroom: > 12 GB Free        │
└──────────────────────────────────┴─────────────────────────────────────┘
```

By delegating text token generation to cloud APIs, the workstation operates completely cool and stable, while local STT/TTS runs at peak GPU inference speeds (e.g., Kokoro generating audio at >40x real-time).

---

## 3. Pluggable Speech Architecture (STT & TTS)

### 3.1. Standardized Speech Provider Interfaces
All speech generation and transcription components conform to abstract provider classes in `eidos/voice/providers/`.

#### TTS Provider Interface (`BaseTTSProvider`)
```python
class BaseTTSProvider(ABC):
    @abstractmethod
    def synthesize(self, text: str, voice: str, speed: float) -> bytes:
        """Synthesize complete text to WAV/MP3 bytes."""
        ...

    @abstractmethod
    def synthesize_stream(self, text: str, voice: str, speed: float) -> Iterator[bytes]:
        """Stream audio chunks as synthesis proceeds."""
        ...

    @abstractmethod
    def list_voices(self) -> List[Dict[str, str]]:
        """Return available voice IDs, labels, and language codes."""
        ...
```

#### STT Provider Interface (`BaseSTTProvider`)
```python
class BaseSTTProvider(ABC):
    @abstractmethod
    def transcribe(self, audio_data: bytes | Path, language: Optional[str] = None) -> str:
        """Transcribe audio file or raw WAV bytes to text."""
        ...
```

### 3.2. Supported Backends

#### 1. OpenAI-Compatible API Providers (STT & TTS)
Connects to standard endpoints:
- `POST {base_url}/audio/speech` (TTS)
- `POST {base_url}/audio/transcriptions` (STT)

**Compatible Systems**:
- **Kokoro-FastAPI**: Ultralight, blisteringly fast GPU server for Kokoro-82M.
- **Faster-Whisper-Server / Whisper-Standalone**: Near-instant GPU speech recognition.
- **AllTalk TTS / OpenedAI-Speech / CosyVoice / XTTS-v2 servers**.
- **Official OpenAI API** (`tts-1`, `whisper-1`).

#### 2. Native Built-In Providers (Zero-Dependency Fallbacks)
- `KokoroNativeProvider`: Uses the existing embedded `speak_worker.py` (CPU or CUDA).
- `ParakeetNativeProvider`: Uses local ONNX/NeMo Parakeet model.

### 3.3. Configuration Schema
Under `voice:` in `config.yaml`:
```yaml
voice:
  enabled: true
  
  # TTS Configuration
  tts:
    backend: "openai_compatible"     # "openai_compatible" | "kokoro_native"
    base_url: "http://127.0.0.1:8880/v1"  # Kokoro-FastAPI or local TTS endpoint
    api_key: "none"
    model: "kokoro"
    voice: "bm_george"
    speed: 1.0
    device: "cuda"                   # "cuda" | "cpu" (for native backend)

  # STT Configuration
  stt:
    backend: "openai_compatible"     # "openai_compatible" | "parakeet_native"
    base_url: "http://127.0.0.1:8000/v1"  # Faster-Whisper-Server endpoint
    api_key: "none"
    model: "whisper-large-v3-turbo"
    device: "cuda"                   # "cuda" | "cpu" (for native backend)
    vad_enabled: true
    silence_threshold_ms: 600
```

---

## 4. Dual-Track Interaction Architecture

```
                                  ┌───────────────────────────┐
                                  │   Desktop UI & HUD Pill   │
                                  └─────────────┬─────────────┘
                                                │
                     ┌──────────────────────────┴──────────────────────────┐
                     ▼                                                     ▼
     ┌───────────────────────────────┐                     ┌───────────────────────────────┐
     │   TRACK A: WORKER EIDOS       │                     │   TRACK B: INTERCOM EIDOS     │
     ├───────────────────────────────┤                     ├───────────────────────────────┤
     │ • ReAct Task Loop             │                     │ • Low-Latency Conversational  │
     │ • Autonomous Tools            │◀───[Steering]───────│ • Companion & Brainstorming   │
     │   (Shell, Browser, Screen)    │                     │ • General Q&A (Words, Ideas)  │
     │ • Task Trajectory & Memory    │───[Telemetry]──────▶│ • Live Progress Explainer     │
     └───────────────────────────────┘                     └───────────────────────────────┘
                     │                                                     │
                     ▼                                                     ▼
     ┌───────────────────────────────┐                     ┌───────────────────────────────┐
     │ Main Workflow Thread          │                     │ Intercom Conversation Thread  │
     │ (SQLite: isMainThread=1)      │                     │ (SQLite: isMainThread=0)      │
     └───────────────────────────────┘                     └───────────────────────────────┘
```

### 4.1. Track A: Autonomous Worker Eidos
- Executes the user's primary desktop or coding goal.
- Retains full tool access (GUI clicks, bash execution, browser automation, file edits).
- Emits real-time state changes to the **Agent Telemetry Bus**.
- Checks the **Mid-Run Steering Queue** before each reasoning step.

### 4.2. Track B: Intercom Eidos
- **Persona & Scope**:
  - **Not merely a status reporter**: Acts as a versatile, intelligent peer.
  - **General Discussion**: Fully capable of brainstorming, answering vocabulary/etymology questions, exploring conceptual ideas, or casual conversation.
  - **Situational Awareness**: Injected with current Track A telemetry so it can immediately answer queries like *"What are you working on right now?"*, *"Why did that step fail?"*, or *"How much is left?"*.
- **Tool Restrictions**:
  - Intercom Eidos has **read-only** perception of the system state.
  - It **cannot** click the mouse, type into active windows, or run destructive shell commands on its own.
  - It communicates with Track A solely through explicit steering directives and promotion bridges.

---

## 5. Telemetry & Live Steering Bus

### 5.1. Agent Telemetry Observer (`AgentTelemetryObserver`)
Track A pushes status snapshots to an in-memory, thread-safe telemetry store at every step:
```python
@dataclass
class WorkerTelemetrySnapshot:
    task_id: str
    goal: str
    step_number: int
    step_ceiling: int
    active_tool: Optional[str]
    active_tool_args: Optional[Dict[str, Any]]
    latest_thought: str
    last_action_result: Optional[str]
    elapsed_seconds: float
    is_stalled: bool
    status_label: str  # e.g., "Editing app.py", "Running tests in shell"
```

When an Intercom turn begins, this snapshot is formatted into a concise `<worker_status>` system block:
```markdown
<worker_telemetry>
Active Goal: "Refactor settings dialog to support OpenAI speech endpoints"
Current Step: 5/30
Status: Executing bash command `pytest tests/test_voice.py`
Latest Thought: "The previous assertion failed on timeout; verifying with 5s wait."
Elapsed: 42s
</worker_telemetry>
```
If the user asks *"What's happening?"*, Intercom draws on this block. If the user asks *"What does the word defenestration mean?"*, Intercom answers the question directly without forcing an awkward pivot to the worker's status.

### 5.2. Live Mid-Run Steering Queue
If the user decides to guide or alter the running task (*"Actually, make sure you don't delete the old config file, just rename it"*), Intercom can steer the worker mid-flight.

1. **Queueing**: The directive is placed onto `AgentLoop._steering_queue`.
2. **Step Injection**: In `AgentLoop._run_task_body()`, before invoking the reasoning model for the next step:
   ```python
   steering_notes = self._drain_steering_queue()
   if steering_notes:
       step_prompt += "\n\n[USER MID-RUN STEERING DIRECTIVE]:\n" + "\n".join(steering_notes)
   ```
3. **Execution**: The worker incorporates the instruction into its immediate next action without aborting the task.

---

## 6. Context Hygiene & Selective Promotion

### 6.1. Thread Isolation
- Intercom conversations are stored in SQLite with `isMainThread = 0` and `thread = 'intercom'`.
- Casual chatter (brainstorming, banter, vocabulary queries) is **never** added to the main ReAct loop prompt. The worker's context window remains clean and focused solely on task trajectory and relevant tools.

### 6.2. Promotion & Review Bridges
When a decision made in Intercom *should* become part of the official workflow:

#### A. Voice & Natural Language Consent (Hands-Free)
1. User: *"For the new buttons, let's make sure they use purple Dracula styling."*
2. Intercom: *"Got it. Should I tell the worker to adopt purple Dracula styling for the buttons?"*
3. User: *"Yes, do that."*
4. Intercom queues a verified steering directive to Track A and logs a promotion record.

#### B. UI Promotion Action (One-Click)
- In the chat interface, Intercom message bubbles display a subtle `📌 Promote to Task` action button.
- Clicking it marks the message as promoted, injects it into the active conversation thread, and notifies the worker.

#### C. Worker Intercom Review Tool (`review_intercom_history`)
If the user finishes a task or starts a new prompt saying *"Do what we just brainstormed in chat"*, Worker Eidos has a dedicated context tool:
```json
{
  "name": "review_intercom_history",
  "description": "Retrieve the recent conversation and agreements from the Intercom sidecar channel.",
  "parameters": {
    "recent_messages_count": 10
  }
}
```
This enables the worker to read the brainstormed design directly from the Intercom log on demand.

---

## 7. Ultra-Low Latency Voice Pipeline (Sub-500ms)

To create a truly conversational back-and-forth experience, the round-trip latency from when the user finishes speaking to when the first audio sentence plays must be under **500 milliseconds**.

```
[User finishes speaking]
       │
       ▼ (100ms VAD endpointing)
[Audio to STT] ────▶ [GPU Whisper / Parakeet] ────▶ [Transcript in 150ms]
                                                           │
       ┌───────────────────────────────────────────────────┘
       ▼
[Streaming LLM API Call] ────▶ (First 8-12 tokens received in 120ms)
       │
       ▼ (Sentence Chunker flushes at first punctuation/clause)
[GPU TTS Synthesis] ────▶ [Kokoro-FastAPI on CUDA: 60ms audio gen]
       │
       ▼
[Gapless Audio Playback Buffer starts playing] ──▶ **Total Latency: ~430ms!**
       │
(Remaining tokens stream and synthesize in parallel while sentence 1 plays)
```

### 7.1. Pipeline Components
1. **Low-Latency Voice Activity Detection (VAD)**:
   - Uses Silero VAD or energy gating to endpoint speech within 250–350ms of trailing silence.
2. **Immediate GPU Transcription**:
   - Audio is dispatched via `BaseSTTProvider` (Fast-Whisper on CUDA), transcribing in ~100–150ms.
3. **Pipelined Sentence Synthesis**:
   - `SpeechStreamer` receives streaming LLM tokens.
   - At the first clause or sentence boundary (e.g., 6–10 words), it dispatches to the GPU TTS provider immediately.
   - Playback begins immediately on the first chunk while the LLM continues generating subsequent sentences.
4. **Instant Barge-In (Interruptibility)**:
   - If the user speaks while Intercom is talking, playback is cancelled instantly, clearing the queue and opening the microphone.

---

## 8. User Interface & Interaction Surfaces

### 8.1. Desktop Status Pill
- **Dual Status Indicator**:
  - Primary badge displays Worker status (e.g. `Working: Step 4/25`).
  - Secondary badge / Intercom button displays `Intercom: Ready` or `Intercom: Speaking`.
- **Intercom Mic Toggle**: A dedicated hotkey (e.g. `<ctrl>+<alt>+<i >`) or click activates Intercom voice mode.

### 8.2. Chat History Widget
- **Visual Separation**:
  - Main workflow steps and tool runs appear in the primary timeline.
  - Intercom exchanges appear in a dedicated side panel or cleanly differentiated "Intercom" collapsible thread bubbles with distinctive styling (e.g., soft accent border).
- **Promotion Chips**:
  - Intercom bubbles include the `📌 Promote to Workflow` button.
  - Injected steering directives show a subtle link: `↳ Injected into Step 6`.

### 8.3. WebApp & Mobile PWA Interface (`web/src/`)

The Remote Gateway WebApp allows users to monitor and steer Eidos from a mobile phone, tablet, or browser window while Eidos works autonomously on the desktop. The WebApp receives full first-class Intercom integration:

#### 1. Unlocked Composer & Channel Switcher
- **Never Disabled During Tasks**: Unlike the current UI where `isThinking` disables the input textarea (`disabled={isThinking && !parallelActions}`), the composer remains **active**.
- **Dual-Channel Toggle (`Task | Intercom`)**:
  - Located directly above the composer or in the mobile header.
  - When Track A is running a task: the input placeholder switches dynamically to:  
    `"Chat with Intercom (Worker is busy on Step 4)..."` or `"Type to steer worker or chat..."`.
  - An indicator badge shows the active channel with a distinct Dracula purple accent.

#### 2. Live Worker Telemetry Banner
- When Track A is active, a collapsible **Live Telemetry Banner** appears at the top of the mobile chat view:
  ```
  ┌─────────────────────────────────────────────────────────────┐
  │ ⚙️ Worker: Running tests (`pytest`)  • Step 4/25  [View Screen] │
  └─────────────────────────────────────────────────────────────┘
  ```
- Tapping `[View Screen]` allows instant preview of the desktop screenshot via `ScreenViewport`.

#### 3. Intercom Slide-Up Drawer / Split View
- **Mobile (Narrow Screen)**: Intercom can be engaged as a slide-up drawer or overlay with one tap on a floating Intercom icon, keeping the main task timeline clean, or as inline message bubbles styled with an Intercom accent border and tag.
- **Desktop / Tablet (Wide Screen)**: A dual-column split view (Main Workflow on left, Intercom Chat on right).

#### 4. Mobile Voice Intercom & Audio Keep-Alive
- **Hands-Free / Push-to-Talk**: The mobile mic button sends audio to the Intercom endpoint.
- **Background Audio Support**: Leverages the existing `useBackgroundKeepAlive` hook and continuous audio stream so users can converse with Intercom while their phone screen is locked or in their pocket.
- **Instant Interrupt**: Tapping the mic or speaking halts playback immediately.

#### 5. Mobile Promotion & Steering Controls
- **One-Tap Promotion**: Each Intercom message has a `📌 Promote to Task` action icon in its message footer.
- **Quick Steer Action**: Long-pressing or tapping the Send button dropdown allows selecting **"Send as Steering Directive"**, which immediately injects the text into Track A's next reasoning step without manual promotion.

---

### 8.4. Gateway Server API & WebSocket Protocol

To support the WebApp and remote clients, `eidos/gateway/server.py` extends the REST and WebSocket protocol:

#### WebSocket Events (Bidirectional)
| Direction | Event Name | Payload | Description |
|---|---|---|---|
| Server ➔ Client | `worker_telemetry` | `{ goal, step, total_steps, tool, thought, status }` | Live push of worker state updates to mobile clients |
| Server ➔ Client | `intercom_message` | `{ id, role, content, streaming, timestamp }` | Real-time streaming tokens and messages for Intercom |
| Server ➔ Client | `intercom_status` | `{ state: "idle" \| "thinking" \| "speaking" }` | Intercom voice/agent state |
| Client ➔ Server | `send_intercom_prompt` | `{ text, conversation_id }` | Dispatch user message to Intercom |
| Client ➔ Server | `steer_task` | `{ directive, task_id }` | Dispatch live steering directive to Worker |
| Client ➔ Server | `promote_intercom_message` | `{ message_id, conversation_id }` | Promote an Intercom message to the main workflow |

#### REST Endpoints
- `POST /api/intercom/prompt` — Send a text prompt to Intercom (returns streaming response or full completion).
- `POST /api/intercom/stt` — Upload mobile microphone audio clip for Intercom transcription and immediate response.
- `POST /api/intercom/steer` — Inject a steering directive into the active worker loop.
- `POST /api/intercom/promote` — Promote an Intercom message into the main conversation history.
- `GET /api/intercom/telemetry` — Retrieve the current snapshot of Track A telemetry.

---

### 8.5. Settings Dialog Integration (Desktop & WebApp)
A dedicated "Speech & Intercom" tab is added to both the PyQt Desktop Settings Dialog and the WebApp `ModelSettingsModal.tsx`:
- **TTS Engine Selector**: `Kokoro-FastAPI (Local GPU)`, `OpenAI-Compatible Endpoint`, `Kokoro Native (In-Process)`.
- **STT Engine Selector**: `Faster-Whisper (Local GPU)`, `OpenAI-Compatible Endpoint`, `Parakeet Native (In-Process)`.
- **Endpoint Settings**: Base URL, API Key, Model Name, and default Voice.
- **Live Diagnostics**: "Test STT" and "Test TTS" buttons to verify latency and server health directly from the UI.

---

## 9. Phased Implementation Roadmap

| Phase | Milestone | Key Deliverables |
|---|---|---|
| **Phase 1** | **Pluggable Speech Providers (STT & TTS)** | • Define `BaseTTSProvider` & `BaseSTTProvider`<br>• Implement `OpenAICompatibleTTSProvider` & `OpenAICompatibleSTTProvider`<br>• Refactor `KokoroTTS` into `KokoroNativeProvider`<br>• Update `config.yaml` and Settings dialogs with provider selection & live test |
| **Phase 2** | **Telemetry Bus & Steering Queue** | • Implement `AgentTelemetryObserver` in `eidos/core/loop.py`<br>• Add `_steering_queue` and pre-step injection logic<br>• Create `review_intercom_history` tool for Worker Eidos |
| **Phase 3** | **Intercom Conversational Agent** | • Implement `IntercomSession` in `eidos/voice/intercom.py`<br>• Dual persona system prompt (versatile companion + telemetry awareness)<br>• Token streaming and context management |
| **Phase 4** | **Sub-500ms Streaming Voice Pipeline** | • Wire VAD and streaming tokens directly into `SpeechStreamer`<br>• Pipelined early-clause synthesis on GPU TTS<br>• Barge-in audio cutoff and mobile background keep-alive |
| **Phase 5** | **Desktop UI & Status Pill** | • Desktop Pill dual-state indicators (Worker + Intercom)<br>• Chat UI Intercom bubble styling & `📌 Promote` action<br>• Push-to-talk hotkey toggle for Intercom |
| **Phase 6** | **WebApp & Mobile Gateway Integration** | • Unlock composer during active tasks (`Task \| Intercom` toggle)<br>• Live Telemetry Banner and mobile drawer/split view<br>• WebSocket telemetry push & mobile audio Intercom streaming<br>• `📌 Promote` and `⚡ Steer` buttons on mobile |

---

## 10. Safety, Hardware Guardrails, and Fallbacks

1. **VRAM Protection**: Because reasoning runs via Cloud API, local VRAM usage stays strictly capped under 3.5GB for speech tasks, well below the 16GB ceiling of the RTX 5060 Ti.
2. **Connection Resilience**: If the OpenAI-compatible speech endpoint (e.g. Kokoro-FastAPI) is unreachable, the system automatically falls back to in-process native Kokoro/Parakeet and logs a helpful warning.
3. **Execution Safety**: Intercom Eidos is strictly sandboxed from direct tool execution; it can only request Track A to adjust course through the audited steering queue.
