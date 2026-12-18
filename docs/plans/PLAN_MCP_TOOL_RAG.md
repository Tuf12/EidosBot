# Implementation Plan: Lazy MCP Tool Caching, Vector RAG & Dynamic Schema Unlocking

**Specification:** [`docs/specs/SPEC_MCP_TOOL_RAG.md`](../specs/SPEC_MCP_TOOL_RAG.md)  
**Related Systems:** [`docs/PROJECT_JOBS.md`](../PROJECT_JOBS.md), [`docs/EPISODIC_MEMORY.md`](../EPISODIC_MEMORY.md), [`docs/specs/SPEC_SUBAGENTS.md`](../specs/SPEC_SUBAGENTS.md)  
**Target Modules:** `eidos/integrations/mcp_cache.py`, `eidos/integrations/mcp_tool_index.py`, `eidos/integrations/mcp_client.py`, `eidos/core/tool_registry.py`, `eidos/core/loop.py`, `eidos/subagents/`  
**Status:** Implemented  
**Estimated Complexity:** Medium (Disk cache, `sqlite-vec` tool index, `search_mcp_tools` tool, and `AgentLoop` dynamic schema unlocking)

---

## 1. Objectives & Architectural Guardrails

### Primary Goal
Eliminate eager MCP server spawning on restart and remove large `catalog_text` prompt dumps by adding:
1. A persistent disk cache (`~/.eidos/cache/mcp_tools/<server>.json`) for `tools/list` and safety annotations,
2. A local `sqlite-vec` + `OllamaEmbeddingClient` tool index (`~/.eidos/cache/mcp_tools.db`), and
3. Zero-hop pre-retrieval + `search_mcp_tools` with turn-scoped dynamic schema unlocking in `AgentLoop`.

### Non-Negotiable Guardrails
1. **True Lazy Spawning:** `MCPClientManager` must serve `list_tools()`, `get_scoped_tool_schemas()`, and `get_tool_annotation()` from disk cache whenever valid (matching `config_hash` and within TTL), without starting stdio subprocesses or opening HTTP sessions until `call_tool()` or `refresh=True`.
2. **Graceful Offline / No-Ollama Fallback:** `MCPToolIndex` must work identically when `sqlite-vec` is absent (numpy cosine fallback) or when Ollama is offline (keyword/BM25-style lexical fallback), matching `EpisodicStore` reliability.
3. **Keep `episodic.db` Clean:** Tool schemas and embeddings live in `~/.eidos/cache/mcp_tools.db`, never mixed into `episodic.db`.
4. **Backward Compatibility:** Servers with `<= 20` tools (`MAX_DIRECT_TOOLS_THRESHOLD`) continue injecting all `mcp__<server>__<tool>` schemas directly. `call_mcp_tool` remains registered as a fallback for large servers.
5. **PC Resource Protection (User Rule Compliance):** All verification must use isolated, lightweight `pytest` unit tests with mock MCP servers/configs and temporary directories. **Never run full-app integration tests back-to-back** that boot the desktop/gateway processes and overload the PC.

---

## 2. File Modification Inventory

| File | Change Type | Responsibility |
| :--- | :--- | :--- |
| `eidos/integrations/mcp_cache.py` | **New File** | `MCPDiskCache` reading/writing `~/.eidos/cache/mcp_tools/<server>.json` with `config_hash`, `tools_hash`, TTL, and invalidation helpers. |
| `eidos/integrations/mcp_tool_index.py` | **New File** | `MCPToolIndex` (`sqlite-vec` + `OllamaEmbeddingClient` + lexical boost) for incremental indexing (`sync_server`) and semantic+keyword tool search (`search`). |
| `eidos/integrations/mcp_client.py` | Modification | Wire `MCPDiskCache` and `MCPToolIndex` into `MCPClientManager`; support lazy cache reads in `list_tools()`, `get_tool_annotation()`, and `get_scoped_tool_schemas()`; add `search_tools()`, background TTL refresh, `notifications/tools/list_changed` handling, and cache invalidation on `close_server()` / config changes. |
| `eidos/core/tool_registry.py` | Modification | Add `search_mcp_tools` to `SPECIALIZED_TOOLS` (alongside `call_mcp_tool`). |
| `eidos/core/loop.py` | Modification | Track turn-scoped `self._unlocked_mcp_tools`; pre-retrieve top-K tools for large servers in `run_task()`; replace full `catalog_text` dump in `_assemble_system_prompt()` with concise indexed summary; inject unlocked schemas in `_assemble_active_tools()`; implement `search_mcp_tools` handler; add error-triggered auto-refresh on `call_tool()` unknown-tool/schema errors; invalidate cache on `add_mcp_server`/`remove_mcp_server`. |
| `eidos/subagents/runner.py` (or subagent harness) | Modification | Use the same `MCPClientManager` disk cache + pre-retrieval/unlocked tools when `mcp_servers` are attached to a subagent. |
| `tests/test_mcp_tool_rag.py` | **New File** | Isolated unit tests for disk cache hit/miss/invalidation, `MCPToolIndex` incremental sync & hybrid search, `search_mcp_tools` dynamic unlocking, and Gatekeeper annotation lookup without spawning subprocesses. |

---

## 3. Detailed Phase-by-Phase Implementation Plan

### Phase 1: Persistent Disk Cache (`eidos/integrations/mcp_cache.py`)
1. Implement `MCPDiskCache(cache_dir: Path | str = "~/.eidos/cache/mcp_tools")`:
   - `compute_config_hash(cfg: MCPServerConfig) -> str`: deterministic SHA-256 over `transport`, `command`, `args`, `url`, `cwd`, `env_from`, `headers_from`, and sorted `env`/`headers` keys.
   - `compute_tools_hash(tools: List[Dict[str, Any]]) -> str`: deterministic SHA-256 over canonical JSON of `tools`.
   - `load(server_name: str, config_hash: str, allow_expired: bool = False) -> Optional[CachedServerTools]`: returns cached tools + annotations if file exists, `config_hash` matches, and `now - fetched_at < ttl_seconds`.
   - `save(server_name: str, config_hash: str, tools: List[Dict[str, Any]], ttl_seconds: int = 86400) -> str`: atomic temp-file write returning `tools_hash`.
   - `invalidate(server_name: str) -> None`: removes `<server>.json`.

### Phase 2: Vector & Keyword Tool Index (`eidos/integrations/mcp_tool_index.py`)
1. Implement `MCPToolIndex(db_path: Path | str = "~/.eidos/cache/mcp_tools.db", embedding_client: Optional[OllamaEmbeddingClient] = None)`:
   - Initialize SQLite tables (`mcp_servers_meta`, `mcp_tools`, and `vec_mcp_tools` if `sqlite-vec` is available).
   - `sync_server(server_name: str, tools: List[Dict[str, Any]], tools_hash: str) -> bool`:
     - Check `mcp_servers_meta`; if `tools_hash` matches, return `False` (no-op).
     - Otherwise delete stale rows for `server_name`, build `embedding_text` (`"{server} {name}: {desc} (params: {props})"`), batch-embed via `OllamaEmbeddingClient` (with fallback if Ollama is unavailable), and upsert into `mcp_tools` + `vec_mcp_tools`.
   - `remove_server(server_name: str) -> None`: remove all indexed tools for `server_name`.
   - `search(query: str, servers: Optional[List[str]] = None, top_k: int = 8) -> List[IndexedMCPTool]`:
     - Compute cosine similarity (via `vec_mcp_tools` or numpy fallback) + lexical match score on tool name, description, and parameter names.
     - Return top-K `IndexedMCPTool` records (including `tool_key`, `server_name`, `tool_name`, `description`, `input_schema`, `annotations`, `score`).

### Phase 3: `MCPClientManager` Integration (`eidos/integrations/mcp_client.py`)
1. Add `disk_cache: MCPDiskCache` and `tool_index: MCPToolIndex` to `MCPClientManager.__init__`.
2. Update `list_tools(server_name, refresh=False)`:
   - Check in-memory `_tool_cache` first.
   - If not in memory and `not refresh`, check `disk_cache.load(server_name, config_hash)`. On hit, populate `_tool_cache`, `_annotation_cache`, and `tool_index.sync_server(...)` **without** calling `_get_or_create_session()` or spawning any process.
   - On miss or `refresh=True`, connect session, call `tools/list`, save to `disk_cache`, and sync `tool_index`.
3. Add `search_tools(query: str, servers: Optional[List[str]] = None, top_k: int = 8) -> List[Dict[str, Any]]` returning OpenAI-formatted function schemas + summaries for matched tools.
4. Update `get_scoped_tool_schemas(server_name)` so large servers (`> MAX_DIRECT_TOOLS_THRESHOLD`) return a concise 2-line indexed status string instead of dumping all `N` tool descriptions.
5. Handle server-sent `notifications/tools/list_changed` in `StdioMCPSession._read_stdout_loop()` and schedule non-blocking background TTL refreshes on `EidosMCPClientThread` when an expired cache entry is served.

### Phase 4: `ToolRegistry`, `AgentLoop` & Subagent Wiring (`eidos/core/tool_registry.py`, `eidos/core/loop.py`)
1. Add `search_mcp_tools` schema to `ToolRegistry.SPECIALIZED_TOOLS`:
   - Parameters: `query` (required string), `server` (optional string), `top_k` (optional integer, default 8).
2. In `AgentLoop`:
   - Add `self._unlocked_mcp_tools: Dict[str, Dict[str, Any]] = {}` (keyed by `mcp__<server>__<tool>`), cleared at the start/end of `run_task()`, in `close_job`, and when `active_integration_focus` changes.
   - At task start in `run_task()`, for any active integration server with `> 20` tools, run `mcp_client.search_tools(goal, servers=large_servers, top_k=6)` and pre-populate `self._unlocked_mcp_tools`.
   - In `_assemble_active_tools()`:
     - For large servers, unlock `search_mcp_tools` and `call_mcp_tool` in `req_tools`, and append `self._unlocked_mcp_tools.values()` to `base_or_scoped`.
   - In `_execute_tool()` for `search_mcp_tools`:
     - Query `mcp_client.search_tools(...)` scoped to active integrations (or specified `server`), add returned schemas to `self._unlocked_mcp_tools`, and return a compact summary of the newly unlocked tools.
   - In `_execute_tool()` for `mcp__*` / `call_mcp_tool`:
     - If `call_tool()` returns an unknown-tool or invalid-parameters error, automatically trigger `mcp_client.list_tools(server_name, refresh=True)`, refresh any matching entries in `self._unlocked_mcp_tools`, and return the updated schema/error so the model can retry on the next hop.
   - In `add_mcp_server` / `remove_mcp_server`: invalidate `mcp_client.disk_cache` and `mcp_client.tool_index` for that server.

---

## 4. Verification Plan (Lightweight & Isolated)

Run isolated `pytest` tests (`pytest tests/test_mcp_tool_rag.py -v`) covering:
1. **Disk Cache Hit Without Process Spawn:** Save cache for a mock server config, instantiate a fresh `MCPClientManager`, call `list_tools()` and `get_tool_annotation()`, and assert `StdioMCPSession.connect` is **never** called.
2. **Config Hash Invalidation:** Mutate server `args` or `url` and verify `disk_cache.load()` misses and triggers refresh.
3. **Incremental `MCPToolIndex` Sync & Hybrid Search:** Index 40+ mock tools (e.g., GitHub + Gmail), verify unchanged `tools_hash` skips re-embedding, and verify `search("create pull request")` returns `mcp__github__create_pull_request` with its full `inputSchema` (even with dummy embeddings).
4. **Dynamic Schema Unlocking in `AgentLoop`:** Verify `_assemble_active_tools()` omits the 40-tool dump, pre-loads top-K on task start, and unlocks additional schemas after `search_mcp_tools` runs.
5. **Gatekeeper Compatibility:** Verify `get_tool_annotation()` returns `readOnlyHint` / `destructiveHint` from disk cache for unlocked tools.
6. **Self-Healing Cache Refresh:** Verify `notifications/tools/list_changed` and an unknown-tool/invalid-params `call_tool()` error both trigger `list_tools(..., refresh=True)` and update `MCPToolIndex` when `tools_hash` changes.
