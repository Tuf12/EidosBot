"""Remote Mobile Gateway for EidosBot.

Provides a secured REST and WebSocket server with a responsive mobile web dashboard.
Enables monitoring agent state, live desktop screenshots, sending prompts,
and remotely approving/denying Level 2 and Level 3 safety confirmations from a phone.
"""

import asyncio
from contextvars import ContextVar
import io
import json
import logging
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
import uuid

from aiohttp import web, WSMsgType

from eidos.gateway.files import SharedFileRegistry, attachment_prompt, content_disposition, guess_mime
from eidos.preview.documents import (
    DocumentPreviewError,
    document_page_count,
    extract_document_text,
    is_preview_document,
    render_document_page,
)
from eidos.gateway.model_settings import apply_model_settings, describe_model_settings
from eidos.gateway.llm_proxy import (
    handle_llm_health,
    handle_proxy_openai_chat,
    handle_proxy_tags,
)
from eidos.perception.screen import ScreenCapture
from eidos.safety.gatekeeper import run_was_cancelled
from eidos.safety.risk_classifier import RiskLevel
from eidos.gateway.tts_live import MAX_TEXT_CHARS, LiveTtsHub, valid_session_id
from eidos.voice.voices import DEFAULT_VOICE_ID, list_voices

logger = logging.getLogger(__name__)

# Set while one browser tab switches or rewinds a chat, so other tabs stay where they are.
_ws_target: ContextVar[Optional[int]] = ContextVar("eidos_gateway_ws", default=None)

from eidos.gateway.web_build import WEB_DIST_DIR, ensure_web_dist_built


def resolve_gateway_token(
    token: Optional[str] = None,
    token_env_var: str = "EIDOS_GATEWAY_AUTH_TOKEN",
    token_file: str = "~/.eidos/gateway.token",
) -> str:
    """Discover gateway bearer token from parameter, env var, or local file."""
    if token and str(token).strip():
        return str(token).strip()
    if token_env_var and os.environ.get(token_env_var, "").strip():
        return os.environ.get(token_env_var, "").strip()
    p = Path(os.path.abspath(os.path.expanduser(token_file)))
    if p.is_file():
        try:
            val = p.read_text(encoding="utf-8").strip()
            if val:
                return val
        except Exception:
            pass
    return secrets.token_hex(16)


HTML_DASHBOARD = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
  <title>EidosBot Remote Gateway</title>
  <style>
    :root {
      --bg: #1e1f29;
      --card: #282a36;
      --border: #44475a;
      --text: #f8f8f2;
      --text-dim: #6272a4;
      --green: #50fa7b;
      --yellow: #f1fa8c;
      --orange: #ffb86c;
      --purple: #bd93f9;
      --red: #ff5555;
      --cyan: #8be9fd;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }
    body { background-color: var(--bg); color: var(--text); padding: 12px; max-width: 680px; margin: 0 auto; }
    header { display: flex; justify-content: space-between; align-items: center; padding-bottom: 12px; border-bottom: 1px solid var(--border); margin-bottom: 14px; }
    h1 { font-size: 1.25rem; color: var(--purple); display: flex; align-items: center; gap: 8px; }
    .badge { font-size: 0.75rem; padding: 3px 8px; border-radius: 12px; font-weight: bold; background: var(--border); }
    .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-bottom: 14px; }
    .status-row { display: flex; justify-content: space-between; align-items: center; }
    .status-pill { display: inline-flex; align-items: center; gap: 6px; font-weight: bold; font-size: 0.95rem; }
    .dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
    .dot-ready { background: var(--green); box-shadow: 0 0 8px var(--green); }
    .dot-busy { background: var(--yellow); box-shadow: 0 0 8px var(--yellow); animation: pulse 1s infinite; }
    .dot-killed { background: var(--red); box-shadow: 0 0 8px var(--red); }
    @keyframes pulse { 0% { opacity: 0.5; } 50% { opacity: 1; } 100% { opacity: 0.5; } }
    .btn { background: var(--purple); color: var(--bg); font-weight: bold; border: none; border-radius: 6px; padding: 10px 14px; cursor: pointer; font-size: 0.95rem; transition: opacity 0.2s; }
    .btn:active { opacity: 0.8; }
    .btn-red { background: var(--red); color: white; }
    .btn-green { background: var(--green); color: var(--bg); }
    .btn-outline { background: transparent; border: 1px solid var(--border); color: var(--text); }
    .controls { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
    input, textarea { width: 100%; background: #181920; border: 1px solid var(--border); color: var(--text); padding: 10px; border-radius: 6px; font-size: 0.95rem; margin-top: 6px; }
    input:focus, textarea:focus { outline: none; border-color: var(--purple); }
    #screenshot-img { width: 100%; border-radius: 6px; margin-top: 8px; border: 1px solid var(--border); display: block; }
    .confirm-card { border: 2px solid var(--orange); background: #2f251e; animation: pulse 2s infinite; }
    .confirm-title { color: var(--orange); font-weight: bold; font-size: 1.1rem; margin-bottom: 6px; display: flex; align-items: center; gap: 6px; }
    .confirm-detail { background: #1a1a24; padding: 8px; border-radius: 6px; font-family: monospace; font-size: 0.85rem; margin: 8px 0; word-break: break-all; }
    .checkbox-label { display: flex; align-items: center; gap: 8px; font-size: 0.85rem; color: var(--text-dim); margin-top: 8px; }
    .confirm-actions { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
    .log-list { max-height: 140px; overflow-y: auto; font-family: monospace; font-size: 0.8rem; color: var(--text-dim); display: flex; flex-direction: column-reverse; }
    .log-item { padding: 3px 0; border-bottom: 1px solid #333544; }
  </style>
</head>
<body>
  <header>
    <h1><span>🤖</span> EidosBot Gateway</h1>
    <div id="conn-badge" class="badge" style="color: var(--text-dim)">Connecting...</div>
  </header>

  <!-- Safety / State Alert -->
  <div id="confirm-container"></div>

  <!-- Status Card -->
  <div class="card">
    <div class="status-row">
      <div class="status-pill">
        <span id="status-dot" class="dot dot-ready"></span>
        <span id="status-text">Ready</span>
      </div>
      <div style="display: flex; gap: 6px;">
        <button id="btn-sync" class="btn btn-outline" style="padding: 6px 10px; font-size: 0.8rem;" onclick="refreshHistory()">🔄 Sync</button>
        <button id="btn-new-chat" class="btn btn-green" style="padding: 6px 10px; font-size: 0.8rem;" onclick="startNewChat()">➕ New Chat</button>
        <button id="btn-kill" class="btn btn-red" style="padding: 6px 10px; font-size: 0.8rem;" onclick="toggleKillSwitch()">🛑 Stop</button>
      </div>
    </div>
    <div id="status-details" style="font-size: 0.85rem; color: var(--text-dim); margin-top: 6px;">Idle</div>
    <div id="conv-title" style="font-size: 0.8rem; color: var(--purple); margin-top: 4px; font-weight: bold;">Thread: New Chat</div>
  </div>

  <!-- Task Prompt -->
  <div class="card">
    <label style="font-size: 0.85rem; font-weight: bold; color: var(--cyan);">Remote Task Command</label>
    <textarea id="task-prompt" rows="2" placeholder="Send prompt to EidosBot..."></textarea>
    <div class="controls">
      <button class="btn btn-green" onclick="sendPrompt()">▶ Execute Task</button>
      <button class="btn btn-red" onclick="stopActiveTask()">⏹ Stop Task</button>
      <button class="btn btn-outline" onclick="speakAloud()">🔊 Speak Aloud</button>
    </div>
  </div>

  <!-- Live Screen Preview -->
  <div class="card">
    <div style="display: flex; justify-content: space-between; align-items: center;">
      <label style="font-size: 0.85rem; font-weight: bold; color: var(--purple);">Desktop Screen</label>
      <button class="btn btn-outline" style="padding: 4px 10px; font-size: 0.8rem;" onclick="refreshScreenshot()">🔄 Refresh</button>
    </div>
    <img id="screenshot-img" src="/api/screenshot" alt="Screen preview" onclick="refreshScreenshot()">
  </div>

  <!-- Activity Logs -->
  <div class="card">
    <label style="font-size: 0.85rem; font-weight: bold; color: var(--text-dim);">Live Activity Log</label>
    <div id="log-list" class="log-list"></div>
  </div>

  <script>
    let token = localStorage.getItem('eidos_token') || new URLSearchParams(window.location.search).get('token') || '';
    if (!token) {
      token = prompt('Enter Eidos Gateway Auth Token:') || '';
      if (token) localStorage.setItem('eidos_token', token);
    }

    let isKilled = false;
    let ws = null;

    function addLog(msg) {
      const list = document.getElementById('log-list');
      const item = document.createElement('div');
      item.className = 'log-item';
      item.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
      list.prepend(item);
    }

    function authHeaders() {
      return { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json' };
    }

    function updateStatus(state, details) {
      const dot = document.getElementById('status-dot');
      const text = document.getElementById('status-text');
      const desc = document.getElementById('status-details');
      const killBtn = document.getElementById('btn-kill');

      text.textContent = state.toUpperCase();
      desc.textContent = details || '';

      if (state.toLowerCase() === 'killed') {
        dot.className = 'dot dot-killed';
        killBtn.textContent = '🔄 Reset';
        killBtn.className = 'btn btn-outline';
        isKilled = true;
      } else if (['thinking', 'executing', 'perceiving'].includes(state.toLowerCase())) {
        dot.className = 'dot dot-busy';
        killBtn.textContent = '🛑 Stop';
        killBtn.className = 'btn btn-red';
        isKilled = false;
      } else {
        dot.className = 'dot dot-ready';
        killBtn.textContent = '🛑 Stop';
        killBtn.className = 'btn btn-red';
        isKilled = false;
      }
    }

    function refreshScreenshot() {
      const img = document.getElementById('screenshot-img');
      img.src = `/api/screenshot?token=${encodeURIComponent(token)}&t=${Date.now()}`;
    }

    async function sendPrompt() {
      const promptInput = document.getElementById('task-prompt');
      const promptText = promptInput.value.trim();
      if (!promptText) return;

      addLog(`Sending task: "${promptText}"`);
      promptInput.value = '';

      try {
        const res = await fetch('/api/prompt', {
          method: 'POST',
          headers: authHeaders(),
          body: JSON.stringify({ prompt: promptText })
        });
        const data = await res.json();
        if (data.ok) {
          addLog("Task started.");
        } else {
          alert("Error: " + data.error);
        }
      } catch (err) {
        alert("Network error sending task: " + err);
      }
    }

    async function refreshHistory() {
      try {
        const res = await fetch('/api/history', { headers: authHeaders() });
        const data = await res.json();
        if (data.ok) {
          const titleEl = document.getElementById('conv-title');
          if (titleEl) titleEl.textContent = `Thread: ${data.title || 'New Chat'}`;
          addLog(`Synced with desktop app (${(data.messages || []).length} turns).`);
        }
      } catch (e) {
        addLog(`Sync error: ${e}`);
      }
    }

    async function startNewChat() {
      if (!confirm("Start a new conversation thread?")) return;
      try {
        const res = await fetch('/api/conversations/new', {
          method: 'POST',
          headers: authHeaders(),
          body: JSON.stringify({ title: "New Chat" })
        });
        const data = await res.json();
        if (data.ok) {
          const titleEl = document.getElementById('conv-title');
          if (titleEl) titleEl.textContent = `Thread: ${data.title || 'New Chat'}`;
          addLog("Started new conversation thread.");
        }
      } catch (e) {
        alert("Failed to start new chat: " + e);
      }
    }

    async function speakAloud() {
      const msg = prompt("Text to speak aloud through PC speakers:");
      if (!msg) return;
      try {
        await fetch('/api/speak', {
          method: 'POST',
          headers: authHeaders(),
          body: JSON.stringify({ message: msg })
        });
        addLog(`Vocalized: "${msg}"`);
      } catch (e) {
        alert("Failed to speak: " + e);
      }
    }

    async function stopActiveTask() {
      try {
        await fetch('/api/stop', { method: 'POST', headers: authHeaders() });
        addLog("Stopped active task.");
      } catch (e) {
        alert("Failed to stop task: " + e);
      }
    }

    async function toggleKillSwitch() {
      const endpoint = isKilled ? '/api/reset' : '/api/kill';
      try {
        const res = await fetch(endpoint, { method: 'POST', headers: authHeaders() });
        const data = await res.json();
        addLog(isKilled ? "Reset emergency stop." : "TRIPPED EMERGENCY KILL SWITCH!");
      } catch (e) {
        alert("Failed to toggle kill switch: " + e);
      }
    }

    function renderConfirmations(items) {
      const container = document.getElementById('confirm-container');
      container.innerHTML = '';
      if (!items || items.length === 0) return;

      items.forEach(c => {
        const card = document.createElement('div');
        card.className = 'card confirm-card';
        card.innerHTML = `
          <div class="confirm-title">⚠️ Confirmation Required (Level ${c.risk_level})</div>
          <div style="font-size: 0.9rem;"><strong>Action:</strong> ${c.action_type}</div>
          <div style="font-size: 0.85rem; color: var(--yellow); margin-top: 4px;">${c.reason}</div>
          <div class="confirm-detail">${JSON.stringify(c.details, null, 2)}</div>
          <label class="checkbox-label">
            <input type="checkbox" id="remember-${c.id}">
            Always allow this exact command in allowlist
          </label>
          <div class="confirm-actions">
            <button class="btn btn-green" onclick="respondConfirm('${c.id}', true)">✓ Approve</button>
            <button class="btn btn-red" onclick="respondConfirm('${c.id}', false)">✗ Reject</button>
          </div>
        `;
        container.appendChild(card);
      });
    }

    async function respondConfirm(id, approved) {
      const chk = document.getElementById(`remember-${id}`);
      const allowlist = chk ? chk.checked : false;

      try {
        await fetch(`/api/confirmations/${id}`, {
          method: 'POST',
          headers: authHeaders(),
          body: JSON.stringify({ approved, allowlist })
        });
        addLog(`Confirmation ${id}: ${approved ? 'APPROVED' : 'DENIED'}`);
        pollConfirmations();
      } catch (e) {
        alert("Failed to respond to confirmation: " + e);
      }
    }

    async function pollConfirmations() {
      try {
        const res = await fetch('/api/confirmations', { headers: authHeaders() });
        if (res.ok) {
          const data = await res.json();
          renderConfirmations(data.confirmations || []);
        }
      } catch (e) {}
    }

    function initWebSocket() {
      const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
      const wsUrl = `${proto}//${window.location.host}/ws?token=${encodeURIComponent(token)}`;
      ws = new WebSocket(wsUrl);

      ws.onopen = () => {
        const b = document.getElementById('conn-badge');
        b.textContent = '● Live';
        b.style.color = 'var(--green)';
        addLog('Connected to gateway WebSocket.');
      };

      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.event === 'status_change') {
            updateStatus(msg.state, msg.details);
          } else if (msg.event === 'log') {
            addLog(msg.message);
          } else if (msg.event === 'confirmation_requested') {
            pollConfirmations();
            refreshScreenshot();
          } else if (msg.event === 'confirmation_resolved') {
            pollConfirmations();
          } else if (msg.event === 'conversation_changed') {
            const titleEl = document.getElementById('conv-title');
            if (titleEl) titleEl.textContent = `Thread: ${msg.title || 'New Chat'}`;
            addLog(`Conversation changed: ${msg.title || 'New Chat'}`);
          }
        } catch (e) {}
      };

      ws.onclose = () => {
        const b = document.getElementById('conn-badge');
        b.textContent = '○ Disconnected';
        b.style.color = 'var(--red)';
        setTimeout(initWebSocket, 3000);
      };
    }

    // Initial load
    initWebSocket();
    pollConfirmations();
    setInterval(pollConfirmations, 5000);
  </script>
</body>
</html>
"""


@web.middleware
async def cors_middleware(request: web.Request, handler):
    """Allow local dev tools (like Vite dev server) to access endpoints."""
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as ex:
            resp = ex
        except Exception as e:
            logger.error("Unhandled error in gateway request %s: %s", request.path, e)
            resp = web.json_response({"ok": False, "error": str(e)}, status=500)

    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS, PUT, DELETE"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, Accept"
    return resp


class RemoteGatewayServer:
    """HTTP & WebSocket Remote Gateway allowing full mobile management of EidosBot."""

    def __init__(
        self,
        agent_loop: Any,
        host: str = "0.0.0.0",
        port: int = 8420,
        auth_token: Optional[str] = None,
        token_env_var: str = "EIDOS_GATEWAY_AUTH_TOKEN",
        token_file: str = "~/.eidos/gateway.token",
        screen_capture: Optional[ScreenCapture] = None,
        config_path: Optional[str] = None,
    ):
        self.agent_loop = agent_loop
        self.host = host
        self.port = port
        self.config_path = config_path
        self.auth_token = resolve_gateway_token(auth_token, token_env_var=token_env_var, token_file=token_file)
        self.screen = screen_capture or ScreenCapture()

        self._app: Optional[web.Application] = None
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None

        self._ws_clients: Set[web.WebSocketResponse] = set()
        self._ws_focus: Dict[int, str] = {}
        self._pending_confirmations: Dict[str, Dict[str, Any]] = {}
        self._confirm_lock = threading.Lock()
        self._desktop_ui: Any = None
        self._telegram_gw: Any = None
        loop_share = getattr(self.agent_loop, "file_share", None)
        if loop_share is not None and hasattr(loop_share, "add_listener"):
            self.files = loop_share
            self.files.add_listener(self._on_file_shared)
        else:
            self.files = SharedFileRegistry(on_shared=self._on_file_shared)
            if self.agent_loop is not None:
                try:
                    self.agent_loop.file_share = self.files
                except Exception:
                    logger.debug("Could not attach file registry to the agent loop.")
        self.live_tts = LiveTtsHub()

        # Track agent state. Cloud mode can have several conversations in flight;
        # current_state stays "thinking" while any of them is still running.
        self.current_state = "idle"
        self.current_task = ""
        self.background_active = False
        self.background_task = ""
        self.background_details = ""

    def _verify_auth(self, request: web.Request) -> bool:
        """Validate Bearer token or URL token query parameter."""
        # 1. Check Authorization header
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
            if token == self.auth_token:
                return True

        # 2. Check query parameter
        token = request.query.get("token", "").strip()
        if token == self.auth_token:
            return True

        return False

    def _ollama_upstream_base(self) -> str:
        """Local Ollama URL from the running agent (not exposed on the tailnet directly)."""
        mc = getattr(self.agent_loop, "model_client", None)
        if mc is not None:
            ollama = getattr(mc, "ollama", None)
            if ollama is not None:
                base = getattr(ollama, "base_url", None)
                if base:
                    return str(base).rstrip("/")
        cfg = getattr(self.agent_loop, "config", None) or {}
        if isinstance(cfg, dict):
            local = cfg.get("models", {}).get("local", {})
            if isinstance(local, dict) and local.get("base_url"):
                return str(local["base_url"]).rstrip("/")
        return "http://localhost:11434"

    async def _handle_llm_health(self, request: web.Request) -> web.Response:
        """Stockzilla / companions: detect gateway + upstream Ollama without auth."""
        return await handle_llm_health(request, self._ollama_upstream_base())

    async def _handle_proxy_ollama_tags(self, request: web.Request) -> web.StreamResponse:
        return await handle_proxy_tags(request, self._ollama_upstream_base(), self._verify_auth)

    async def _handle_proxy_openai_chat(self, request: web.Request) -> web.StreamResponse:
        return await handle_proxy_openai_chat(request, self._ollama_upstream_base(), self._verify_auth)

    async def _handle_dashboard(self, request: web.Request) -> web.Response:
        """Serve the mobile-friendly web dashboard or compiled SPA bundle."""
        index_file = WEB_DIST_DIR / "index.html"
        if index_file.is_file():
            headers = {
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            }
            return web.FileResponse(index_file, headers=headers)
        return web.Response(text=HTML_DASHBOARD, content_type="text/html")

    async def _handle_spa_fallback(self, request: web.Request) -> web.Response:
        """Fallback handler for SPA routing and static assets."""
        path = request.path
        if path.startswith("/api/") or path.startswith("/v1/") or path == "/ws":
            return web.json_response({"ok": False, "error": "Endpoint not found"}, status=404)

        # Check if the requested file directly exists in WEB_DIST_DIR
        clean_path = path.lstrip("/")
        if clean_path:
            target = (WEB_DIST_DIR / clean_path).resolve()
            try:
                if target.is_file() and str(target).startswith(str(WEB_DIST_DIR)):
                    return web.FileResponse(target)
            except Exception:
                pass

        # Fallback to SPA index.html or embedded dashboard
        index_file = WEB_DIST_DIR / "index.html"
        if index_file.is_file():
            headers = {
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            }
            return web.FileResponse(index_file, headers=headers)
        return web.Response(text=HTML_DASHBOARD, content_type="text/html")

    async def _handle_service_worker(self, request: web.Request) -> web.Response:
        """Serve the Service Worker script with proper caching & PWA headers."""
        sw_file = WEB_DIST_DIR / "sw.js"
        if sw_file.is_file():
            headers = {
                "Content-Type": "application/javascript",
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache, no-store, must-revalidate",
            }
            return web.FileResponse(sw_file, headers=headers)
        return web.Response(text="// Service worker not found", content_type="application/javascript", status=404)

    async def _handle_manifest(self, request: web.Request) -> web.Response:
        """Serve the Web App Manifest for Android and iOS PWA installation."""
        manifest_file = WEB_DIST_DIR / "manifest.json"
        if manifest_file.is_file():
            return web.FileResponse(manifest_file)
        # Default dynamic manifest fallback
        default_manifest = {
            "name": "EidosBot Gateway",
            "short_name": "EidosBot",
            "description": "Remote control and safety monitoring for EidosBot OS agent.",
            "start_url": "/?source=pwa",
            "display": "standalone",
            "background_color": "#1e1f29",
            "theme_color": "#bd93f9",
            "orientation": "portrait-primary",
            "icons": [
                {
                    "src": "/icons/icon-192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any maskable",
                },
                {
                    "src": "/icons/icon-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any maskable",
                },
            ],
        }
        return web.json_response(default_manifest, content_type="application/manifest+json")

    def _settings_path(self) -> Optional[str]:
        """Config file the desktop app saves, so a phone change survives restart."""
        if self.config_path:
            return self.config_path
        ui = self._desktop_ui
        path = getattr(ui, "config_path", None) if ui is not None else None
        return str(path) if path else None

    async def _handle_get_models(self, request: web.Request) -> web.Response:
        """Return the active model and the choices available on this PC."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        refresh = request.query.get("refresh", "").strip().lower() in {"1", "true", "yes"}
        try:
            loop = asyncio.get_running_loop()
            data = await loop.run_in_executor(
                None,
                lambda: describe_model_settings(self.agent_loop, refresh=refresh),
            )
            return web.json_response({"ok": True, **data})
        except Exception as exc:
            logger.error("Failed to read model settings: %s", exc)
            return web.json_response({"ok": False, "error": "Could not read model settings"}, status=500)

    async def _handle_post_models(self, request: web.Request) -> web.Response:
        """Switch the live model and save that choice for the next launch."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Expected a JSON object"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"ok": False, "error": "Expected a JSON object"}, status=400)

        try:
            loop = asyncio.get_running_loop()
            path = self._settings_path()
            data = await loop.run_in_executor(
                None,
                lambda: apply_model_settings(self.agent_loop, payload, path),
            )
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            logger.error("Failed to update model settings: %s", exc)
            return web.json_response({"ok": False, "error": "Could not update the model"}, status=500)

        summary = str(data.get("summary") or "Model updated")
        self.broadcast_event("model_settings", {
            "summary": summary,
            "preference": data.get("preference"),
            "cloud_provider": data.get("cloud_provider"),
            "active_backend": data.get("active_backend"),
            "active_reasoning_model": data.get("active_reasoning_model"),
        })
        self._notify_desktop_model_change(summary)
        logger.info("Remote client switched model: %s", summary)
        return web.json_response({"ok": True, **data})

    def _notify_desktop_model_change(self, summary: str) -> None:
        """Ask the desktop UI, on its own thread, to show the new model."""
        ui = self._desktop_ui
        notify = getattr(ui, "notify_remote_model_change", None) if ui is not None else None
        if not callable(notify):
            return
        try:
            notify(summary)
        except Exception:
            logger.debug("Desktop could not show the remote model change", exc_info=True)

    async def _handle_status(self, request: web.Request) -> web.Response:
        """Return current agent status."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        is_killed = False
        if hasattr(self.agent_loop, "kill_switch"):
            is_killed = self.agent_loop.kill_switch.is_triggered()

        return web.json_response({
            "ok": True,
            "state": "killed" if is_killed else self.current_state,
            "task": self.current_task,
            "killed": is_killed,
            "pending_confirmations": len(self._pending_confirmations),
            "background_active": self.background_active,
            "background_task": self.background_task,
            "background_details": self.background_details,
        })

    @staticmethod
    def _message_metadata(raw: Dict[str, Any]) -> Dict[str, Any]:
        meta = raw.get("metadata") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        return meta if isinstance(meta, dict) else {}

    @classmethod
    def _public_chat_message(cls, raw: Dict[str, Any], index: int) -> Dict[str, Any]:
        """Shape a stored turn for the web app, including a failed attempt's trace."""
        meta = cls._message_metadata(raw)
        message: Dict[str, Any] = {
            "id": str(raw.get("id", f"msg_{index}")),
            "role": str(raw.get("role") or "assistant").lower(),
            "content": str(raw.get("content", "")),
            "timestamp": int(raw.get("createdAt") or raw.get("timestamp") or time.time() * 1000),
            "thread": str(raw.get("thread") or "main").lower(),
        }
        headline = meta.get("headline")
        if isinstance(headline, str) and headline.strip():
            message["headline"] = headline.strip()
        thoughts = meta.get("thoughts") or []
        if isinstance(thoughts, list) and thoughts:
            message["thoughts"] = [str(item) for item in thoughts if str(item).strip()]
        actions = meta.get("actions") or []
        if isinstance(actions, list) and actions:
            message["actions"] = actions
        return message

    def get_active_conversation_info(self) -> Tuple[Optional[str], str, List[Dict[str, Any]]]:
        """Return (conversation_id, title, messages_list) for current active conversation."""
        return self._conversation_snapshot(None)

    def _conversation_snapshot(
        self,
        conv_id: Optional[str],
    ) -> Tuple[Optional[str], str, List[Dict[str, Any]]]:
        """Return one conversation's title and public messages."""
        if not conv_id:
            raw_conv_id = getattr(self.agent_loop, "active_conversation_id", None)
            conv_id = str(raw_conv_id) if isinstance(raw_conv_id, (str, int)) else None
        else:
            conv_id = str(conv_id)
        title = "New Chat"
        messages: List[Dict[str, Any]] = []
        store = getattr(self.agent_loop, "conversation_store", None)
        active_id = str(getattr(self.agent_loop, "active_conversation_id", "") or "")

        if store and conv_id and hasattr(store, "get_conversation") and hasattr(store, "get_messages"):
            try:
                conv = store.get_conversation(conv_id)
                if isinstance(conv, dict) and "title" in conv:
                    title = str(conv.get("title", "New Chat"))
                raw_msgs = store.get_messages(conv_id, thread="all")
                if isinstance(raw_msgs, list):
                    for rm in raw_msgs:
                        if isinstance(rm, dict):
                            role = str(rm.get("role") or "").lower()
                            if role in ("user", "assistant"):
                                messages.append(self._public_chat_message(rm, len(messages)))
            except Exception as e:
                logger.debug("Error getting messages from conversation_store: %s", e)

        # Fallback to in-memory conversation_history if store didn't return messages
        if not messages and conv_id == active_id and hasattr(self.agent_loop, "conversation_history"):
            try:
                raw_hist = self.agent_loop.conversation_history
                if isinstance(raw_hist, list):
                    for i, m in enumerate(raw_hist):
                        if isinstance(m, dict):
                            role = str(m.get("role") or "assistant").lower()
                            if role in ("user", "assistant"):
                                messages.append({
                                    "id": str(m.get("id") or f"hist_{i}_{role}"),
                                    "role": role,
                                    "content": str(m.get("content", "")),
                                    "timestamp": int(m.get("timestamp") or time.time() * 1000),
                                })
            except Exception as e:
                logger.debug("Error getting in-memory conversation_history: %s", e)

        return conv_id, title, messages

    async def _handle_history(self, request: web.Request) -> web.Response:
        """Return conversational history and active messages."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        conv_id, title, history = self.get_active_conversation_info()
        return web.json_response({
            "ok": True,
            "conversation_id": conv_id,
            "title": title,
            "messages": history,
            "files": self._shared_files_for(conv_id),
        })

    async def _handle_new_chat(self, request: web.Request) -> web.Response:
        """Start a fresh conversation thread and inform all clients."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        title = "New Chat"
        if request.can_read_body and request.content_length:
            try:
                data = await request.json()
                if "title" in data and str(data["title"]).strip():
                    title = str(data["title"]).strip()
            except Exception:
                pass

        new_id = self.start_new_chat(title=title)
        return web.json_response({
            "ok": True,
            "conversation_id": new_id,
            "title": title,
            "messages": [],
        })

    async def _handle_list_conversations(self, request: web.Request) -> web.Response:
        """List past conversations."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        store = getattr(self.agent_loop, "conversation_store", None)
        raw_active_id = getattr(self.agent_loop, "active_conversation_id", None)
        active_id = str(raw_active_id) if isinstance(raw_active_id, (str, int)) else None
        conversations: List[Dict[str, Any]] = []

        if store and hasattr(store, "list_conversations"):
            try:
                search = request.query.get("search", "").strip() or None
                raw_list = store.list_conversations(limit=100, search_query=search)
                if isinstance(raw_list, list):
                    for c in raw_list:
                        if isinstance(c, dict):
                            cid = str(c.get("id", ""))
                            conversations.append({
                                "id": cid,
                                "title": str(c.get("title", "New Chat")),
                                "created_at": c.get("createdAt"),
                                "updated_at": c.get("updatedAt"),
                                "message_count": c.get("messageCount", 0),
                                "is_active": cid == str(active_id) if active_id else False,
                            })
            except Exception as e:
                logger.debug("Error listing conversations: %s", e)

        return web.json_response({
            "ok": True,
            "active_id": active_id,
            "conversations": conversations,
        })

    async def _handle_switch_conversation(self, request: web.Request) -> web.Response:
        """Switch active conversation thread."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            conv_id = str(data.get("conversation_id", "")).strip()
            if not conv_id:
                return web.json_response({"ok": False, "error": "Missing conversation_id"}, status=400)

            ok = self.switch_conversation(conv_id)
            if not ok:
                return web.json_response({"ok": False, "error": f"Failed to switch to conversation {conv_id}"}, status=400)

            cid, title, msgs = self.get_active_conversation_info()
            return web.json_response({
                "ok": True,
                "conversation_id": cid,
                "title": title,
                "messages": msgs,
            })
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_delete_conversation(self, request: web.Request) -> web.Response:
        """Delete a conversation thread."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        conv_id = request.match_info.get("id", "").strip()
        if not conv_id:
            return web.json_response({"ok": False, "error": "Missing conversation id"}, status=400)

        ok = False
        if hasattr(self.agent_loop, "delete_conversation"):
            ok = self.agent_loop.delete_conversation(conv_id)
        elif hasattr(self.agent_loop, "conversation_store") and self.agent_loop.conversation_store:
            ok = self.agent_loop.conversation_store.delete_conversation(conv_id)

        return web.json_response({"ok": ok})

    async def _handle_clear(self, request: web.Request) -> web.Response:
        """Clear active conversation turns."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        self.clear_conversation()
        return web.json_response({"ok": True, "message": "Conversation cleared"})

    async def _handle_click(self, request: web.Request) -> web.Response:
        """Inject a mouse click onto host desktop."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            x = int(data.get("x", 0))
            y = int(data.get("y", 0))
            button = str(data.get("button", "left"))

            if hasattr(self.agent_loop, "inputs") and self.agent_loop.inputs:
                res = self.agent_loop.inputs.click(x=x, y=y, button=button)
                return web.json_response({"ok": res.get("success", True), "result": res})
            return web.json_response({"ok": False, "error": "Input simulator unavailable"}, status=400)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_type(self, request: web.Request) -> web.Response:
        """Type phone-keyboard text into the focused desktop field."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            text = data.get("text") or ""
            key = str(data.get("key") or "").lower().strip()
            if not isinstance(text, str):
                return web.json_response({"ok": False, "error": "Text must be a string"}, status=400)
            try:
                backspaces = int(data.get("backspaces") or 0)
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "Invalid backspaces"}, status=400)
            if backspaces < 0 or backspaces > 500 or len(text) > 4000:
                return web.json_response({"ok": False, "error": "Typing request is out of range"}, status=400)
            if key and key not in {
                "enter", "return", "backspace", "tab", "esc", "escape", "space",
                "delete", "up", "down", "left", "right", "home", "end",
            }:
                return web.json_response({"ok": False, "error": "Unsupported key"}, status=400)
            if not text and backspaces == 0 and not key:
                return web.json_response({"ok": False, "error": "Nothing to type"}, status=400)

            inputs = getattr(self.agent_loop, "inputs", None)
            if not inputs or not hasattr(inputs, "relay_typing"):
                return web.json_response({"ok": False, "error": "Input simulator unavailable"}, status=400)

            res = await asyncio.to_thread(inputs.relay_typing, text, backspaces, key)
            status = 200 if res.get("success") else 400
            return web.json_response({"ok": bool(res.get("success")), "result": res}, status=status)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_screenshot(self, request: web.Request) -> web.Response:
        """Capture current screen and stream as JPEG."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            img = self.screen.capture()
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=75)
            return web.Response(body=buf.getvalue(), content_type="image/jpeg")
        except Exception as e:
            logger.error("Error capturing screenshot: %s", e)
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_prompt(self, request: web.Request) -> web.Response:
        """Accept a remote task prompt to run."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            prompt = str(data.get("prompt", "")).strip()
            speak_host = bool(data.get("speak_on_host", False))
            conv = str(data.get("conversation_id") or "").strip()
            if not prompt:
                return web.json_response({"ok": False, "error": "Empty prompt"}, status=400)

            self.dispatch_task(prompt, speak_on_host=speak_host, conversation_id=conv or None)
            return web.json_response({"ok": True, "message": "Task dispatched"})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_intercom_prompt(self, request: web.Request) -> web.Response:
        """Accept a remote prompt for the Intercom sidecar."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            text = str(data.get("text") or data.get("prompt") or "").strip()
            conv = str(data.get("conversation_id") or "").strip()
            if not text:
                return web.json_response({"ok": False, "error": "Empty prompt"}, status=400)

            self._dispatch_intercom_turn(text, conv or None)
            return web.json_response({"ok": True, "message": "Intercom prompt received"})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_intercom_steer(self, request: web.Request) -> web.Response:
        """Inject a live steering directive into the running worker."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            directive = str(data.get("directive") or "").strip()
            if not directive:
                return web.json_response({"ok": False, "error": "Empty directive"}, status=400)

            ok = False
            if self.agent_loop and hasattr(self.agent_loop, "steer_task"):
                ok = self.agent_loop.steer_task(directive)
            return web.json_response({"ok": ok, "directive": directive})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_intercom_promote(self, request: web.Request) -> web.Response:
        """Promote an Intercom message into the main conversation workflow."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            message_id = str(data.get("message_id") or "").strip()
            conv = str(data.get("conversation_id") or "").strip() or str(getattr(self.agent_loop, "active_conversation_id", "") or "")
            if not message_id or not conv:
                return web.json_response({"ok": False, "error": "Missing message_id or conversation_id"}, status=400)

            ok = False
            store = getattr(self.agent_loop, "conversation_store", None)
            if store and hasattr(store, "promote_intercom_message"):
                ok = store.promote_intercom_message(message_id, conv)
                if ok:
                    self._on_conversation_changed(conv)
            return web.json_response({"ok": ok, "message_id": message_id})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_intercom_telemetry(self, request: web.Request) -> web.Response:
        """Return the current Worker telemetry snapshot."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        telemetry_obs = getattr(self.agent_loop, "telemetry", None)
        data = telemetry_obs.to_dict() if telemetry_obs else {"is_active": False, "status_label": "Idle"}
        return web.json_response({"ok": True, "telemetry": data})

    async def _handle_intercom_history(self, request: web.Request) -> web.Response:
        """Retrieve recent Intercom messages for a conversation."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        conv = request.query.get("conversation_id", "").strip() or str(getattr(self.agent_loop, "active_conversation_id", "") or "")
        store = getattr(self.agent_loop, "conversation_store", None)
        messages = []
        if store and conv and hasattr(store, "get_intercom_messages"):
            try:
                messages = store.get_intercom_messages(conv, limit=50)
            except Exception:
                pass
        return web.json_response({"ok": True, "conversation_id": conv, "messages": messages})

    def _dispatch_intercom_turn(self, text: str, conv_id: Optional[str] = None):
        """Handle concurrent Intercom dialogue pass on a background thread."""
        if not self.agent_loop:
            return
        store = getattr(self.agent_loop, "conversation_store", None)
        cid = conv_id or str(getattr(self.agent_loop, "active_conversation_id", "") or "")
        if not cid and store and hasattr(store, "get_or_create_active_conversation_id"):
            cid = store.get_or_create_active_conversation_id()

        logger.info("Gateway Intercom processing turn: '%s' (conv=%s)", text, cid)

        msg_id = ""
        if store and cid and hasattr(store, "add_intercom_message"):
            try:
                msg_id = store.add_intercom_message(cid, "USER", text)
            except Exception as e:
                logger.warning("Could not persist user intercom message in store: %s", e)

        user_msg_id = msg_id or str(uuid.uuid4())
        # Broadcast user intercom message immediately
        self.broadcast_event(
            "intercom_message",
            {
                "conversation_id": cid,
                "message": {
                    "id": user_msg_id,
                    "role": "user",
                    "content": text,
                    "thread": "intercom",
                    "conversation_id": cid,
                    "timestamp": int(time.time() * 1000),
                }
            },
        )
        ui = self._desktop_ui
        if ui is not None and hasattr(ui, "signal_chat_intercom_message"):
            active_cid = str(getattr(self.agent_loop, "active_conversation_id", "") or "")
            if not cid or not active_cid or cid == active_cid:
                try:
                    ui.signal_chat_intercom_message.emit("user", text, user_msg_id)
                except Exception:
                    pass

        def worker():
            try:
                if not hasattr(self, "_intercom_session") or self._intercom_session is None:
                    from eidos.voice.intercom import IntercomSession
                    self._intercom_session = IntercomSession(
                        model_client=self.agent_loop.model,
                        conversation_store=store,
                        telemetry=getattr(self.agent_loop, "telemetry", None),
                        steering_callback=getattr(self.agent_loop, "steer_task", None),
                    )
                logger.info("Intercom generating reply for: '%s'...", text[:50])
                reply = self._intercom_session.send_message(
                    text,
                    conversation_id=cid,
                    persist_user=not bool(msg_id),
                )
                logger.info("Intercom reply generated (%d chars)", len(reply) if reply else 0)
                if reply:
                    asst_msg_id = str(uuid.uuid4())
                    self.broadcast_event(
                        "intercom_message",
                        {
                            "conversation_id": cid,
                            "message": {
                                "id": asst_msg_id,
                                "role": "assistant",
                                "content": reply,
                                "thread": "intercom",
                                "conversation_id": cid,
                                "timestamp": int(time.time() * 1000),
                            }
                        },
                    )
                    if ui is not None and hasattr(ui, "signal_chat_intercom_message"):
                        active_cid = str(getattr(self.agent_loop, "active_conversation_id", "") or "")
                        if not cid or not active_cid or cid == active_cid:
                            try:
                                ui.signal_chat_intercom_message.emit("assistant", reply, asst_msg_id)
                            except Exception:
                                pass
            except Exception as exc:
                logger.error("Gateway Intercom turn error: %s", exc, exc_info=True)

        threading.Thread(target=worker, name="gw-intercom-turn", daemon=True).start()

    async def _handle_edit_retry(self, request: web.Request) -> web.Response:
        """Rewind to a user turn and run the edited or original prompt again."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            prompt = str(data.get("prompt", "")).strip()
            message_id = str(data.get("id") or data.get("message_id") or "").strip()
            message_index = self._coerce_message_index(data.get("message_index"))
            conv = str(data.get("conversation_id") or "").strip()
            if not prompt:
                return web.json_response({"ok": False, "error": "Empty prompt"}, status=400)
            ok = self.edit_and_retry(
                prompt,
                message_id=message_id,
                message_index=message_index,
                conversation_id=conv,
            )
            if not ok:
                reason = getattr(self, "_edit_retry_error", "") or "Could not retry that message"
                return web.json_response({"ok": False, "error": reason}, status=409)
            _cid, title, messages = self.get_active_conversation_info()
            return web.json_response({
                "ok": True,
                "title": title,
                "messages": messages,
            })
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_stop(self, request: web.Request) -> web.Response:
        """Stop active task and voice speech gracefully."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        conv = ""
        try:
            data = await request.json()
            if isinstance(data, dict):
                conv = str(data.get("conversation_id") or "").strip()
        except Exception:
            conv = ""
        self.stop_task(conv or None)
        return web.json_response({"ok": True, "message": "Task stopped"})

    async def _handle_kill(self, request: web.Request) -> web.Response:
        """Trigger emergency stop."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        self.trigger_kill()
        return web.json_response({"ok": True, "message": "Kill switch triggered"})

    async def _handle_reset(self, request: web.Request) -> web.Response:
        """Reset emergency stop."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        self.reset_kill()
        return web.json_response({"ok": True, "message": "Kill switch reset"})

    async def _handle_consolidate_memory(self, request: web.Request) -> web.Response:
        """Trigger on-demand episodic memory consolidation."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        force = False
        try:
            if request.can_read_body:
                data = await request.json()
                if isinstance(data, dict):
                    force = bool(data.get("force", False))
        except Exception:
            pass

        consolidator = getattr(self.agent_loop, "consolidator", None)
        if not consolidator:
            return web.json_response({
                "ok": False,
                "error": "Episodic consolidator is not enabled or available in AgentLoop.",
            }, status=400)

        loop = asyncio.get_running_loop()
        try:
            report = await loop.run_in_executor(None, lambda: consolidator.run_consolidation(force=force))
            report_data = report.model_dump()
            self.broadcast_event("memory_consolidated", report_data)
            return web.json_response({
                "ok": True,
                "report": report_data,
            })
        except Exception as e:
            logger.error("Error running consolidation via API: %s", e)
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_open_link(self, request: web.Request) -> web.Response:
        """Open a URL or local file path on the host desktop."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            target = str(data.get("target") or data.get("url") or data.get("path") or "").strip()
            if not target:
                return web.json_response({"ok": False, "error": "Missing target"}, status=400)

            from eidos.ui.chat import open_chat_link
            opened = open_chat_link(target)
            return web.json_response({"ok": opened, "target": target})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_speak(self, request: web.Request) -> web.Response:
        """Vocalize message through Kokoro TTS."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        try:
            data = await request.json()
            message = str(data.get("message", "")).strip()
            voice = data.get("voice")
            if not message:
                return web.json_response({"ok": False, "error": "Empty message"}, status=400)

            ok = self.speak_message(message, voice=voice)
            if ok:
                return web.json_response({"ok": True, "spoken": message})
            return web.json_response({"ok": False, "error": "Voice subsystem unavailable"}, status=400)
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    def _tts_provider_object(self):
        """The configured TTS engine, even when a cached health probe says it is down."""
        voice_mgr = getattr(self.agent_loop, "voice", None)
        if not voice_mgr:
            return None
        return getattr(voice_mgr, "tts_provider", None) or getattr(voice_mgr, "tts", None)

    def _get_tts_provider(self):
        tts = self._tts_provider_object()
        if not tts or not getattr(tts, "is_available", False):
            return None
        return tts

    def _cancel_live_tts_owner(self, owner: str) -> None:
        """Stop only the Kokoro stream owned by this live web session."""
        tts = self._tts_provider_object()
        if tts is None or not owner:
            return
        cancel = getattr(tts, "cancel_synth_owner", None) or getattr(tts, "cancel_owner", None)
        if not callable(cancel):
            return
        try:
            cancel(owner)
        except Exception:
            logger.debug("Could not cancel live TTS for %s", owner, exc_info=True)

    def _get_stt_provider(self):
        voice_mgr = getattr(self.agent_loop, "voice", None)
        if not voice_mgr:
            return None
        stt = getattr(voice_mgr, "stt_provider", None) or getattr(voice_mgr, "stt", None)
        if not stt or not getattr(stt, "is_available", False):
            return None
        return stt

    @staticmethod
    def _stt_uses_local_gpu(stt: Any) -> bool:
        if hasattr(stt, "base_url"):
            return False
        inner = getattr(stt, "stt", None) or stt
        device = str(getattr(inner, "device", "cpu") or "cpu").strip().lower()
        return device == "cuda"

    def _kokoro_tts(self):
        return self._get_tts_provider()

    def _stream_live_speech(self, text: str, voice: Optional[str], speed: Optional[float], owner: Optional[str] = None):
        tts = self._tts_provider_object()
        if not tts:
            raise RuntimeError("TTS provider is not available on host")
        refresh = getattr(tts, "refresh_availability", None)
        if callable(refresh):
            refresh()
        return tts.synthesize_stream(text, voice=voice, speed=speed, owner=owner)

    async def _handle_tts_live_post(self, request: web.Request) -> web.Response:
        """Attach reply text to a live playback session the phone already opened."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        session_id = request.match_info.get("session_id", "")
        if not valid_session_id(session_id):
            return web.json_response({"ok": False, "error": "Invalid session"}, status=400)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON body"}, status=400)
        text = str(data.get("text") or "").strip()
        if not text:
            return web.json_response({"ok": False, "error": "Missing or empty 'text'"}, status=400)
        if len(text) > MAX_TEXT_CHARS:
            return web.json_response({"ok": False, "error": "Text is too long to speak"}, status=400)
        voice = data.get("voice")
        speed = None
        if data.get("speed") is not None:
            try:
                speed = float(data["speed"])
            except (TypeError, ValueError):
                return web.json_response({"ok": False, "error": "Invalid speed"}, status=400)
        session = self.live_tts.get_or_create(session_id)
        if self._tts_provider_object() is None:
            session.fail("TTS provider is not available on host")
            return web.json_response({"ok": False, "error": "TTS provider is not available on host"}, status=503)
        title = " ".join(text.split())
        if len(title) > 80:
            title = title[:77] + "…"
        session.submit(text, voice if isinstance(voice, str) else None, speed, title or "EidosBot")
        self.live_tts.ensure_started(session, self._stream_live_speech)
        return web.json_response({"ok": True, "id": session_id})

    async def _handle_tts_live_get(self, request: web.Request) -> web.Response:
        """Stream one WAV. The phone's audio element owns this response, including while the screen is off."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        session_id = request.match_info.get("session_id", "")
        if not valid_session_id(session_id):
            return web.json_response({"ok": False, "error": "Invalid session"}, status=400)
        if self._tts_provider_object() is None:
            session = self.live_tts.get_or_create(session_id)
            session.fail("TTS provider is not available on host")
            return web.json_response({"ok": False, "error": "TTS provider is not available on host"}, status=503)
        session = self.live_tts.get_or_create(session_id)
        self.live_tts.ensure_started(session, self._stream_live_speech)
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "audio/wav",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
        await response.prepare(request)
        offset = 0
        try:
            while True:
                chunk = await asyncio.to_thread(session.wait_chunk, offset, 16384)
                if not chunk:
                    break
                offset += len(chunk)
                await response.write(chunk)
                await response.drain()
        except asyncio.CancelledError:
            # The phone player dropped this response. Synthesis keeps recording so
            # pause, seek, and replay can use the saved WAV.
            logger.info("Live TTS listener disconnected; recording continues")
            raise
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            logger.info("Live TTS listener disconnected; recording continues")
            return response
        except Exception as exc:
            logger.warning("Live TTS stream closed: %s", exc)
            return response
        try:
            await response.write_eof()
        except Exception:
            logger.info("Live TTS listener closed after the recording was sent")
        return response

    async def _handle_tts_live_meta(self, request: web.Request) -> web.Response:
        """Cue points and duration for 5-second and per-chunk seeking."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        session_id = request.match_info.get("session_id", "")
        session = self.live_tts.get(session_id) if valid_session_id(session_id) else None
        if session is None:
            return web.json_response({"ok": False, "error": "Session not found"}, status=404)
        return web.json_response(session.meta())

    async def _handle_tts_live_file(self, request: web.Request) -> web.Response:
        """Saved WAV for the current read-aloud, including audio recorded so far."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        session_id = request.match_info.get("session_id", "")
        session = self.live_tts.get(session_id) if valid_session_id(session_id) else None
        if session is None:
            return web.json_response({"ok": False, "error": "Session not found"}, status=404)

        # If audio is currently generating, wait briefly (up to 3s) for first chunk to be synthesized
        if len(session._buf) <= 44 and not session.complete and not session.error:
            for _ in range(30):
                await asyncio.sleep(0.1)
                if len(session._buf) > 44 or session.complete or session.error:
                    break

        blob = session.wav_bytes()
        if len(blob) <= 44:
            return web.json_response({"ok": False, "error": "Audio is still being generated"}, status=409)
        start, end = 0, len(blob) - 1
        status = 200
        range_header = request.headers.get("Range", "")
        if range_header.startswith("bytes=") and len(blob) > 0:
            spec = range_header[6:].split(",", 1)[0].strip()
            left, _, right = spec.partition("-")
            try:
                start = int(left) if left else 0
                end = int(right) if right else len(blob) - 1
            except ValueError:
                start, end = 0, len(blob) - 1
            start = max(0, min(start, len(blob) - 1))
            end = max(start, min(end, len(blob) - 1))
            status = 206
        body = blob[start : end + 1] if blob else b""
        headers = {
            "Content-Type": "audio/wav",
            "Accept-Ranges": "bytes",
            "Cache-Control": "no-store",
            "Content-Length": str(len(body)),
            "X-Tts-Complete": "1" if session.complete else "0",
        }
        if status == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{len(blob)}"
        return web.Response(status=status, body=body, headers=headers)

    async def _handle_tts_live_delete(self, request: web.Request) -> web.Response:
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        session_id = request.match_info.get("session_id", "")
        session = self.live_tts.remove(session_id) if valid_session_id(session_id) else None
        if session is not None:
            session.cancel()
            self._cancel_live_tts_owner(session_id)
        return web.json_response({"ok": True})

    async def _handle_voices(self, request: web.Request) -> web.Response:
        """Return available TTS voices from the active provider."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        tts = self._get_tts_provider()
        current_default = getattr(tts, "default_voice", DEFAULT_VOICE_ID) if tts else DEFAULT_VOICE_ID
        voices = tts.list_voices() if tts and hasattr(tts, "list_voices") else list_voices()
        return web.json_response({
            "ok": True,
            "default_voice": current_default,
            "voices": voices,
            "provider": type(tts).__name__ if tts else None,
        })

    async def _handle_stt(self, request: web.Request) -> web.Response:
        """Transcribe uploaded audio (WAV, WEBM, OGG, MP4) using the active STT provider."""
        if not self._verify_auth(request):
            logger.warning("Gateway /api/stt: unauthorized request")
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        stt = self._get_stt_provider()
        if not stt:
            logger.warning("Gateway /api/stt: no active/available STT provider on host")
            return web.json_response({"ok": False, "error": "Speech-to-text is not available on host"}, status=503)
        if self._stt_uses_local_gpu(stt) and self._local_work_in_progress():
            logger.info("Gateway /api/stt: blocked (409) because local GPU work is in progress")
            return web.json_response({"ok": False, "error": self._local_work_message()}, status=409)

        audio_bytes = b""
        part_filename = ""
        content_type = request.content_type or ""

        if "multipart/form-data" in content_type:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name in ("audio", "file"):
                    part_filename = part.filename or ""
                    audio_bytes = await part.read()
                    break
        else:
            audio_bytes = await request.read()

        if not audio_bytes:
            logger.warning("Gateway /api/stt: empty audio payload (content_type=%s)", content_type)
            return web.json_response({"ok": False, "error": "Empty audio data received"}, status=400)

        logger.info(
            "Gateway /api/stt: received %d bytes (content_type=%s, provider=%s)",
            len(audio_bytes),
            content_type,
            type(stt).__name__,
        )

        # Pick an extension matching the uploaded audio container so ffmpeg demuxes cleanly
        ct_lower = content_type.lower()
        fn_lower = part_filename.lower()
        if fn_lower.endswith((".webm", ".ogg", ".mp4", ".m4a", ".wav")):
            in_suffix = os.path.splitext(fn_lower)[1]
        elif "webm" in ct_lower:
            in_suffix = ".webm"
        elif "ogg" in ct_lower:
            in_suffix = ".ogg"
        elif "mp4" in ct_lower or "m4a" in ct_lower:
            in_suffix = ".mp4"
        elif "wav" in ct_lower:
            in_suffix = ".wav"
        else:
            in_suffix = ".tmp"

        in_path = None
        wav_path = None
        loop = asyncio.get_running_loop()

        try:
            with tempfile.NamedTemporaryFile(suffix=in_suffix, delete=False) as tf:
                tf.write(audio_bytes)
                in_path = tf.name

            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                wav_path = tf.name

            voice_mgr = getattr(self.agent_loop, "voice", None)

            def _convert_and_transcribe():
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-i", in_path,
                    "-ar", "16000",
                    "-ac", "1",
                    "-c:a", "pcm_s16le",
                    wav_path,
                ]
                # Long dictation can take a while to remux into 16 kHz PCM before transcription.
                proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180)
                if proc.returncode != 0:
                    err_msg = proc.stderr.decode("utf-8", errors="replace")[:300]
                    raise RuntimeError(f"Audio conversion failed: {err_msg}")
                if not os.path.exists(wav_path) or os.path.getsize(wav_path) <= 44:
                    raise RuntimeError("Converted audio contained no speech samples")
                stt_turn_fn = getattr(voice_mgr, "stt_turn", None) if voice_mgr else None
                if callable(stt_turn_fn):
                    with stt_turn_fn():
                        return stt.transcribe(wav_path)
                return stt.transcribe(wav_path)

            transcribed = await loop.run_in_executor(None, _convert_and_transcribe)
            logger.info(
                "Gateway /api/stt: transcribed %d chars via %s",
                len(transcribed or ""),
                type(stt).__name__,
            )
            return web.json_response({"ok": True, "text": transcribed, "provider": type(stt).__name__})
        except Exception as exc:
            logger.error("STT transcription error: %s", exc)
            return web.json_response({"ok": False, "error": f"Transcription failed: {exc}"}, status=500)
        finally:
            for p in (in_path, wav_path):
                if p and os.path.exists(p):
                    try:
                        os.remove(p)
                    except Exception:
                        pass

    async def _handle_get_confirmations(self, request: web.Request) -> web.Response:
        """Return all active confirmation requests."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        with self._confirm_lock:
            items = []
            for cid, c in self._pending_confirmations.items():
                items.append({
                    "id": cid,
                    "action_type": c["action_type"],
                    "details": c["details"],
                    "risk_level": c["risk_level"],
                    "reason": c["reason"],
                    "timestamp": c["timestamp"],
                })
            return web.json_response({"ok": True, "confirmations": items})

    async def _handle_post_confirmation(self, request: web.Request) -> web.Response:
        """Approve or deny a pending confirmation."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        cid = request.match_info.get("id", "")
        data = await request.json()
        approved = bool(data.get("approved", False))
        allowlist = bool(data.get("allowlist", False))

        resolved = self.resolve_confirmation(cid, approved=approved, allowlist=allowlist)
        if not resolved:
            return web.json_response({"ok": False, "error": f"Confirmation '{cid}' not found or already resolved"}, status=404)

        return web.json_response({"ok": True, "approved": approved, "allowlist": allowlist})

    # =========================================================================
    # Shared files (web app view / download / upload)
    # =========================================================================

    def _active_conversation_id(self) -> str:
        raw = getattr(self.agent_loop, "active_conversation_id", None)
        return str(raw) if raw else ""

    def _shared_files_for(self, conversation_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Public file records for one conversation. None means the active conversation."""
        if conversation_id is None:
            conversation_id = self._active_conversation_id()
        return self.files.list_records(str(conversation_id or ""))

    def _on_file_shared(self, record: Dict[str, Any]):
        """Tell connected web clients a file is ready. The bytes stay on GET /api/files/{id}."""
        if record.get("already_shared"):
            return
        payload = {key: value for key, value in record.items() if key != "already_shared"}
        self.broadcast_event("file_shared", {"file": payload})
        self.broadcast_event("log", {"message": f"Shared file with web app: {payload.get('name')}"})

    def _maybe_share_tool_file(self, tool_name: str, result: Any) -> None:
        """Hand the web app a file the agent just downloaded or opened on the desktop."""
        if tool_name not in ("download_file", "open_in_browser"):
            return
        if not isinstance(result, dict) or not result.get("success"):
            return
        path = result.get("path")
        if not path or not os.path.isfile(os.path.expanduser(str(path))):
            return
        note = "Downloaded file" if tool_name == "download_file" else "Opened on the desktop"
        try:
            self.files.register(
                str(path),
                direction="bot",
                conversation_id=self._active_conversation_id(),
                note=note,
            )
        except Exception as exc:
            logger.debug("Could not share %s result with the web app: %s", tool_name, exc)

    async def _handle_list_files(self, request: web.Request) -> web.Response:
        """List files shared with the active conversation, or a conversation id query."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        conv_id = request.query.get("conversation_id")
        if conv_id is None:
            conv_id = self._active_conversation_id()
        return web.json_response({
            "ok": True,
            "conversation_id": conv_id,
            "files": self.files.list_records(str(conv_id or "")),
        })

    async def _handle_get_file(self, request: web.Request) -> web.Response:
        """Stream one registered file. Add ?download=1 to force a download."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)
        file_id = request.match_info.get("file_id", "")
        record = self.files.get(file_id)
        path = self.files.resolve_path(file_id)
        if not record or path is None:
            return web.json_response({"ok": False, "error": "File not found"}, status=404)
        if not path.is_file():
            return web.json_response({"ok": False, "error": "File is no longer on disk"}, status=404)
        download = request.query.get("download", "").lower() in ("1", "true", "yes")
        want_text = request.query.get("text", "").lower() in ("1", "true", "yes") or request.query.get("format") == "text"
        if want_text:
            if is_preview_document(str(path), str(record.get("mime") or "")):
                try:
                    extracted = await asyncio.to_thread(extract_document_text, path)
                except DocumentPreviewError as exc:
                    return web.json_response({"ok": False, "error": str(exc)}, status=422)
                except Exception as exc:
                    logger.debug("Document text extraction failed for %s: %s", path, exc)
                    return web.json_response({"ok": False, "error": f"Could not read this document: {exc}"}, status=500)
                if not extracted.strip():
                    return web.json_response({"ok": False, "error": "Could not extract text from this document"}, status=422)
                return web.Response(
                    text=extracted,
                    content_type="text/plain",
                    charset="utf-8",
                    headers={"Cache-Control": "no-cache"},
                )
            else:
                try:
                    content = await asyncio.to_thread(path.read_text, encoding="utf-8", errors="replace")
                    return web.Response(
                        text=content,
                        content_type="text/plain",
                        charset="utf-8",
                        headers={"Cache-Control": "no-cache"},
                    )
                except Exception as exc:
                    logger.debug("Text read failed for %s: %s", path, exc)
                    return web.json_response({"ok": False, "error": f"Could not read file text: {exc}"}, status=500)

        headers = {
            "Content-Disposition": content_disposition(str(record.get("name") or path.name), download),
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        # A stored application/octet-stream would block playback under nosniff.
        mime = guess_mime(str(path))
        stored = str(record.get("mime") or "")
        if stored and stored != "application/octet-stream":
            mime = stored
        if mime and mime != "application/octet-stream":
            headers["Content-Type"] = mime
        return web.FileResponse(path, headers=headers)

    def _open_shared_file(self, request: web.Request) -> tuple[Optional[web.Response], Optional[Path]]:
        """Auth and resolve a shared file. The response is set when the request should stop."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401), None
        file_id = request.match_info.get("file_id", "")
        record = self.files.get(file_id)
        path = self.files.resolve_path(file_id)
        if not record or path is None:
            return web.json_response({"ok": False, "error": "File not found"}, status=404), None
        if not path.is_file():
            return web.json_response({"ok": False, "error": "File is no longer on disk"}, status=404), None
        if not is_preview_document(str(path), str(record.get("mime") or record.get("name") or "")):
            return web.json_response({"ok": False, "error": "This file cannot be previewed as a document"}, status=415), None
        return None, path

    async def _handle_file_preview_info(self, request: web.Request) -> web.Response:
        """Page count for a PDF, DOCX, or ODT preview."""
        error, path = self._open_shared_file(request)
        if error is not None or path is None:
            return error or web.json_response({"ok": False, "error": "File not found"}, status=404)
        try:
            pages = await asyncio.to_thread(document_page_count, path)
        except DocumentPreviewError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=422)
        except Exception as exc:
            logger.warning("Document preview failed for %s: %s", path, exc)
            return web.json_response({"ok": False, "error": "Could not prepare this document preview"}, status=500)
        return web.json_response({"ok": True, "pages": pages})

    async def _handle_file_preview_page(self, request: web.Request) -> web.Response:
        """One rendered page of a PDF, DOCX, or ODT file."""
        error, path = self._open_shared_file(request)
        if error is not None or path is None:
            return error or web.json_response({"ok": False, "error": "File not found"}, status=404)
        try:
            page = int(request.match_info.get("page", "0"))
        except ValueError:
            return web.json_response({"ok": False, "error": "Invalid page"}, status=400)
        try:
            png = await asyncio.to_thread(render_document_page, path, page)
        except DocumentPreviewError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=422)
        except Exception as exc:
            logger.warning("Document page render failed for %s page %s: %s", path, page, exc)
            return web.json_response({"ok": False, "error": "Could not render this page"}, status=500)
        return web.Response(
            body=png,
            content_type="image/png",
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def _handle_upload_files(self, request: web.Request) -> web.Response:
        """Accept files from the web app, save them, and start a task that can read them."""
        if not self._verify_auth(request):
            return web.json_response({"ok": False, "error": "Unauthorized"}, status=401)

        content_type = request.content_type or ""
        if "multipart/form-data" not in content_type:
            return web.json_response({"ok": False, "error": "Expected a multipart upload"}, status=400)

        message = ""
        note = ""
        saved: List[Dict[str, Any]] = []
        conv_id = self._active_conversation_id()
        try:
            reader = await request.multipart()
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name == "message":
                    message = (await part.text()).strip()
                elif part.name == "note":
                    note = (await part.text()).strip()
                elif part.name == "file":
                    data = await part.read()
                    if not data:
                        continue
                    saved.append(self.files.save_upload(
                        part.filename or "upload",
                        data,
                        conversation_id=conv_id,
                        note=note,
                    ))
        except ValueError as exc:
            return web.json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            logger.error("File upload failed: %s", exc)
            return web.json_response({"ok": False, "error": f"Upload failed: {exc}"}, status=500)

        if not saved:
            return web.json_response({"ok": False, "error": "No file was uploaded"}, status=400)

        prompt = attachment_prompt(message, saved)
        self.dispatch_task(
            prompt,
            speak_on_host=False,
            attachment_records=saved,
            attachment_text=message,
        )
        public = [{key: value for key, value in rec.items() if key != "already_shared"} for rec in saved]
        return web.json_response({"ok": True, "files": public, "prompt": prompt})

    # =========================================================================
    # Task Dispatch & Agent Controls
    # =========================================================================

    def _kill_switch_on(self) -> bool:
        switch = getattr(self.agent_loop, "kill_switch", None)
        triggered = getattr(switch, "is_triggered", None)
        if not callable(triggered):
            return False
        try:
            return bool(triggered())
        except Exception:
            return False

    def _parallel_actions(self) -> bool:
        allowed = getattr(self.agent_loop, "parallel_actions_allowed", None)
        if not callable(allowed):
            return False
        try:
            return bool(allowed())
        except Exception:
            return False

    def _running_conversation_ids(self) -> List[str]:
        listed = getattr(self.agent_loop, "running_conversation_ids", None)
        if not callable(listed):
            return []
        try:
            return [str(item) for item in listed() if item]
        except Exception:
            return []

    def _local_work_in_progress(self) -> bool:
        free = getattr(self.agent_loop, "local_machine_is_free", None)
        if not callable(free):
            return False
        try:
            return not bool(free())
        except Exception:
            return False

    def _local_work_message(self) -> str:
        return (
            "The local model is working. Speech and dictation wait until it finishes. "
            "A cloud API can speak, dictate, and run another conversation at the same time."
        )

    def _activity_meta(self, conversation_id: str = "") -> Dict[str, Any]:
        return {
            "conversation_id": conversation_id or None,
            "running_conversation_ids": self._running_conversation_ids(),
            "parallel_actions": self._parallel_actions(),
        }

    def _publish_activity(self, state: str, details: str, conversation_id: str = "") -> None:
        """Tell clients about one conversation without clearing a different conversation's task."""
        if self._kill_switch_on():
            self.current_state = "killed"
            state = "killed"
        elif self._running_conversation_ids():
            self.current_state = "thinking"
        else:
            self.current_state = state
        self.broadcast_event("status_change", {
            "state": state,
            "details": details,
            "killed": state == "killed",
            **self._activity_meta(conversation_id),
        })

    def _tag_run(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        from eidos.core.task_run import current_run

        run = current_run.get()
        if run is not None and run.conversation_id:
            payload.setdefault("conversation_id", run.conversation_id)
        payload.update(self._activity_meta(str(payload.get("conversation_id") or "")))
        return payload

    def _focus_conversation(self, ws: Optional[web.WebSocketResponse] = None) -> str:
        if ws is not None:
            focused = self._ws_focus.get(id(ws))
            if focused:
                return focused
        active = getattr(self.agent_loop, "active_conversation_id", None)
        return str(active) if active else ""

    def dispatch_task(
        self,
        prompt: str,
        speak_on_host: bool = False,
        conversation_id: Optional[str] = None,
        attachment_records: Optional[List[Dict[str, Any]]] = None,
        attachment_text: str = "",
    ):
        """Execute a user prompt asynchronously in the agent loop.

        Attachment uploads also pass their saved records: attached photos go
        to the model natively when the router is on a Meta/Chutes cloud
        model, or through the vision-notes fallback otherwise. Resolution
        happens in the worker thread so the event loop never blocks on it.
        """
        conv_id = (conversation_id or self._focus_conversation() or "").strip()
        self.current_task = prompt
        self._publish_activity("thinking", f"Task: {prompt}", conv_id)
        self.broadcast_event("log", {"message": f"Remote task requested: '{prompt}'", "conversation_id": conv_id})

        def _run():
            called_loop = False
            try:
                run_prompt = prompt
                image_parts: List[Dict[str, Any]] = []
                if attachment_records:
                    try:
                        from eidos.perception.image_input import resolve_attachment_turn

                        run_prompt, image_parts = resolve_attachment_turn(
                            getattr(self.agent_loop, "router", None),
                            attachment_records,
                            attachment_text,
                        )
                    except Exception as exc:
                        logger.warning("Gateway attached image viewing failed: %s", exc)
                        image_parts = []
                # If agent_loop supports speak_summary, pass speak_on_host so remote tasks don't blare on host PC
                run_task_fn = getattr(self.agent_loop, "run_task", None)
                if callable(run_task_fn):
                    import inspect
                    try:
                        sig = inspect.signature(run_task_fn)
                        params = sig.parameters
                        has_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                        kwargs = {}
                        if "speak_summary" in params or has_kwargs:
                            kwargs["speak_summary"] = speak_on_host
                        if conv_id and ("conversation_id" in params or has_kwargs):
                            kwargs["conversation_id"] = conv_id
                        if image_parts and ("image_parts" in params or has_kwargs):
                            kwargs["image_parts"] = image_parts
                        res = run_task_fn(run_prompt, **kwargs) if kwargs else run_task_fn(run_prompt)
                    except (ValueError, TypeError):
                        res = run_task_fn(prompt)
                    called_loop = True
                else:
                    res = {"success": False, "summary": "No agent loop available"}

                summary = res.get("summary", "Done") if isinstance(res, dict) else str(res)
                stopped = bool(res.get("stopped")) if isinstance(res, dict) else False
                busy = bool(res.get("busy")) if isinstance(res, dict) else False
                if busy:
                    self._publish_activity("idle", summary, conv_id)
                    self.broadcast_event("error", {"error": summary, "conversation_id": conv_id})
                    return

                if self._kill_switch_on():
                    self._publish_activity("killed", summary, conv_id)
                elif stopped:
                    summary = "Task stopped by user."
                    self._publish_activity("idle", summary, conv_id)
                else:
                    self._publish_activity("idle", summary, conv_id)

                self.broadcast_event("log", {"message": f"Task completed: {summary}", "conversation_id": conv_id})
                # run_task already emits on_task_finish, which is the one reply for this turn.
                if not called_loop:
                    self.broadcast_event("task_finished", {
                        "summary": summary,
                        "success": False,
                        "conversation_id": conv_id,
                    })
            except Exception as e:
                if self._kill_switch_on():
                    self._publish_activity("killed", str(e), conv_id)
                else:
                    self._publish_activity("error", str(e), conv_id)

                self.broadcast_event("log", {"message": f"Task error: {e}", "conversation_id": conv_id})
                self.broadcast_event("task_finished", {
                    "summary": str(e),
                    "success": False,
                    "conversation_id": conv_id,
                })

        threading.Thread(target=_run, daemon=True, name="GatewayTaskWorker").start()

    def stop_task(self, conversation_id: Optional[str] = None):
        """Stop one conversation's task without engaging the emergency kill switch.

        A stop while that conversation is idle must not emit another finish event.
        That event was replacing a reply that had already been delivered when
        the user only wanted speech playback to end. Cloud mode leaves speech
        playing so a previous response can keep being read.
        """
        conv_id = (conversation_id or self._focus_conversation() or "").strip()
        running = self._running_conversation_ids()
        if conv_id:
            if conv_id not in running:
                return
        elif not running:
            return
        cancel = getattr(self.agent_loop, "cancel_task", None)
        if callable(cancel):
            try:
                cancel(conv_id or None)
            except Exception as e:
                logger.error("Error in agent_loop.cancel_task: %s", e)
        if not self._parallel_actions() and hasattr(self.agent_loop, "voice") and self.agent_loop.voice:
            try:
                self.agent_loop.voice.stop_speaking()
            except Exception:
                pass
        self._abandon_pending_confirmations()

        if self._kill_switch_on():
            self._publish_activity("killed", "Task stopped (Kill switch active)", conv_id)
        else:
            self._publish_activity("idle", "Task stopped by user", conv_id)

        self.broadcast_event("task_finished", {
            "summary": "Task stopped by user.",
            "success": False,
            "conversation_id": conv_id,
            **self._activity_meta(conv_id),
        })
        self.broadcast_event("log", {"message": "Active task stopped by user.", "conversation_id": conv_id})

    def trigger_kill(self):
        """Trigger emergency stop: trip kill switch, halt active loop task, and silence voice."""
        if hasattr(self.agent_loop, "kill_switch") and self.agent_loop.kill_switch:
            self.agent_loop.kill_switch.trigger()
        cancel_all = getattr(self.agent_loop, "cancel_all_tasks", None)
        cancel_one = getattr(self.agent_loop, "cancel_task", None)
        try:
            if callable(cancel_all):
                cancel_all()
            elif callable(cancel_one):
                cancel_one()
        except Exception as e:
            logger.error("Error cancelling task on kill: %s", e)
        if hasattr(self.agent_loop, "voice") and self.agent_loop.voice:
            try:
                self.agent_loop.voice.stop_speaking()
            except Exception:
                pass
        self._abandon_pending_confirmations()

        self._publish_activity("killed", "Emergency stop tripped remotely!", "")
        self.broadcast_event("task_finished", {
            "summary": "Emergency stop tripped remotely!",
            "success": False,
            **self._activity_meta(""),
        })
        self.broadcast_event("log", {"message": "EMERGENCY KILL SWITCH TRIPPED!"})

    def reset_kill(self):
        """Reset emergency stop."""
        if hasattr(self.agent_loop, "kill_switch") and self.agent_loop.kill_switch:
            self.agent_loop.kill_switch.reset()
        self._publish_activity("idle", "Emergency stop reset", self._focus_conversation())
        self.broadcast_event("log", {"message": "Emergency stop reset."})

    def speak_message(self, message: str, voice: Optional[str] = None) -> bool:
        """Vocalize a message via Kokoro TTS."""
        if self._local_work_in_progress():
            self.broadcast_event("log", {"message": self._local_work_message()})
            return False
        if hasattr(self.agent_loop, "voice") and self.agent_loop.voice:
            try:
                self.agent_loop.voice.speak(message, voice=voice, blocking=False)
                return True
            except Exception as e:
                logger.error("Error vocalizing message: %s", e)
        return False

    def start_new_chat(self, title: str = "New Chat") -> str:
        """Create a fresh conversation thread in agent loop and inform all clients."""
        conv_id = ""
        if hasattr(self.agent_loop, "start_new_conversation") and callable(self.agent_loop.start_new_conversation):
            try:
                conv_id = self.agent_loop.start_new_conversation(title=title)
            except Exception as e:
                logger.error("Error in agent_loop.start_new_conversation: %s", e)
        elif hasattr(self.agent_loop, "clear_history") and callable(self.agent_loop.clear_history):
            self.agent_loop.clear_history()

        self.broadcast_event("log", {"message": f"Started new conversation: '{title}'"})
        return conv_id

    def switch_conversation(self, conv_id: str) -> bool:
        """Switch active conversation in agent loop and broadcast to clients."""
        if hasattr(self.agent_loop, "switch_conversation") and callable(self.agent_loop.switch_conversation):
            try:
                ok = self.agent_loop.switch_conversation(conv_id)
                if ok:
                    _cid, title, _msgs = self.get_active_conversation_info()
                    self.broadcast_event("log", {"message": f"Switched conversation to: '{title}'"})
                    return True
            except Exception as e:
                logger.error("Error in agent_loop.switch_conversation: %s", e)
        return False

    def clear_conversation(self):
        """Clear conversation history and inform clients."""
        if hasattr(self.agent_loop, "clear_history") and callable(self.agent_loop.clear_history):
            try:
                self.agent_loop.clear_history()
            except Exception as e:
                logger.debug("Error in agent_loop.clear_history: %s", e)
        if hasattr(self.agent_loop, "conversation_history") and isinstance(self.agent_loop.conversation_history, list):
            self.agent_loop.conversation_history.clear()

        self.broadcast_event("conversation_cleared", {})
        self.broadcast_event("log", {"message": "Active conversation history cleared."})

    @staticmethod
    def _coerce_message_index(value: Any) -> Optional[int]:
        """Accept a JSON message index from the web client."""
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.strip().lstrip("-").isdigit():
            return int(value.strip())
        return None

    @staticmethod
    def _user_turn_index(
        messages: List[Dict[str, Any]],
        message_id: str = "",
        message_index: Optional[int] = None,
        prompt: str = "",
    ) -> Optional[int]:
        """Find the user turn an edit or retry should start from."""

        def is_user(index: int) -> bool:
            return str(messages[index].get("role") or "").lower() == "user"

        def previous_user(start: int) -> Optional[int]:
            for cursor in range(start, -1, -1):
                if is_user(cursor) and str(messages[cursor].get("content") or "").strip():
                    return cursor
            return None

        if message_id:
            for index, message in enumerate(messages):
                if str(message.get("id") or "") != message_id:
                    continue
                if is_user(index):
                    return index
                return previous_user(index - 1)

        if isinstance(message_index, int) and 0 <= message_index < len(messages):
            if is_user(message_index):
                return message_index
            return previous_user(message_index - 1)

        wanted = prompt.strip()
        if not wanted:
            return None
        matches = [
            index
            for index, message in enumerate(messages)
            if is_user(index) and str(message.get("content") or "").strip() == wanted
        ]
        if not matches:
            return None
        return matches[-1]

    def _replace_history_from_store(self, conv_id: str) -> None:
        """Rebuild in-memory turns after the stored conversation was rewound."""
        history = getattr(self.agent_loop, "conversation_history", None)
        if not isinstance(history, list):
            return
        store = getattr(self.agent_loop, "conversation_store", None)
        history.clear()
        if not store or not callable(getattr(store, "get_messages", None)):
            return
        raw = store.get_messages(conv_id)
        if not isinstance(raw, list):
            return
        for item in raw:
            if not isinstance(item, dict):
                continue
            role = str(item.get("role") or "").lower()
            if role in ("user", "assistant"):
                history.append({"role": role, "content": str(item.get("content") or "")})

    def edit_and_retry(
        self,
        prompt: str,
        message_id: str = "",
        message_index: Optional[int] = None,
        conversation_id: str = "",
    ) -> bool:
        """Drop a user turn and everything after it, then run the prompt again."""
        prompt = (prompt or "").strip()
        if not prompt:
            return self._fail_edit_retry("Nothing to retry.")

        if self.current_state == "killed" or self._kill_switch_on():
            return self._fail_edit_retry("Reset the emergency stop before retrying.")

        requested = (conversation_id or self._focus_conversation() or "").strip()
        active_id = str(getattr(self.agent_loop, "active_conversation_id", "") or "")
        conv_key = requested or active_id
        running = self._running_conversation_ids()
        if conv_key and conv_key in running:
            return self._fail_edit_retry(
                "This conversation is still working. Stop it before editing that prompt."
            )
        if running and not self._parallel_actions():
            return self._fail_edit_retry(self._local_work_message())

        conv_id, title, messages = self._conversation_snapshot(conv_key or None)
        cut = self._user_turn_index(
            messages,
            message_id=message_id,
            message_index=message_index,
            prompt=prompt,
        )
        if cut is None:
            return self._fail_edit_retry("Could not find that message to retry.")

        target_id = str(messages[cut].get("id") or "")
        store = getattr(self.agent_loop, "conversation_store", None)
        rewound = False
        if (
            store
            and conv_id
            and target_id
            and not target_id.startswith("hist_")
            and callable(getattr(store, "delete_messages_after", None))
        ):
            try:
                deleted = int(store.delete_messages_after(conv_id, target_id, inclusive=True) or 0)
            except Exception as exc:
                logger.warning("Failed to rewind conversation for retry: %s", exc)
                deleted = 0
            if deleted > 0:
                rewound = True
                if str(conv_id or "") == active_id:
                    reloader = getattr(self.agent_loop, "reload_conversation_history", None)
                    if callable(reloader):
                        try:
                            reloader()
                        except Exception as exc:
                            logger.warning("Failed to reload conversation history: %s", exc)
                            self._replace_history_from_store(conv_id)
                    else:
                        self._replace_history_from_store(conv_id)
        elif str(conv_id or "") == active_id and isinstance(getattr(self.agent_loop, "conversation_history", None), list):
            history = self.agent_loop.conversation_history
            if 0 <= cut <= len(history):
                del history[cut:]
                rewound = True

        if not rewound:
            return self._fail_edit_retry("Could not rewind the conversation for that retry.")

        cid, cur_title, msgs = self._conversation_snapshot(conv_id)
        self.broadcast_event("conversation_changed", {
            "conversation_id": cid or conv_id,
            "title": cur_title or title,
            "messages": msgs,
            "files": self._shared_files_for(cid or conv_id),
        }, only_ws=_ws_target.get())
        self.broadcast_event("log", {"message": "Retrying from an earlier prompt.", "conversation_id": cid or conv_id})
        self.dispatch_task(prompt, conversation_id=str(cid or conv_id or ""))
        return True

    def _fail_edit_retry(self, error: str) -> bool:
        """Tell connected clients why an edit or retry did not start."""
        self._edit_retry_error = error
        self.broadcast_event("edit_retry_failed", {"error": error}, only_ws=_ws_target.get())
        return False

    # =========================================================================
    # Agent Observer Callbacks
    # =========================================================================

    def _on_agent_thought(self, thought: str):
        self.broadcast_event("thought_chunk", self._tag_run({"chunk": thought, "is_thought": True}))

    def _on_telemetry_updated(self, snapshot):
        self.broadcast_event(
            "worker_telemetry",
            {
                "telemetry": {
                    "task_id": snapshot.task_id,
                    "goal": snapshot.goal,
                    "step_number": snapshot.step_number,
                    "step_ceiling": snapshot.step_ceiling,
                    "active_tool": snapshot.active_tool,
                    "active_tool_args": snapshot.active_tool_args,
                    "latest_thought": snapshot.latest_thought,
                    "last_action_result": snapshot.last_action_result,
                    "elapsed_seconds": round(snapshot.elapsed_seconds(), 1),
                    "status_label": snapshot.status_label,
                    "is_active": snapshot.is_active,
                }
            },
        )

    def _on_agent_response(self, response: str):
        self.broadcast_event("token_chunk", self._tag_run({"chunk": response, "is_thought": False}))

    def _on_agent_tool_start(self, tool_name: str, arguments: Any):
        self.broadcast_event("tool_start", self._tag_run({"tool": tool_name, "arguments": arguments}))

    def _on_agent_tool_end(self, tool_name: str, result: Any):
        self.broadcast_event("tool_end", self._tag_run({"tool": tool_name, "result": str(result)[:500]}))
        self._maybe_share_tool_file(tool_name, result)

    def _on_agent_task_start(self, goal: str):
        self.broadcast_event("task_start", self._tag_run({"goal": goal}))

    def _on_agent_task_finish(self, summary: str, success: bool):
        from eidos.core.task_run import current_run

        run = current_run.get()
        trace = run.trace if run is not None and run.trace else (getattr(self.agent_loop, "last_turn_trace", None) or {})
        if not isinstance(trace, dict):
            trace = {}
        detail = trace.get("detail") or summary
        chat_text = detail if not success else summary
        self.broadcast_event("task_finished", self._tag_run({
            "summary": chat_text,
            "detail": detail,
            "headline": summary,
            "success": success,
            "thoughts": trace.get("thoughts") or [],
            "actions": trace.get("actions") or [],
        }))

    def _on_conversation_title_changed(self, title: str):
        self.broadcast_event(
            "conversation_title_changed",
            {
                "title": title,
                "conversation_id": str(getattr(self.agent_loop, "active_conversation_id", "") or ""),
            },
            only_ws=_ws_target.get(),
        )

    def _on_conversation_changed(self, conv_id: Optional[str] = None, title: str = "New Chat"):
        cid, cur_title, msgs = self.get_active_conversation_info()
        self.broadcast_event("conversation_changed", {
            "conversation_id": cid or conv_id,
            "title": cur_title or title,
            "messages": msgs,
            "files": self._shared_files_for(cid or conv_id),
        }, only_ws=_ws_target.get())

    def _on_agent_background_activity(self, active: bool, task: str = "", details: str = ""):
        self.background_active = bool(active)
        self.background_task = task if active else ""
        self.background_details = details if active else ""
        self.broadcast_event("background_activity", {
            "active": self.background_active,
            "task": self.background_task,
            "details": self.background_details,
        })
        if active:
            self.broadcast_event("log", {"message": f"Background activity started: {task}"})
        else:
            self.broadcast_event("log", {"message": f"Background activity finished: {task}"})

    def _on_job_focus_changed(self):
        """Observer callback when primary job focus or job manifest updates."""
        self.broadcast_job_focus()

    def get_job_focus_payload(self) -> Dict[str, Any]:
        """Construct the job_focus payload for WebSocket broadcast (PROJECT_JOBS.md Section 10)."""
        active_job = getattr(self.agent_loop, "active_job", None)
        jobs_runner = getattr(self.agent_loop, "jobs", None)

        primary_info: Optional[Dict[str, Any]] = None
        if active_job and isinstance(active_job, dict):
            identity = active_job.get("identity") or {}
            dirs = active_job.get("directories") or {}
            primary_info = {
                "job_id": str(active_job.get("job_id") or ""),
                "name": str(active_job.get("name") or active_job.get("job_name") or "Unnamed Job"),
                "phase": str(identity.get("phase") if isinstance(identity, dict) else active_job.get("phase") or "concept"),
                "status": str(active_job.get("status") or "active"),
                "path": str(dirs.get("job_dir") or dirs.get("output_dir") or ""),
            }
            if active_job.get("parent_job_id"):
                primary_info["parent_job_id"] = str(active_job.get("parent_job_id"))
                primary_info["parent_name"] = str(
                    active_job.get("parent_job_name") or active_job.get("parent_job_id")
                )

        integrations: List[Dict[str, Any]] = []
        if active_job and isinstance(active_job, dict):
            raw_ints = active_job.get("integrations") or []
            for i in raw_ints:
                if isinstance(i, dict) and i.get("name"):
                    integrations.append({"name": str(i["name"])})
                elif isinstance(i, str) and i.strip():
                    integrations.append({"name": i.strip()})
            if not integrations and active_job.get("integration"):
                integrations.append({"name": str(active_job["integration"])})

            # Check for inherited group integrations
            mcp_cfg = getattr(self.agent_loop, "mcp_config", None)
            if mcp_cfg:
                for rname in mcp_cfg.resolve_job_integrations(active_job):
                    if not any(item["name"] == rname for item in integrations):
                        integrations.append({"name": rname})

        int_focus: Optional[str] = None
        if not primary_info:
            int_focus = getattr(self.agent_loop, "active_integration_focus", None)
            if not int_focus and jobs_runner and hasattr(jobs_runner, "focus_manager"):
                int_focus = jobs_runner.focus_manager.get_integration_focus()

        running: List[Dict[str, Any]] = []
        if jobs_runner:
            active_worker_id = jobs_runner.get_active_worker_job_id()
            if active_worker_id:
                w_man = jobs_runner.load_manifest(active_worker_id)
                w_prog = (w_man.get("progress") if w_man else None) or {}
                running.append({
                    "job_id": active_worker_id,
                    "name": str((w_man.get("name") or w_man.get("job_name") or active_worker_id) if w_man else active_worker_id),
                    "status": "in_progress",
                    "completed_items": int(w_prog.get("completed_items", 0)),
                    "total_items": int(w_prog.get("total_items", 0)),
                })

        return {
            "primary": primary_info,
            "integrations": integrations,
            "integration_focus": int_focus,
            "running": running,
        }

    def broadcast_job_focus(self) -> None:
        """Broadcast current job focus state to all connected WebSocket clients."""
        self.broadcast_event("job_focus", self.get_job_focus_payload())

    async def _handle_get_job_focus(self, request: web.Request) -> web.Response:
        """GET /api/jobs/focus - return current primary job and running workers."""
        if not self._verify_auth(request):
            return web.Response(text="Unauthorized", status=401)
        return web.json_response(self.get_job_focus_payload())

    # =========================================================================
    # WebSocket Event Stream & Bidirectional Dispatch
    # =========================================================================

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        """WebSocket connection handler for live event streaming and remote commands."""
        if not self._verify_auth(request):
            return web.Response(text="Unauthorized", status=401)

        ws = web.WebSocketResponse()
        await ws.prepare(request)

        self._ws_clients.add(ws)
        logger.info("Remote gateway client connected to WebSocket (%d active)", len(self._ws_clients))

        # Send initial status
        active_cid, active_title, _ = self.get_active_conversation_info()
        self._ws_focus[id(ws)] = str(active_cid or "")
        await ws.send_json({
            "event": "status_change",
            "state": "killed" if self._kill_switch_on() else self.current_state,
            "details": self.current_task,
            "killed": self._kill_switch_on(),
            "conversation_title": active_title,
            **self._activity_meta(str(active_cid or "")),
        })

        # Send active confirmations if any
        with self._confirm_lock:
            if self._pending_confirmations:
                items = [{
                    "id": cid,
                    "action_type": c["action_type"],
                    "details": c["details"],
                    "risk_level": c["risk_level"],
                    "reason": c["reason"],
                    "timestamp": c["timestamp"],
                } for cid, c in self._pending_confirmations.items()]
                await ws.send_json({"event": "confirmations_list", "confirmations": items})

        # Send initial job focus state (PROJECT_JOBS.md Phase 13.6)
        try:
            await ws.send_json({"event": "job_focus", **self.get_job_focus_payload()})
        except Exception as e:
            logger.debug("Failed sending initial job_focus to client: %s", e)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                        msg_type = data.get("type", "")
                        if msg_type == "ping":
                            await ws.send_json({"event": "pong", "time": time.time()})
                        elif msg_type == "prompt":
                            prompt = str(data.get("prompt", "")).strip()
                            speak_host = bool(data.get("speak_on_host", False))
                            conv = str(data.get("conversation_id") or "").strip() or self._focus_conversation(ws)
                            if conv:
                                self._ws_focus[id(ws)] = conv
                            if prompt:
                                self.dispatch_task(prompt, speak_on_host=speak_host, conversation_id=conv)
                        elif msg_type in ("intercom_prompt", "send_intercom_prompt"):
                            text = str(data.get("text") or data.get("prompt") or "").strip()
                            conv = str(data.get("conversation_id") or "").strip() or self._focus_conversation(ws)
                            if text:
                                self._dispatch_intercom_turn(text, conv)
                        elif msg_type == "steer_task":
                            directive = str(data.get("directive") or "").strip()
                            ok = False
                            if directive and hasattr(self.agent_loop, "steer_task"):
                                ok = self.agent_loop.steer_task(directive)
                            await ws.send_json({"event": "steer_result", "ok": ok, "directive": directive})
                        elif msg_type == "promote_intercom_message":
                            message_id = str(data.get("message_id") or "").strip()
                            conv = str(data.get("conversation_id") or "").strip() or self._focus_conversation(ws)
                            store = getattr(self.agent_loop, "conversation_store", None)
                            if message_id and conv and store and hasattr(store, "promote_intercom_message"):
                                ok = store.promote_intercom_message(message_id, conv)
                                if ok:
                                    self._on_conversation_changed(conv)
                        elif msg_type == "edit_retry":
                            prompt = str(data.get("prompt", "")).strip()
                            message_id = str(data.get("id") or data.get("message_id") or "").strip()
                            message_index = self._coerce_message_index(data.get("message_index"))
                            conv = str(data.get("conversation_id") or "").strip() or self._focus_conversation(ws)
                            if prompt:
                                token = _ws_target.set(id(ws))
                                try:
                                    self.edit_and_retry(
                                        prompt,
                                        message_id=message_id,
                                        message_index=message_index,
                                        conversation_id=conv,
                                    )
                                finally:
                                    _ws_target.reset(token)
                        elif msg_type in ("stop", "cancel", "stop_task"):
                            conv = str(data.get("conversation_id") or "").strip() or self._focus_conversation(ws)
                            self.stop_task(conv)
                        elif msg_type == "kill":
                            self.trigger_kill()
                        elif msg_type == "reset":
                            self.reset_kill()
                        elif msg_type == "open_link":
                            target = str(data.get("target") or data.get("url") or data.get("path") or "").strip()
                            if target:
                                from eidos.ui.chat import open_chat_link
                                open_chat_link(target)
                        elif msg_type == "resolve_confirmation":
                            cid = str(data.get("id", ""))
                            approved = bool(data.get("approved", False))
                            allowlist = bool(data.get("allowlist", False))
                            self.resolve_confirmation(cid, approved=approved, allowlist=allowlist)
                        elif msg_type == "speak":
                            msg_text = str(data.get("message", "")).strip()
                            voice = data.get("voice")
                            if msg_text:
                                self.speak_message(msg_text, voice=voice)
                        elif msg_type == "clear":
                            self.clear_conversation()
                        elif msg_type == "new_chat":
                            title = str(data.get("title", "New Chat")).strip() or "New Chat"
                            token = _ws_target.set(id(ws))
                            try:
                                new_id = self.start_new_chat(title=title)
                            finally:
                                _ws_target.reset(token)
                            if new_id:
                                self._ws_focus[id(ws)] = new_id
                        elif msg_type == "switch_conversation":
                            conv_id = str(data.get("conversation_id", "")).strip()
                            if conv_id:
                                token = _ws_target.set(id(ws))
                                try:
                                    switched = self.switch_conversation(conv_id)
                                finally:
                                    _ws_target.reset(token)
                                if switched:
                                    self._ws_focus[id(ws)] = conv_id
                        elif msg_type == "get_conversations":
                            store = getattr(self.agent_loop, "conversation_store", None)
                            active_id = getattr(self.agent_loop, "active_conversation_id", None)
                            convs = []
                            if store and hasattr(store, "list_conversations"):
                                try:
                                    search = data.get("search")
                                    raw_list = store.list_conversations(limit=100, search_query=search)
                                    convs = [{
                                        "id": str(c.get("id")),
                                        "title": c.get("title", "New Chat"),
                                        "created_at": c.get("createdAt"),
                                        "updated_at": c.get("updatedAt"),
                                        "message_count": c.get("messageCount", 0),
                                        "is_active": str(c.get("id")) == str(active_id),
                                    } for c in raw_list]
                                except Exception:
                                    pass
                            await ws.send_json({
                                "event": "conversations_list",
                                "active_id": active_id,
                                "conversations": convs,
                            })
                        elif msg_type in ("get_history", "sync"):
                            focus = self._focus_conversation(ws)
                            cid, title, msgs = self._conversation_snapshot(focus or None)
                            await ws.send_json({
                                "event": "sync_history",
                                "conversation_id": cid,
                                "title": title,
                                "messages": msgs,
                                "files": self._shared_files_for(cid),
                            })
                            if msg_type == "sync":
                                killed_now = self._kill_switch_on()
                                state = "killed" if killed_now else (
                                    "thinking" if cid and cid in self._running_conversation_ids() else "idle"
                                )
                                await ws.send_json({
                                    "event": "status_change",
                                    "state": state,
                                    "details": self.current_task if state == "thinking" else "",
                                    "killed": killed_now,
                                    "conversation_title": title,
                                    **self._activity_meta(str(cid or "")),
                                })
                        elif msg_type == "get_status":
                            focus = self._focus_conversation(ws)
                            killed_now = self._kill_switch_on()
                            state = "killed" if killed_now else (
                                "thinking" if focus and focus in self._running_conversation_ids() else self.current_state
                            )
                            await ws.send_json({
                                "event": "status_change",
                                "state": state,
                                "details": self.current_task,
                                "killed": killed_now,
                                **self._activity_meta(focus),
                            })
                        elif msg_type in ("get_job_focus", "get_focus"):
                            await ws.send_json({"event": "job_focus", **self.get_job_focus_payload()})
                        elif msg_type == "get_confirmations":
                            with self._confirm_lock:
                                items = [{
                                    "id": cid,
                                    "action_type": c["action_type"],
                                    "details": c["details"],
                                    "risk_level": c["risk_level"],
                                    "reason": c["reason"],
                                    "timestamp": c["timestamp"],
                                } for cid, c in self._pending_confirmations.items()]
                            await ws.send_json({"event": "confirmations_list", "confirmations": items})
                    except Exception as e:
                        logger.debug("Error processing client WebSocket message: %s", e)
                elif msg.type == WSMsgType.ERROR:
                    logger.debug("WebSocket error: %s", ws.exception())
        finally:
            self._ws_clients.discard(ws)
            self._ws_focus.pop(id(ws), None)
            logger.info("Remote gateway client disconnected (%d remaining)", len(self._ws_clients))

        return ws

    def broadcast_event(self, event: str, data: Dict[str, Any], only_ws: Optional[int] = None):
        """Broadcast an event to connected WebSocket clients (thread-safe).

        ``only_ws`` limits delivery to one browser tab so another tab can stay
        on its own conversation.
        """
        if not self._loop or not self._ws_clients:
            return

        payload = {"event": event, **data}
        async def _send():
            dead = set()
            for ws in list(self._ws_clients):
                if only_ws is not None and id(ws) != only_ws:
                    continue
                try:
                    await ws.send_json(payload)
                except Exception:
                    dead.add(ws)
            self._ws_clients.difference_update(dead)

        asyncio.run_coroutine_threadsafe(_send(), self._loop)

    def set_confirmation_peers(self, desktop_ui: Any = None, telegram_gw: Any = None) -> None:
        """Attach desktop UI and Telegram for unified confirmation fan-out and dismissal."""
        self._desktop_ui = desktop_ui
        self._telegram_gw = telegram_gw
        if telegram_gw is not None and hasattr(telegram_gw, "set_confirmation_resolver"):
            telegram_gw.set_confirmation_resolver(self.resolve_confirmation)

    def _abandon_pending_confirmations(self) -> None:
        """Release every open approval because the task was stopped or killed."""
        released: List[Tuple[str, Tuple[bool, bool]]] = []
        with self._confirm_lock:
            for cid, record in list(self._pending_confirmations.items()):
                result = record.get("result")
                if not isinstance(result, tuple):
                    result = (False, False)
                    record["result"] = result
                event = record.get("event")
                if event is not None:
                    event.set()
                self._pending_confirmations.pop(cid, None)
                released.append((cid, result))

        for cid, result in released:
            approved, allowlist = result
            self.broadcast_event("confirmation_resolved", {"id": cid, "result": result})
            tg = self._telegram_gw
            if tg is not None and hasattr(tg, "finalize_confirmation_card"):
                try:
                    tg.finalize_confirmation_card(cid, approved, allowlist)
                except Exception as e:
                    logger.debug("Telegram confirmation finalize failed: %s", e)
            ui = self._desktop_ui
            if ui is not None and hasattr(ui, "dismiss_gateway_confirmation"):
                try:
                    ui.dismiss_gateway_confirmation(cid)
                except Exception as e:
                    logger.debug("Desktop confirmation dismiss failed: %s", e)

    def request_confirmation(
        self,
        action_type: str,
        details: Dict[str, Any],
        risk_level: int,
        reason: str,
        cancel_event: Optional[threading.Event] = None,
        on_registered: Optional[Callable[[str], None]] = None,
    ) -> Optional[Tuple[bool, bool]]:
        """Register an approval and wait until the user decides.

        The request stays pending across disconnects. Coming back to the app
        still shows it. Stop and the kill switch are the only automatic ends.
        """
        cid = str(uuid.uuid4())[:8]
        event = threading.Event()
        record = {
            "id": cid,
            "action_type": action_type,
            "details": details,
            "risk_level": risk_level,
            "reason": reason,
            "timestamp": time.time(),
            "event": event,
            "result": None,
        }

        with self._confirm_lock:
            self._pending_confirmations[cid] = record

        self.broadcast_event("confirmation_requested", {
            "id": cid,
            "action_type": action_type,
            "details": details,
            "risk_level": risk_level,
            "reason": reason,
        })

        if on_registered:
            try:
                on_registered(cid)
            except Exception as e:
                logger.error("Confirmation on_registered hook failed: %s", e)

        logger.info("Registered confirmation %s; waiting for the user to approve or reject", cid)
        while not event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                break
            if run_was_cancelled(self.agent_loop):
                self._abandon_pending_confirmations()
                break
            event.wait(0.5)

        with self._confirm_lock:
            res = record.get("result")
            self._pending_confirmations.pop(cid, None)
        if isinstance(res, tuple):
            return res
        if run_was_cancelled(self.agent_loop):
            return False, False
        return None

    def resolve_confirmation(self, request_id: str, approved: bool, allowlist: bool = False) -> bool:
        """Resolve a pending confirmation request by id."""
        with self._confirm_lock:
            record = self._pending_confirmations.get(request_id)
            if not record:
                return False

            if record.get("result") is not None:
                return True

            record["result"] = (approved, allowlist)
            record["event"].set()

        self.broadcast_event(
            "confirmation_resolved",
            {"id": request_id, "result": (approved, allowlist)},
        )

        tg = self._telegram_gw
        if tg is not None and hasattr(tg, "finalize_confirmation_card"):
            try:
                tg.finalize_confirmation_card(request_id, approved, allowlist)
            except Exception as e:
                logger.debug("Telegram confirmation finalize failed: %s", e)

        ui = self._desktop_ui
        if ui is not None and hasattr(ui, "dismiss_gateway_confirmation"):
            try:
                ui.dismiss_gateway_confirmation(request_id)
            except Exception as e:
                logger.debug("Desktop confirmation dismiss failed: %s", e)

        return True

    def is_running(self) -> bool:
        """Return True if background server thread is active."""
        return self._thread is not None and self._thread.is_alive()

    def create_confirmation_callback(self) -> Optional[Callable[..., Optional[Tuple[bool, bool]]]]:
        """Create callback suitable for Gatekeeper.custom_prompt_callback."""
        if not self.is_running():
            return None

        return self.create_unified_confirmation_callback()

    def create_unified_confirmation_callback(
        self,
    ) -> Callable[..., Tuple[bool, bool]]:
        """Single confirmation id shared across web, desktop UI, and optional Telegram."""

        def unified_callback(
            action_type: str, details: Dict[str, Any], risk_level: RiskLevel, reason: str
        ) -> Tuple[bool, bool]:
            if not self.is_running():
                return False, False

            def on_registered(cid: str) -> None:
                ui = self._desktop_ui
                if ui is not None and hasattr(ui, "request_gateway_confirmation"):
                    ui.request_gateway_confirmation(
                        cid, action_type, details, int(risk_level), reason
                    )
                tg = self._telegram_gw
                if tg is not None and hasattr(tg, "attach_confirmation_card"):
                    if getattr(tg, "should_notify_risk_approval", lambda: False)():
                        tg.attach_confirmation_card(
                            cid, action_type, details, int(risk_level), reason
                        )

            res = self.request_confirmation(
                action_type,
                details,
                int(risk_level),
                reason,
                on_registered=on_registered,
            )
            return res if res is not None else (False, False)

        return unified_callback

    def start(self):
        """Start the remote gateway server in a background daemon thread."""
        if self._thread and self._thread.is_alive():
            logger.warning("Remote Gateway server already running.")
            return

        ensure_web_dist_built()

        # Hook agent observer callbacks if supported
        if hasattr(self.agent_loop, "register_callback"):
            try:
                self.agent_loop.register_callback("on_thought", self._on_agent_thought)
                self.agent_loop.register_callback("on_response", self._on_agent_response)
                self.agent_loop.register_callback("on_tool_start", self._on_agent_tool_start)
                self.agent_loop.register_callback("on_tool_end", self._on_agent_tool_end)
                self.agent_loop.register_callback("on_task_start", self._on_agent_task_start)
                self.agent_loop.register_callback("on_task_finish", self._on_agent_task_finish)
                self.agent_loop.register_callback("on_conversation_title_changed", self._on_conversation_title_changed)
                self.agent_loop.register_callback("on_conversation_changed", self._on_conversation_changed)
                self.agent_loop.register_callback("on_background_activity", self._on_agent_background_activity)
                self.agent_loop.register_callback("on_job_focus", self._on_job_focus_changed)
                if hasattr(self.agent_loop, "telemetry") and self.agent_loop.telemetry:
                    self.agent_loop.telemetry.add_listener(self._on_telemetry_updated)
            except Exception as e:
                logger.debug("Could not register all agent callbacks: %s", e)

        def _run_server():
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)

            self._app = web.Application(middlewares=[cors_middleware], client_max_size=100 * 1024 * 1024)
            self._app.router.add_get("/api/llm/health", self._handle_llm_health)
            self._app.router.add_get("/api/tags", self._handle_proxy_ollama_tags)
            self._app.router.add_post("/v1/chat/completions", self._handle_proxy_openai_chat)
            self._app.router.add_get("/api/status", self._handle_status)
            self._app.router.add_get("/api/jobs/focus", self._handle_get_job_focus)
            self._app.router.add_get("/api/models", self._handle_get_models)
            self._app.router.add_post("/api/models", self._handle_post_models)
            self._app.router.add_get("/api/history", self._handle_history)
            self._app.router.add_post("/api/conversations/new", self._handle_new_chat)
            self._app.router.add_post("/api/new_chat", self._handle_new_chat)
            self._app.router.add_get("/api/conversations", self._handle_list_conversations)
            self._app.router.add_post("/api/conversations/switch", self._handle_switch_conversation)
            self._app.router.add_delete("/api/conversations/{id}", self._handle_delete_conversation)
            self._app.router.add_post("/api/conversations/{id}/delete", self._handle_delete_conversation)
            self._app.router.add_post("/api/clear", self._handle_clear)
            self._app.router.add_get("/api/screenshot", self._handle_screenshot)
            self._app.router.add_post("/api/click", self._handle_click)
            self._app.router.add_post("/api/type", self._handle_type)
            self._app.router.add_post("/api/prompt", self._handle_prompt)
            self._app.router.add_post("/api/intercom/prompt", self._handle_intercom_prompt)
            self._app.router.add_post("/api/intercom/steer", self._handle_intercom_steer)
            self._app.router.add_post("/api/intercom/promote", self._handle_intercom_promote)
            self._app.router.add_get("/api/intercom/telemetry", self._handle_intercom_telemetry)
            self._app.router.add_get("/api/intercom/history", self._handle_intercom_history)
            self._app.router.add_post("/api/edit_retry", self._handle_edit_retry)
            self._app.router.add_post("/api/stop", self._handle_stop)
            self._app.router.add_post("/api/cancel", self._handle_stop)
            self._app.router.add_post("/api/kill", self._handle_kill)
            self._app.router.add_post("/api/reset", self._handle_reset)
            self._app.router.add_post("/api/memory/consolidate", self._handle_consolidate_memory)
            self._app.router.add_post("/api/open_link", self._handle_open_link)
            self._app.router.add_get("/api/files", self._handle_list_files)
            self._app.router.add_post("/api/files", self._handle_upload_files)
            self._app.router.add_get("/api/files/{file_id}/preview/{page:\\d+}", self._handle_file_preview_page)
            self._app.router.add_get("/api/files/{file_id}/preview", self._handle_file_preview_info)
            self._app.router.add_get("/api/files/{file_id}", self._handle_get_file)
            self._app.router.add_post("/api/speak", self._handle_speak)
            self._app.router.add_post("/api/tts/live/{session_id}", self._handle_tts_live_post)
            self._app.router.add_get("/api/tts/live/{session_id}/meta", self._handle_tts_live_meta)
            self._app.router.add_get("/api/tts/live/{session_id}/file", self._handle_tts_live_file)
            self._app.router.add_delete("/api/tts/live/{session_id}", self._handle_tts_live_delete)
            self._app.router.add_get("/api/tts/live/{session_id}", self._handle_tts_live_get)
            self._app.router.add_get("/api/voices", self._handle_voices)
            self._app.router.add_post("/api/stt", self._handle_stt)
            self._app.router.add_get("/api/confirmations", self._handle_get_confirmations)
            self._app.router.add_post("/api/confirmations/{id}", self._handle_post_confirmation)
            self._app.router.add_get("/ws", self._handle_ws)

            # Static assets and SPA routes
            if WEB_DIST_DIR.is_dir() and (WEB_DIST_DIR / "assets").is_dir():
                self._app.router.add_static("/assets", WEB_DIST_DIR / "assets", show_index=False)
            if WEB_DIST_DIR.is_dir() and (WEB_DIST_DIR / "icons").is_dir():
                self._app.router.add_static("/icons", WEB_DIST_DIR / "icons", show_index=False)

            self._app.router.add_get("/sw.js", self._handle_service_worker)
            self._app.router.add_get("/manifest.json", self._handle_manifest)
            self._app.router.add_get("/", self._handle_dashboard)
            # Catch-all for SPA client routing
            self._app.router.add_get("/{tail:.*}", self._handle_spa_fallback)

            # Silence aiohttp access logger to prevent leaking tokens or flooding terminal
            logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

            self._runner = web.AppRunner(self._app, access_log=None)
            self._loop.run_until_complete(self._runner.setup())
            self._site = web.TCPSite(self._runner, self.host, self.port)
            self._loop.run_until_complete(self._site.start())

            logger.info("🚀 EidosBot Remote Gateway running at http://%s:%d (Auth Enabled)", self.host, self.port)
            self._loop.run_forever()

        self._thread = threading.Thread(target=_run_server, daemon=True)
        self._thread.start()

    def stop(self):
        """Gracefully stop server and close WebSockets."""
        if self._loop and self._runner:
            async def _cleanup():
                for ws in list(self._ws_clients):
                    await ws.close()
                await self._runner.cleanup()

            asyncio.run_coroutine_threadsafe(_cleanup(), self._loop)
            self._loop.call_soon_threadsafe(self._loop.stop)
            logger.info("Remote Gateway stopped.")
