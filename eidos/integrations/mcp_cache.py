"""Persistent disk cache for MCP server tools/list payloads and safety annotations."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

from eidos.integrations.mcp_config import MCPServerConfig, validate_secret_name

logger = logging.getLogger(__name__)

DEFAULT_MCP_CACHE_DIR = Path("~/.eidos/cache/mcp_tools").expanduser()
DEFAULT_MCP_CACHE_TTL_SECONDS = 86400  # 24 hours


@dataclass
class CachedServerTools:
    """Deserialized disk cache entry for a single MCP server."""

    server: str
    config_hash: str
    tools_hash: str
    fetched_at: float
    ttl_seconds: int
    tools: List[Dict[str, Any]]

    def is_expired(self, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else now
        if self.ttl_seconds <= 0:
            return True
        return (current - self.fetched_at) >= self.ttl_seconds


def compute_config_hash(cfg: MCPServerConfig) -> str:
    """Return a deterministic SHA-256 digest representing an MCPServerConfig."""
    canonical = {
        "name": cfg.name or "",
        "transport": cfg.transport or "stdio",
        "command": cfg.command or "",
        "args": list(cfg.args or []),
        "cwd": cfg.cwd or "",
        "url": cfg.url or "",
        "env_from": list(cfg.env_from or []),
        "headers_from": list(cfg.headers_from or []),
        "env": sorted((str(k), str(v)) for k, v in (cfg.env or {}).items()),
        "headers": sorted((str(k), str(v)) for k, v in (cfg.headers or {}).items()),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def compute_tools_hash(tools: List[Dict[str, Any]]) -> str:
    """Return a deterministic SHA-256 digest over a tools/list payload."""
    encoded = json.dumps(tools, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class MCPDiskCache:
    """Thread-safe JSON disk cache for MCP server tool schemas and annotations."""

    def __init__(self, cache_dir: Optional[Path | str] = None):
        self.cache_dir = (
            Path(os.path.abspath(os.path.expanduser(str(cache_dir))))
            if cache_dir is not None
            else DEFAULT_MCP_CACHE_DIR
        )
        self._lock = threading.RLock()

    def _path_for(self, server_name: str) -> Path:
        safe = validate_secret_name(server_name)
        return self.cache_dir / f"{safe}.json"

    def load(
        self,
        server_name: str,
        config_hash: Optional[str] = None,
        allow_expired: bool = False,
    ) -> Optional[CachedServerTools]:
        """Load cached tools for a server if present, config-matching, and within TTL."""
        with self._lock:
            try:
                path = self._path_for(server_name)
            except ValueError:
                return None

            if not path.is_file():
                return None

            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                logger.warning("Failed reading MCP disk cache '%s': %s", path.name, exc)
                return None

            if not isinstance(raw, dict):
                return None

            cached_cfg_hash = str(raw.get("config_hash") or "")
            if config_hash is not None and cached_cfg_hash != config_hash:
                logger.debug("MCP disk cache config_hash mismatch for '%s'", server_name)
                return None

            tools = raw.get("tools")
            if not isinstance(tools, list):
                return None

            entry = CachedServerTools(
                server=str(raw.get("server") or server_name),
                config_hash=cached_cfg_hash,
                tools_hash=str(raw.get("tools_hash") or compute_tools_hash(tools)),
                fetched_at=float(raw.get("fetched_at") or 0.0),
                ttl_seconds=int(raw.get("ttl_seconds") or DEFAULT_MCP_CACHE_TTL_SECONDS),
                tools=tools,
            )

            if not allow_expired and entry.is_expired():
                logger.debug("MCP disk cache expired for '%s'", server_name)
                return None

            return entry

    def save(
        self,
        server_name: str,
        config_hash: str,
        tools: List[Dict[str, Any]],
        ttl_seconds: int = DEFAULT_MCP_CACHE_TTL_SECONDS,
    ) -> str:
        """Atomically persist tools/list payload for a server and return its tools_hash."""
        with self._lock:
            dest = self._path_for(server_name)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tools_hash = compute_tools_hash(tools)
            payload = {
                "server": server_name,
                "config_hash": config_hash,
                "tools_hash": tools_hash,
                "fetched_at": time.time(),
                "ttl_seconds": int(ttl_seconds),
                "tools": tools,
            }
            text = json.dumps(payload, indent=2, ensure_ascii=False)
            fd, tmp_path = tempfile.mkstemp(prefix=".mcp_cache_", dir=str(self.cache_dir))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(text)
                os.replace(tmp_path, dest)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            return tools_hash

    def invalidate(self, server_name: str) -> bool:
        """Delete the cached JSON file for a single server."""
        with self._lock:
            try:
                path = self._path_for(server_name)
            except ValueError:
                return False
            if path.is_file():
                try:
                    path.unlink()
                    return True
                except OSError as exc:
                    logger.warning("Failed invalidating MCP disk cache '%s': %s", path.name, exc)
            return False

    def clear_all(self) -> int:
        """Remove all cached MCP server tool files. Returns count removed."""
        with self._lock:
            if not self.cache_dir.is_dir():
                return 0
            removed = 0
            for path in self.cache_dir.glob("*.json"):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    pass
            return removed
