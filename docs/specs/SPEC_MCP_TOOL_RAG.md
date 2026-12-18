# Specification: Lazy MCP Tool Caching, Vector RAG & Dynamic Schema Unlocking

**Document:** `docs/specs/SPEC_MCP_TOOL_RAG.md`  
**Plan:** [`docs/plans/PLAN_MCP_TOOL_RAG.md`](../plans/PLAN_MCP_TOOL_RAG.md)  
**Status:** Implemented  
**Related Systems:** [`docs/PROJECT_JOBS.md`](../PROJECT_JOBS.md) (Section 13), [`docs/EPISODIC_MEMORY.md`](../EPISODIC_MEMORY.md), [`docs/specs/SPEC_SUBAGENTS.md`](SPEC_SUBAGENTS.md), `eidos/integrations/mcp_client.py`, `eidos/core/tool_registry.py`, `eidos/core/loop.py`

---

## 1. Executive Summary & Problem Statement

### 1.1. Current Limitations
EidosBot's current MCP integration (`MCPClientManager` + `AgentLoop`, `PROJECT_JOBS.md` Section 13.2) has three structural bottlenecks as the number of attached MCP servers and tools grows:

1. **In-Memory-Only Tool Cache (No True Lazy Loading):** `MCPClientManager._tool_cache` and `_annotation_cache` are process-local dicts. After every restart, calling `list_tools()` or `focus_integration()` must immediately spawn the stdio subprocess or hit the remote HTTP endpoint just to discover tool names, descriptions, and Gatekeeper safety annotations.
2. **Prompt Bloat Above 20 Tools:** When a server publishes more than `MAX_DIRECT_TOOLS_THRESHOLD` (`20`) tools, `_assemble_system_prompt()` dumps **every** tool's name and description into the system prompt as `catalog_text` on every LLM hop. A server with 80–150 tools consumes thousands of prompt tokens per turn even when only 1–3 tools are relevant.
3. **Missing `inputSchema` Under `call_mcp_tool`:** When over 20 tools, `_assemble_active_tools()` omits individual `mcp__<server>__<tool>` schemas and only provides `call_mcp_tool(server, tool, arguments)`. Because `catalog_text` only contains descriptions (not JSON parameter schemas), the model must guess argument names and types unless a skill documents them.

### 1.2. Why Episodic Memory Does Not Solve This
`EpisodicStore` (`eidos/memory/episodic_store.py`) already uses `sqlite-vec` + `OllamaEmbeddingClient` (`nomic-embed-text:latest`), and tags episodes with `integration` and `key_actions`. However, episodic memory stores **past task trajectories and lessons**, not tool definitions or `inputSchema` parameter contracts. Novel tool calls or exact parameter shapes cannot be reliably reconstructed from past episodes.

### 1.3. Proposed Solution
Introduce a three-part upgrade that reuses EidosBot's existing `sqlite-vec` + `OllamaEmbeddingClient` stack and `load_skill`-style dynamic tool unlocking:

1. **Persistent Disk Cache (`~/.eidos/cache/mcp_tools/<server>.json`):** Persist `tools/list` results and safety annotations to disk with config-hash invalidation and configurable TTL. EidosBot can inspect tool metadata, run Gatekeeper annotation checks, and index tools **without spawning stdio servers or calling remote endpoints** until `call_tool()` is actually invoked.
2. **MCP Tool RAG Index (`~/.eidos/cache/mcp_tools.db`):** A dedicated `MCPToolIndex` backed by `sqlite-vec` (with numpy cosine + keyword fallback) that embeds each tool's server, name, description, and parameter names. Re-indexes incrementally only when a server's `tools/list` payload hash changes.
3. **Name Catalog + Learned Schema Unlocking:**
   - **Small servers (`<= 20` tools, configurable):** Continue injecting schemas directly as `mcp__<server>__<tool>` for zero-overhead turns.
   - **Large servers (`> 20` tools):** Always inject a cheap name catalog (tool name, one-line description, parameter names). Full JSON schemas stay off the tool list until they are unlocked.
     - **Learned schemas:** `mcp_tool_usage` in `mcp_tools.db` records successful and failed calls. The next turn preloads full schemas for the tools that have succeeded on that server (most-used first, up to 6). Discovery then shrinks to 2 extra semantic matches. A server with no successful calls yet still preloads the top-K (default 6) semantic matches so the first session can function.
     - **Immediate calls:** Any catalog name can be invoked on the current step with `call_mcp_tool(server, tool, arguments)` using the parameter names in the catalog.
     - **On-demand unlock:** `search_mcp_tools(query, server=None, top_k=8)` unlocks schemas by intent. `list_mcp_tools(server=None, unlock=[...])` returns the full name list and unlocks the named schemas for the next hop.

---

## 2. Architectural Mandates

> **1. True Lazy Process Spawning:**  
> `list_tools()`, `get_scoped_tool_schemas()`, `get_tool_annotation()`, and `search_mcp_tools()` must read from the persistent disk cache / SQLite index when valid. An MCP server subprocess or HTTP session must **only** be spawned/connected when:
> - No valid disk cache exists yet (first discovery),
> - `refresh=True` is explicitly requested (e.g., `add_mcp_server` or manual refresh), or
> - `call_tool()` is actually executed.
>
> **2. Separate Tool Index from Episodic Memory:**  
> Tool schemas live in `~/.eidos/cache/mcp_tools.db`, **not** in `episodic.db`. Tool definitions are deterministic semantic catalogs, whereas `episodic.db` stores autobiographical task trajectories.
>
> **3. Full Schema Fidelity on Unlock:**  
> When a tool is preloaded from usage, pre-retrieved, or returned by `search_mcp_tools` / `list_mcp_tools(..., unlock=...)`, EidosBot receives its full `mcp__<server>__<tool>` OpenAI function schema (including `parameters` / `inputSchema`) in `_assemble_active_tools()`. The name catalog never substitutes for that schema.
>
> **4. Turn-Scoped Unlocking (No Permanent Bloat):**  
> `AgentLoop._unlocked_mcp_tools` is scoped to the current task/turn (cleared when `run_task` starts/ends or on `close_job`). `focus_integration` clears that turn's semantic unlocks and reseeds schemas from `mcp_tool_usage`. The name catalog is rebuilt from the disk cache every step, so the full list stays visible without pinning every schema into the tool payload.
>
> **5. Gatekeeper & Subagent Parity:**  
> Every unlocked `mcp__<server>__<tool>` and `call_mcp_tool` invocation continues passing through `Gatekeeper` using cached `annotations` (`readOnlyHint`, `destructiveHint`). Subagents (`SPEC_SUBAGENTS.md`) inherit the same `MCPToolIndex` / disk cache when attaching `mcp_servers`.

---

## 3. Data & Storage Design

### 3.1. Persistent Disk Cache (`~/.eidos/cache/mcp_tools/<server>.json`)
Each server has a JSON cache file containing:
```json
{
  "server": "github",
  "config_hash": "sha256:...",
  "tools_hash": "sha256:...",
  "fetched_at": 1765720800.0,
  "ttl_seconds": 86400,
  "tools": [
    {
      "name": "create_pull_request",
      "description": "Create a new pull request...",
      "inputSchema": { "type": "object", "properties": { ... } },
      "annotations": { "readOnlyHint": false, "destructiveHint": false }
    }
  ]
}
```
- **`config_hash`:** SHA-256 of the materialized `MCPServerConfig` (command, args, url, env keys, cwd). If the server config changes, the cache is invalidated immediately.
- **`tools_hash`:** SHA-256 of the canonicalized `tools` array. Used to skip re-embedding in `MCPToolIndex` when a refresh returns identical tools.
- **`ttl_seconds`:** Default `86400` (24 hours), configurable. Expired caches still allow graceful fallback if the server is temporarily offline, while triggering a background or lazy refresh on next live use.

### 3.2. Vector Tool Index (`~/.eidos/cache/mcp_tools.db`)
Managed by `MCPToolIndex` (`eidos/integrations/mcp_tool_index.py`), mirroring `EpisodicStore`'s SQLite + `sqlite-vec` + numpy fallback pattern:
- **`mcp_servers_meta` table:** `(server_name TEXT PRIMARY KEY, tools_hash TEXT, tool_count INTEGER, updated_at REAL)`
- **`mcp_tools` table:** `(tool_key TEXT PRIMARY KEY, server_name TEXT, tool_name TEXT, description TEXT, input_schema_json TEXT, annotations_json TEXT, embedding_text TEXT, embedding_blob BLOB)`
- **`mcp_tool_usage` table:** `(tool_key TEXT PRIMARY KEY, server_name TEXT, tool_name TEXT, success_count INTEGER, failure_count INTEGER, last_success_at REAL, last_goal TEXT)` — autobiographical, like episodic memory, but only for which tools actually worked. It is not a copy of the tool schema.
  - `tool_key` format: `mcp__<server_name>__<tool_name>`
  - `embedding_text` format: `"{server_name} {tool_name}: {description} (parameters: {param_names})"`
- **`vec_mcp_tools` virtual table (`vec0` when `sqlite-vec` is loaded):** `(tool_key TEXT PRIMARY KEY, embedding FLOAT[768] distance_metric=cosine)`

### 3.3. Hybrid Retrieval Scoring
`MCPToolIndex.search(query, servers=None, top_k=8)` combines:
1. **Vector cosine similarity** (via `sqlite-vec` or numpy dot product over `embedding_blob` using `OllamaEmbeddingClient`), and
2. **Lightweight lexical/keyword boost** (exact or substring match on `tool_name` / `description` / parameter names), ensuring exact tool names (e.g., `list_issues`, `send_email`) always rank at the top even if the embedding client falls back to dummy embeddings.

---

## 4. Runtime Flow in `AgentLoop`

1. **Attachment (`focus_job` / `focus_integration`):**
   - Resolves active integrations (`active_ints`).
   - Calls `mcp_client.ensure_indexed(server_name)` which reads the disk cache (or fetches `tools/list` once if uncached) and syncs `MCPToolIndex` if `tools_hash` changed. No subprocess stays running unless a tool is called.
2. **Pre-Turn Schema Selection (`run_task`):**
   - For any attached server with `> MAX_DIRECT_TOOLS_THRESHOLD` (`20`) tools, `_assemble_system_prompt()` injects the full name catalog (name, one-line description, parameter names) and keeps `search_mcp_tools`, `list_mcp_tools`, and `call_mcp_tool` available.
   - Seed `self._unlocked_mcp_tools` with schemas for tools that have `success_count > 0` on those servers (up to 6, ranked by success count and recency).
   - If any learned tools were loaded, add only the top 2 semantic matches for the user goal. If none have been used successfully yet, add the top 6 semantic matches instead.
3. **Mid-Task Discovery:**
   - `search_mcp_tools(query: str, server: Optional[str] = None, top_k: int = 8)` returns matching tool names, descriptions, and parameter summaries and appends their full schemas to `self._unlocked_mcp_tools`.
   - `list_mcp_tools(server: Optional[str] = None, unlock: Optional[List[str]] = None)` returns the full name list. Names passed in `unlock` get their full schemas loaded for the next hop.
   - A successful `mcp__<server>__<tool>` or `call_mcp_tool` call increments `mcp_tool_usage`. The next turn preloads that schema. Failures increment `failure_count` and do not earn a preload. Re-indexing drops usage only for tool names that disappeared.
4. **Execution (`mcp__<server>__<tool>` or `call_mcp_tool`):**
   - `Gatekeeper` evaluates `annotations` from disk/memory cache.
   - `MCPClientManager.call_tool()` lazily connects the `StdioMCPSession` or `HttpSseMCPSession` if not already connected, executes `tools/call`, and returns the result.

---

## 5. Host-Managed Cache Freshness & Self-Healing Updates

Because the host app (`MCPClientManager` + `AgentLoop`) owns the disk cache and `MCPToolIndex` outside the LLM's context, EidosBot stays up to date with changing MCP servers automatically without needing to dump raw tool lists into the prompt:

1. **Server-Sent `notifications/tools/list_changed`:**
   - `StdioMCPSession._read_stdout_loop()` (`eidos/integrations/mcp_client.py`) inspects incoming JSON-RPC notifications (messages without an `id`). When `method == "notifications/tools/list_changed"`, it schedules `list_tools(server_name, refresh=True)` on `EidosMCPClientThread`, updating the disk cache and re-syncing `MCPToolIndex` if `tools_hash` changed.
2. **Error-Triggered Auto-Refresh (Self-Healing Safety Net):**
   - In `AgentLoop._execute_tool()` (`eidos/core/loop.py`), if `call_tool()` returns an error indicating an unknown/missing tool or invalid/missing parameters (`isError: True`), the host immediately calls `list_tools(server_name, refresh=True)`, re-syncs `MCPToolIndex`, and refreshes any matching entries in `self._unlocked_mcp_tools` before returning the error + updated schema to the model for a clean retry on the next hop.
3. **Non-Blocking Background TTL Refresh:**
   - When `MCPDiskCache.load()` returns an expired entry (`now - fetched_at >= ttl_seconds`), the host can still serve the cached tools immediately for zero-latency startup while scheduling a background `list_tools(server_name, refresh=True)` on `EidosMCPClientThread`. Re-embedding in `MCPToolIndex` is skipped unless `tools_hash` actually changed.
4. **Config-Change & Explicit Refresh:**
   - `add_mcp_server`, `remove_mcp_server`, and `close_server` invalidate or clear stale cache/index entries via `config_hash` mismatch or explicit deletion, and `search_mcp_tools(..., refresh: bool = False)` exposes an optional manual refresh flag.
