# EidosBot Episodic Memory Architecture Specifications

This directory contains the detailed engineering specifications for completing the full **Episodic Memory & Experiential Learning System** for EidosBot.

---

## Specification Index

| Document | Title | Component Target | Core Focus |
|---|---|---|---|
| [`SPEC_EPISODIC_REFLECTOR.md`](SPEC_EPISODIC_REFLECTOR.md) ([Plan](PLAN_EPISODIC_REFLECTOR.md)) | **Autonomous Post-Task Reflector & Critic** | `eidos/memory/reflector.py` | Asynchronous evaluation pass to extract nuanced lessons, detect hallucinated successes, and calibrate critic scores. |
| [`SPEC_EPISODIC_ENTITY_GRAPH.md`](SPEC_EPISODIC_ENTITY_GRAPH.md) ([Plan](PLAN_EPISODIC_ENTITY_GRAPH.md)) | **Entity Linking & Relational Knowledge Graph** | `eidos/memory/graph_store.py`, `eidos/memory/entity_extractor.py` | Deterministic entity extraction (paths, binaries, projects, devices) and embedded SQLite graph linking for hybrid Graph-Augmented Retrieval. |
| [`SPEC_EPISODIC_CONSOLIDATION.md`](SPEC_EPISODIC_CONSOLIDATION.md) ([Plan](../plans/PLAN_EPISODIC_CONSOLIDATION.md)) | **Sleep-Time Consolidation, Generalization & Pruning** | `eidos/memory/consolidator.py` | Off-peak clustering of repetitive tasks into canonical golden recipes, deduplication, and habit promotion to Tier B profile rules and skills. |
| [`SPEC_EPISODIC_DYNAMIC_SCOPING.md`](SPEC_EPISODIC_DYNAMIC_SCOPING.md) ([Plan](../plans/PLAN_EPISODIC_DYNAMIC_SCOPING.md)) | **Dynamic Task Scoping & Multi-Source Fusion** | `eidos/memory/scope_resolver.py` | Environmental context awareness (project boundaries, active skill, window class) and calibrated re-ranking across episodic, note, and chat stores. |

---

## Architectural Alignment with Cognitive Model

These 4 modules systematically complete the four cognitive capabilities required for true lifelong experiential learning:

1. **Perception & Critique (`Reflector`):** Converting raw experience into distilled wisdom and calibrated performance metrics.
2. **Associative Structure (`Entity Graph`):** Linking episodes to real-world objects, system tools, and workspace projects.
3. **Abstraction & Long-Term Consolidation (`Consolidator`):** Compacting memory during idle periods to prevent vector bloat and promote recurring patterns to instinctual procedural habits.
4. **Situated Relevance (`Dynamic Scoping`):** Filtering and boosting memories based on the agent's immediate physical and digital surroundings.

**Old system (item 4).** Surroundings mean the git project, working directory, skill, and window.

**Updated job concept.** Surroundings also mean the primary project job and any attached integration. Vector hits from another job are dropped. A shared entity may still surface that other job's episode. The other job's files and tools stay unloaded. See [PROJECT_JOBS.md](../PROJECT_JOBS.md) section 13.

**Updated job concept (groups).** The integration in scope may be inherited from the group folder above the leaf job. See [PROJECT_JOBS.md](../PROJECT_JOBS.md) section 14.

---

## Other specifications

| Document | Title | Component Target | Core Focus |
|---|---|---|---|
| [`SPEC_LIVE_CONVERSATION.md`](SPEC_LIVE_CONVERSATION.md) | **Live Conversation (Hands-Free Voice)** | `eidos/voice/live_conversation.py`, desktop pill, web chat | Hands-free turns on the existing Parakeet and Kokoro path, shared by the desktop app and the web app, with the first sentence spoken while the task is still running. |
| [`SPEC_LIVE_INTERCOM_CONVERSATION.md`](SPEC_LIVE_INTERCOM_CONVERSATION.md) ([Plan](../plans/PLAN_LIVE_INTERCOM_CONVERSATION.md)) | **Live Intercom & Pluggable Speech Architecture** | `eidos/voice/`, `eidos/core/loop.py`, `eidos/ui/` | Concurrent conversational companion (Intercom) during active workflow tasks, pluggable OpenAI-compatible STT/TTS backends, GPU speech acceleration, live mid-run steering, and context promotion. |
| [`SPEC_SUBAGENTS.md`](SPEC_SUBAGENTS.md) | **Subagents** | `eidos/subagents/`, agent loop, settings | Background workers Eidos summons on the cloud. Same harness and tools, a fresh prompt per run, their own history, and the foreground chat left free. |
| [`SPEC_CONVERSATION_RECALL.md`](SPEC_CONVERSATION_RECALL.md) ([Plan](../plans/PLAN_CONVERSATION_RECALL.md)) | **Conversation Recall** | `eidos/memory/conversation_store.py`, `eidos/core/loop.py` | A short verbatim chat tail plus scoped retrieval of older turns, so a new or cleared conversation can still surface relevant past exchanges. |
| [`SPEC_SUB_JOBS.md`](SPEC_SUB_JOBS.md) ([Plan](../plans/PLAN_SUB_JOBS.md)) | **Sub-Jobs & Parent-Job Inheritance** | `eidos/jobs/`, `eidos/memory/`, `eidos/core/loop.py` | 1-level parent-job inheritance (`job.yaml` + `notes/*.md`), inherited skills/constraints/docs, and dual-key (`job_id` + `child_job_id`) episodic recall across a job family. |
| [`SPEC_MCP_TOOL_RAG.md`](SPEC_MCP_TOOL_RAG.md) ([Plan](../plans/PLAN_MCP_TOOL_RAG.md)) | **Lazy MCP Tool Caching, Vector RAG & Dynamic Schema Unlocking** | `eidos/integrations/`, `eidos/core/tool_registry.py`, `eidos/core/loop.py` | Persistent disk cache for `tools/list` (lazy server spawning), `sqlite-vec` tool RAG index, zero-hop pre-retrieval, and `search_mcp_tools` dynamic schema unlocking. |
