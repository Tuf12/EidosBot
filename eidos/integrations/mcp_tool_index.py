"""Embedded sqlite-vec + keyword RAG index for MCP tool schemas."""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Set

import numpy as np

from eidos.memory.embeddings import (
    DEFAULT_EMBEDDING_DIM,
    DEFAULT_EMBEDDING_MODEL,
    OllamaEmbeddingClient,
)

logger = logging.getLogger(__name__)

DEFAULT_MCP_TOOL_DB_PATH = Path("~/.eidos/cache/mcp_tools.db").expanduser()

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> Set[str]:
    """Split text (including snake_case / camelCase) into lowercase alphanumeric tokens."""
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    expanded = expanded.replace("_", " ").replace("-", " ").replace(".", " ")
    return {tok for tok in _TOKEN_RE.findall(expanded.lower()) if len(tok) >= 2}


def _pack_vector(vec: List[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _unpack_vector(blob: bytes, dimension: int) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32, count=dimension)


def _build_embedding_text(server_name: str, tool: Dict[str, Any]) -> str:
    """Build compact semantic text for embedding an MCP tool."""
    tool_name = str(tool.get("name") or "").strip()
    desc = str(tool.get("description") or "").strip() or "No description"
    input_schema = tool.get("inputSchema") or {}
    props = input_schema.get("properties") if isinstance(input_schema, dict) else None
    param_names = ", ".join(str(k) for k in props.keys()) if isinstance(props, dict) and props else ""
    base = f"{server_name} {tool_name}: {desc}"
    if param_names:
        return f"{base} (parameters: {param_names})"
    return base


@dataclass
class IndexedMCPTool:
    """A ranked MCP tool record returned by MCPToolIndex.search()."""

    tool_key: str
    server_name: str
    tool_name: str
    description: str
    input_schema: Dict[str, Any]
    annotations: Dict[str, Any]
    score: float
    vector_score: float = 0.0
    lexical_score: float = 0.0

    def to_openai_schema(self) -> Dict[str, Any]:
        """Convert this indexed tool to an OpenAI function-calling tool schema."""
        desc = self.description or f"MCP tool {self.tool_name} on {self.server_name}"
        schema = self.input_schema if isinstance(self.input_schema, dict) else {"type": "object", "properties": {}}
        return {
            "type": "function",
            "function": {
                "name": self.tool_key,
                "description": f"[{self.server_name}] {desc}",
                "parameters": schema,
            },
        }


class MCPToolIndex:
    """Local sqlite-vec + lexical RAG index over MCP server tools."""

    def __init__(
        self,
        db_path: Optional[str | Path] = None,
        embedding_client: Optional[OllamaEmbeddingClient] = None,
        base_url: str = "http://localhost:11434",
        embedding_model: str = DEFAULT_EMBEDDING_MODEL,
        dimension: int = DEFAULT_EMBEDDING_DIM,
        embedding_num_gpu: Optional[int] = 0,
    ):
        self.db_path = Path(os.path.expanduser(str(db_path or DEFAULT_MCP_TOOL_DB_PATH)))
        self.dimension = dimension
        self._lock = threading.RLock()

        if embedding_client is not None:
            self.embedding_client = embedding_client
        else:
            self.embedding_client = OllamaEmbeddingClient(
                base_url=base_url,
                model=embedding_model,
                dimension=dimension,
                fallback_to_dummy=True,
                num_gpu=embedding_num_gpu,
            )

        self._conn: Optional[sqlite3.Connection] = None
        self._has_sqlite_vec = False
        self._ensure_storage()
        self._init_database()

    def _ensure_storage(self) -> None:
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            logger.error("Failed creating MCP tool index dir %s: %s", self.db_path.parent, exc)

    def _init_database(self) -> None:
        with self._lock:
            self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            self._conn.row_factory = sqlite3.Row

            try:
                import sqlite_vec

                self._conn.enable_load_extension(True)
                sqlite_vec.load(self._conn)
                self._conn.enable_load_extension(False)
                self._has_sqlite_vec = True
            except Exception as exc:
                self._has_sqlite_vec = False
                logger.debug("sqlite-vec unavailable for MCPToolIndex (%s); using numpy fallback.", exc)

            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mcp_servers_meta (
                    server_name TEXT PRIMARY KEY,
                    tools_hash TEXT NOT NULL,
                    tool_count INTEGER NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mcp_tools (
                    tool_key TEXT PRIMARY KEY,
                    server_name TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    description TEXT,
                    input_schema_json TEXT,
                    annotations_json TEXT,
                    embedding_text TEXT,
                    embedding_blob BLOB
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mcp_tools_server ON mcp_tools(server_name);"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS mcp_tool_usage (
                    tool_key TEXT PRIMARY KEY,
                    server_name TEXT NOT NULL,
                    tool_name TEXT NOT NULL,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failure_count INTEGER NOT NULL DEFAULT 0,
                    last_success_at REAL,
                    last_goal TEXT
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_mcp_tool_usage_server ON mcp_tool_usage(server_name);"
            )

            if self._has_sqlite_vec:
                try:
                    self._conn.execute(
                        f"""
                        CREATE VIRTUAL TABLE IF NOT EXISTS vec_mcp_tools USING vec0(
                            tool_key TEXT PRIMARY KEY,
                            embedding FLOAT[{self.dimension}] distance_metric=cosine
                        );
                        """
                    )
                except Exception as exc:
                    logger.warning("Failed initializing vec_mcp_tools virtual table: %s", exc)
                    self._has_sqlite_vec = False

            self._conn.commit()

    def get_server_meta(self, server_name: str) -> Optional[Dict[str, Any]]:
        """Return indexing metadata for a server, or None if not indexed."""
        with self._lock:
            assert self._conn is not None
            row = self._conn.execute(
                "SELECT server_name, tools_hash, tool_count, updated_at FROM mcp_servers_meta WHERE server_name = ?",
                (server_name,),
            ).fetchone()
            return dict(row) if row else None

    def sync_server(
        self,
        server_name: str,
        tools: List[Dict[str, Any]],
        tools_hash: str,
    ) -> bool:
        """Incrementally index a server's tools if tools_hash changed. Returns True if re-indexed."""
        with self._lock:
            assert self._conn is not None
            meta = self.get_server_meta(server_name)
            if meta and meta.get("tools_hash") == tools_hash:
                return False

            self._delete_server_rows(server_name)

            if tools:
                texts = [_build_embedding_text(server_name, t) for t in tools]
                try:
                    embeddings = self.embedding_client.embed_batch(texts)
                except Exception as exc:
                    logger.warning("Embedding failed for MCP server '%s': %s", server_name, exc)
                    embeddings = [[0.0] * self.dimension for _ in tools]

                for tool, emb_text, vec in zip(tools, texts, embeddings):
                    tool_name = str(tool.get("name") or "").strip()
                    if not tool_name:
                        continue
                    tool_key = f"mcp__{server_name}__{tool_name}"
                    desc = str(tool.get("description") or "").strip()
                    input_schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
                    annotations = tool.get("annotations") or {}
                    if len(vec) != self.dimension:
                        vec = (vec + [0.0] * self.dimension)[: self.dimension]
                    blob = _pack_vector([float(x) for x in vec])

                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO mcp_tools (
                            tool_key, server_name, tool_name, description,
                            input_schema_json, annotations_json, embedding_text, embedding_blob
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            tool_key,
                            server_name,
                            tool_name,
                            desc,
                            json.dumps(input_schema, ensure_ascii=False),
                            json.dumps(annotations, ensure_ascii=False),
                            emb_text,
                            blob,
                        ),
                    )
                    if self._has_sqlite_vec:
                        try:
                            self._conn.execute(
                                "INSERT OR REPLACE INTO vec_mcp_tools (tool_key, embedding) VALUES (?, ?)",
                                (tool_key, blob),
                            )
                        except Exception as exc:
                            logger.debug("vec_mcp_tools insert failed for '%s': %s", tool_key, exc)

            self._conn.execute(
                """
                INSERT OR REPLACE INTO mcp_servers_meta (
                    server_name, tools_hash, tool_count, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (server_name, tools_hash, len(tools), time.time()),
            )
            # Drop usage only for tools that no longer exist. Successful habits survive a reindex.
            live_keys = {
                f"mcp__{server_name}__{str(t.get('name') or '').strip()}"
                for t in tools
                if str(t.get("name") or "").strip()
            }
            usage_rows = self._conn.execute(
                "SELECT tool_key FROM mcp_tool_usage WHERE server_name = ?",
                (server_name,),
            ).fetchall()
            for usage_row in usage_rows:
                if usage_row["tool_key"] not in live_keys:
                    self._conn.execute(
                        "DELETE FROM mcp_tool_usage WHERE tool_key = ?",
                        (usage_row["tool_key"],),
                    )
            self._conn.commit()
            return True

    def _delete_server_rows(self, server_name: str) -> None:
        assert self._conn is not None
        if self._has_sqlite_vec:
            try:
                rows = self._conn.execute(
                    "SELECT tool_key FROM mcp_tools WHERE server_name = ?",
                    (server_name,),
                ).fetchall()
                for row in rows:
                    self._conn.execute(
                        "DELETE FROM vec_mcp_tools WHERE tool_key = ?",
                        (row["tool_key"],),
                    )
            except Exception as exc:
                logger.debug("vec_mcp_tools delete failed for '%s': %s", server_name, exc)

        self._conn.execute("DELETE FROM mcp_tools WHERE server_name = ?", (server_name,))
        self._conn.execute("DELETE FROM mcp_servers_meta WHERE server_name = ?", (server_name,))

    def remove_server(self, server_name: str) -> None:
        """Remove all indexed tools and learned usage for a server."""
        with self._lock:
            assert self._conn is not None
            self._delete_server_rows(server_name)
            self._conn.execute("DELETE FROM mcp_tool_usage WHERE server_name = ?", (server_name,))
            self._conn.commit()

    def record_use(
        self,
        server_name: str,
        tool_name: str,
        success: bool,
        goal: str = "",
    ) -> bool:
        """Remember a real call so later turns prefer tools that have worked.

        Returns True when the tool exists in the index and the outcome was stored.
        """
        tool_name = (tool_name or "").strip()
        if not server_name or not tool_name:
            return False
        tool_key = f"mcp__{server_name}__{tool_name}"
        goal_text = " ".join((goal or "").split())[:240]

        with self._lock:
            assert self._conn is not None
            exists = self._conn.execute(
                "SELECT 1 FROM mcp_tools WHERE tool_key = ?",
                (tool_key,),
            ).fetchone()
            if exists is None:
                return False

            now = time.time()
            if success:
                self._conn.execute(
                    """
                    INSERT INTO mcp_tool_usage (
                        tool_key, server_name, tool_name,
                        success_count, failure_count, last_success_at, last_goal
                    ) VALUES (?, ?, ?, 1, 0, ?, ?)
                    ON CONFLICT(tool_key) DO UPDATE SET
                        success_count = success_count + 1,
                        last_success_at = excluded.last_success_at,
                        last_goal = excluded.last_goal
                    """,
                    (tool_key, server_name, tool_name, now, goal_text),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO mcp_tool_usage (
                        tool_key, server_name, tool_name,
                        success_count, failure_count, last_success_at, last_goal
                    ) VALUES (?, ?, ?, 0, 1, NULL, ?)
                    ON CONFLICT(tool_key) DO UPDATE SET
                        failure_count = failure_count + 1
                    """,
                    (tool_key, server_name, tool_name, goal_text),
                )
            self._conn.commit()
            return True

    def top_successful(
        self,
        servers: Optional[List[str]] = None,
        limit: int = 6,
    ) -> List[IndexedMCPTool]:
        """Return tools that have succeeded before, most-used first."""
        if limit <= 0:
            return []
        with self._lock:
            assert self._conn is not None
            if servers:
                placeholders = ",".join("?" for _ in servers)
                rows = self._conn.execute(
                    f"""
                    SELECT t.* FROM mcp_tools t
                    JOIN mcp_tool_usage u ON u.tool_key = t.tool_key
                    WHERE t.server_name IN ({placeholders}) AND u.success_count > 0
                    ORDER BY u.success_count DESC, u.last_success_at DESC
                    LIMIT ?
                    """,
                    (*servers, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT t.* FROM mcp_tools t
                    JOIN mcp_tool_usage u ON u.tool_key = t.tool_key
                    WHERE u.success_count > 0
                    ORDER BY u.success_count DESC, u.last_success_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [self._row_to_tool(row) for row in rows]

    def get_by_names(self, server_name: str, tool_names: List[str]) -> List[IndexedMCPTool]:
        """Load full schemas for specific tool names on one server."""
        names = [str(n).strip() for n in tool_names if str(n).strip()]
        if not server_name or not names:
            return []
        with self._lock:
            assert self._conn is not None
            placeholders = ",".join("?" for _ in names)
            rows = self._conn.execute(
                f"""
                SELECT * FROM mcp_tools
                WHERE server_name = ? AND tool_name IN ({placeholders})
                """,
                (server_name, *names),
            ).fetchall()
            by_name = {row["tool_name"]: self._row_to_tool(row) for row in rows}
            return [by_name[name] for name in names if name in by_name]

    def _row_to_tool(self, row: sqlite3.Row, score: float = 1.0) -> IndexedMCPTool:
        try:
            input_schema = json.loads(row["input_schema_json"] or "{}")
        except Exception:
            input_schema = {"type": "object", "properties": {}}
        try:
            annotations = json.loads(row["annotations_json"] or "{}")
        except Exception:
            annotations = {}
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}}
        if not isinstance(annotations, dict):
            annotations = {}
        return IndexedMCPTool(
            tool_key=row["tool_key"],
            server_name=row["server_name"],
            tool_name=row["tool_name"],
            description=row["description"] or "",
            input_schema=input_schema,
            annotations=annotations,
            score=score,
        )

    def search(
        self,
        query: str,
        servers: Optional[List[str]] = None,
        top_k: int = 8,
    ) -> List[IndexedMCPTool]:
        """Hybrid vector + lexical search over indexed MCP tools."""
        if top_k <= 0:
            return []

        clean_query = (query or "").strip()
        if not clean_query:
            return []

        with self._lock:
            assert self._conn is not None
            if servers:
                placeholders = ",".join("?" for _ in servers)
                rows = self._conn.execute(
                    f"SELECT * FROM mcp_tools WHERE server_name IN ({placeholders})",
                    tuple(servers),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM mcp_tools").fetchall()

            if not rows:
                return []

            # Compute query embedding once
            try:
                q_vec_list = self.embedding_client.embed_text(clean_query)
            except Exception:
                q_vec_list = [0.0] * self.dimension

            q_vec = np.asarray(q_vec_list[: self.dimension], dtype=np.float32)
            q_norm = float(np.linalg.norm(q_vec))

            # Optional sqlite-vec distance lookup when available and unfiltered/small
            vec_scores: Dict[str, float] = {}
            if self._has_sqlite_vec and q_norm > 0.0:
                try:
                    q_blob = _pack_vector([float(x) for x in q_vec_list[: self.dimension]])
                    limit_n = max(top_k * 4, 32)
                    vec_rows = self._conn.execute(
                        "SELECT tool_key, distance FROM vec_mcp_tools WHERE embedding MATCH ? ORDER BY distance LIMIT ?",
                        (q_blob, limit_n),
                    ).fetchall()
                    for vr in vec_rows:
                        # cosine distance in [0, 2] -> similarity in [-1, 1]
                        vec_scores[vr["tool_key"]] = max(0.0, 1.0 - float(vr["distance"]))
                except Exception as exc:
                    logger.debug("vec_mcp_tools query failed, falling back to numpy: %s", exc)

            query_tokens = _tokenize(clean_query)
            query_lower = clean_query.lower()
            scored: List[IndexedMCPTool] = []

            for row in rows:
                tool_key = row["tool_key"]
                server_name = row["server_name"]
                tool_name = row["tool_name"]
                desc = row["description"] or ""
                emb_text = row["embedding_text"] or f"{server_name} {tool_name} {desc}"

                # Vector similarity
                if tool_key in vec_scores:
                    v_score = vec_scores[tool_key]
                elif q_norm > 0.0 and row["embedding_blob"]:
                    cand_vec = _unpack_vector(row["embedding_blob"], self.dimension)
                    c_norm = float(np.linalg.norm(cand_vec))
                    if c_norm > 0.0:
                        cos = float(np.dot(q_vec, cand_vec) / (q_norm * c_norm))
                        v_score = max(0.0, cos)
                    else:
                        v_score = 0.0
                else:
                    v_score = 0.0

                # Lexical similarity (token overlap + name match boost)
                l_score = 0.0
                if query_tokens:
                    name_tokens = _tokenize(tool_name)
                    all_tokens = _tokenize(emb_text)
                    if all_tokens:
                        overlap = len(query_tokens & all_tokens) / len(query_tokens)
                        name_overlap = len(query_tokens & name_tokens) / len(query_tokens)
                        l_score = min(1.0, 0.5 * overlap + 0.5 * name_overlap)
                    if tool_name.lower() in query_lower or query_lower in tool_name.lower():
                        l_score = max(l_score, 0.95)

                combined = 0.55 * v_score + 0.45 * l_score

                try:
                    input_schema = json.loads(row["input_schema_json"] or "{}")
                except Exception:
                    input_schema = {"type": "object", "properties": {}}
                try:
                    annotations = json.loads(row["annotations_json"] or "{}")
                except Exception:
                    annotations = {}

                scored.append(
                    IndexedMCPTool(
                        tool_key=tool_key,
                        server_name=server_name,
                        tool_name=tool_name,
                        description=desc,
                        input_schema=input_schema,
                        annotations=annotations,
                        score=combined,
                        vector_score=v_score,
                        lexical_score=l_score,
                    )
                )

            scored.sort(key=lambda item: item.score, reverse=True)
            return scored[:top_k]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
