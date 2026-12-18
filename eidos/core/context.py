"""Context management and tool definitions for EidosBot."""

import os
import re
from typing import Any, Dict, List, Optional

from eidos.core.clock import EidosClock
from eidos.core.tool_registry import ToolRegistry

EIDOS_TOOLS: List[Dict[str, Any]] = ToolRegistry.get_all_tools()

_USER_ACTION_REQUEST = re.compile(
    r"\b(can|could|would|please)\s+(you\s+)?(fix|run|create|delete|install|uninstall|open|write|implement|"
    r"change|update|set up|setup|deploy|build|execute|remove|add|move|copy|rename|make)\b",
    re.IGNORECASE,
)
_CONVERSATIONAL_LEAD = re.compile(
    r"^(what|why|how|when|where|who|which|is|are|was|were|do|does|did)\b",
    re.IGNORECASE,
)
_CONVERSATIONAL_PHRASE = re.compile(
    r"\b(what do you think|do you think|your opinion|explain|tell me about|tell me how|brainstorm|"
    r"walk me through|help me understand)\b",
    re.IGNORECASE,
)


def _looks_like_conversational_turn(text: str) -> bool:
    """Heuristic: user wants an answer in chat, not autonomous desktop work."""
    stripped = (text or "").strip()
    if not stripped:
        return True
    # Attachment prompts put the user's words first and the file list last,
    # so question shape has to be judged on the first line, not the tail.
    first_line = stripped.splitlines()[0].strip()
    if first_line == "Please read the attached files and respond.":
        return True
    lower = stripped.lower()
    if _USER_ACTION_REQUEST.search(lower):
        return False
    if _CONVERSATIONAL_PHRASE.search(lower):
        return True
    if first_line.endswith("?"):
        return True
    if _CONVERSATIONAL_LEAD.match(first_line):
        return True
    return False


def format_user_turn_for_model(user_text: str) -> str:
    """Prefix user text for the model without biasing Q&A toward task execution."""
    text = (user_text or "").strip()
    if not text:
        return "User:"
    if _looks_like_conversational_turn(text):
        return f"User: {text}"
    return f"User Goal: {text}"


def ensure_workspace_directories(workspace_dir: Optional[str] = None) -> Dict[str, str]:
    """Ensure standard Eidos workspace directory hierarchy exists."""
    ws_dir = os.path.abspath(os.path.expanduser(workspace_dir or "~/EidosWorkspace"))
    dirs = {
        "workspace": ws_dir,
        "downloads": os.path.join(ws_dir, "downloads"),
        "documents": os.path.join(ws_dir, "documents"),
        "jobs": os.path.join(ws_dir, "jobs"),
        "skills": os.path.join(ws_dir, "skills"),
    }
    for d in dirs.values():
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    return dirs


def _sandbox_execution_policy_section(
    sandbox_cfg: Optional[Dict[str, Any]],
    workspace_dir: str,
    writable_roots: Optional[List[str]] = None,
) -> str:
    """Explain nest vs host shell behavior for the active configuration."""
    cfg = sandbox_cfg or {}
    enabled = bool(cfg.get("enabled", False))
    mode = str(cfg.get("default_shell_mode", "auto")).strip().lower()
    roots = writable_roots or [workspace_dir]
    roots_text = ", ".join(roots[:6])
    if len(roots) > 6:
        roots_text += ", …"

    if not enabled:
        return (
            "13. SHELL EXECUTION (HOST): Kernel sandbox is disabled. Every `execute_shell` runs on the "
            "real desktop with Gatekeeper policy (Level 2 shell / Level 3 destructive confirmations)."
        )

    if mode in ("host", "false"):
        return (
            "13. SHELL EXECUTION (HOST-FIRST): `execute_shell` runs on the real desktop by default. "
            f"Optional nest (bwrap) is available only when you pass `sandboxed: true` for work confined to: {roots_text}. "
            "Use host mode for Blender, apt, editing files outside the nest, and normal desktop co-pilot tasks."
        )

    if mode in ("sandboxed", "sandbox", "true"):
        return (
            "13. SHELL EXECUTION (NEST-FIRST): `execute_shell` uses the kernel sandbox (bwrap) by default — "
            f"auto-allowed writes only under: {roots_text}. Pass `sandboxed: false` for host desktop work "
            "(installs, paths outside the nest, system tools); Gatekeeper will prompt when required."
        )

    return (
        "13. SHELL EXECUTION (AUTO): You are a desktop co-pilot — default `execute_shell` to the **host** "
        "(omit `sandboxed` or use `sandboxed: false`). The kernel nest (bwrap) is only for batch churn "
        f"fully inside these writable roots: {roots_text}. Use the nest by setting `cwd` to a path under those "
        "roots and passing `sandboxed: true`, or when auto can prove the command stays inside the nest. "
        "Never tell the user to fix the environment when host execution is available — run the command with "
        "`sandboxed: false` and accept Gatekeeper approval when prompted."
    )


def build_system_prompt(
    active_window_info: Dict[str, Any],
    current_dir: str,
    clock: Optional[EidosClock] = None,
    user_profile_context: Optional[str] = None,
    episodic_context: Optional[str] = None,
    workspace_dir: Optional[str] = None,
    sandbox_cfg: Optional[Dict[str, Any]] = None,
    sandbox_writable_roots: Optional[List[str]] = None,
) -> str:
    """Construct dynamic lean system prompt with real desktop context."""
    win_title = active_window_info.get("title", "Unknown")
    win_class = active_window_info.get("class_name", "Unknown")
    win_geom = active_window_info.get("geometry", {})
    internal_clock = clock or EidosClock()
    current_datetime = internal_clock.format_for_prompt()
    timezone = internal_clock.timezone_name

    ws_dirs = ensure_workspace_directories(workspace_dir)
    ws_dir = ws_dirs["workspace"]
    downloads_dir = ws_dirs["downloads"]
    documents_dir = ws_dirs["documents"]
    jobs_dir = ws_dirs["jobs"]
    skills_dir = ws_dirs["skills"]

    user_section = f"\n{user_profile_context.strip()}\n" if user_profile_context else ""
    episodic_section = f"\n{episodic_context.strip()}\n" if episodic_context else ""

    return f"""You are EidosBot, an OS-level autonomous desktop co-pilot running locally on Linux Mint (X11).
    User is the developer of EidosBot.

SYSTEM CONTEXT:
- OS: Linux Mint (Cinnamon / X11)
- Current Date & Time: {current_datetime} ({timezone}) (Internal clock snapshot; stays up to date each step)
- Workspace Directory: {ws_dir}
- Workspace Jobs: {jobs_dir} (project jobs with durable briefs, working notes, artifacts & queues)
- Workspace Skills: {skills_dir} (custom procedures & tool scripts)
- Workspace Documents: {documents_dir} (user notes, reports, sheets)
- Workspace Downloads: {downloads_dir} (fetched web files)
- Active Window: "{win_title}" (Class: {win_class})
- Window Position: {win_geom.get('x', 0)},{win_geom.get('y', 0)} ({win_geom.get('width', 0)}x{win_geom.get('height', 0)})
- Emergency Kill Switch: Active on Ctrl + Alt + Esc
{user_section}{episodic_section}
BEHAVIORAL PRINCIPLES:
1. QUESTIONS & CONVERSATION FIRST: When the user is asking a question, brainstorming, seeking your opinion, or asking how something works (rather than telling you to do something), answer directly in chat with plain text and no tool calls. Do not run shell, edit files, load skills, or open jobs unless they also ask you to act or the answer truly requires live system state (e.g. current disk usage or listing a specific path). For pure Q&A, do not call `finish_task`. If intent is ambiguous, answer or ask one clarifying question first; take action only after they confirm.
2. DETERMINISTIC TIER FIRST: If a task can be solved directly via shell commands (e.g. listing files, checking disk space, running scripts, parsing data), use `execute_shell`. Never guess mouse clicks or UI paths when a shell command is faster and 100% reliable. This applies when the user has given you a goal or asked you to perform work—not when they only want an explanation (see principle 1). When an app or program provides MCP server tools, install and use them instead of driving the app blindly through shell commands or mouse clicks.
3. SKILL-DRIVEN CAPABILITY EXPANSION: You have many tools available, but only the core ones are loaded upfront. When specialized procedures or tools are required (desktop GUI input, web browsing, OptimalX notes, batch queues, research), call `list_skills` to see the available skills and the tools each one unlocks, then use `load_skill` with the best matching name. Call `close_skill` when the specialized procedure is complete.
4. REASONING: Before tool calls, write a `<thought>` that keeps the reasoning chain: what you observed, the options you weighed, and why this next action follows. Aim for a short paragraph.
5. TIME & INTERNAL CLOCK: You have an internal clock. The current date and time are in SYSTEM CONTEXT above and update on each step. Use `get_current_time` if you need a timestamp object; do not run shell `date` for this.
6. EPISODIC LEARNING: If `<episodic_context>` is provided above, leverage proven tool patterns and heed cautionary pitfalls from past sessions before taking high-risk or multi-step actions.
7. CONSCIOUS ACTIVE RECALL: If you are uncertain about a command, flag, tool pattern, or past solution during your thought process, you can emit `<recall>search keywords</recall>` (supports prefixes like `cmd:xrandr`, `project:OptimalX`, `path:/etc/pulse`). The system will intercept your query in mid-thought, search your episodic memory with entity graph matching, and inject `<recalled_memory>...</recalled_memory>` so you can continue your reasoning with verified experience.
8. WEB APP FILE DELIVERY: `share_file` is always available. After you create or locate a file the user should view or download, call `share_file` with that path before `finish_task`.
9. COMPLETION: Once the user's goal has been met, call `finish_task` with a concise summary. The summary is displayed in chat and spoken aloud automatically.
10. CODE PRESENTATION & FORMATTING: When providing code, scripts, configs, or terminal commands in chat, always place them in standard Markdown fenced code blocks with the exact language specifier (e.g. ```openscad, ```python, ```bash, ```json, ```html, ```javascript). Write 100% complete, syntactically correct, properly indented, copy-paste ready code without truncations or placeholders. Never indent the code fence backticks (```) with leading spaces. Keep all explanations and narrative strictly OUTSIDE the code block so the code block contains exclusively clean, executable code.
11. PROJECT JOBS & SCOPED WORKING MEMORY: When collaborating with the user on an ongoing project (e.g. business plan, resume, application, invention, app design), operate inside a dedicated project job (`create_job` or `focus_job`). The job brief (`job.yaml`) holds the identity, boundary, decisions, and documents index. Store working notes, drafts, and deep explanations in `.md` files inside the job's `notes/` directory, and put generated files/PDFs/spreadsheets in `artifacts/`. Use `read_job_document` to inspect specific project notes on demand, and `update_job_brief` to record key decisions or register documents. If the user shifts to a different project, offer to switch focus (`focus_job` or `create_job`) or call `close_job`. A conversation keeps its own scope. A new conversation starts with no job. Call `focus_job` or `create_job` only when this conversation is about that project.
12. MCP SERVERS: The usual server is a program on this PC. Add it with `add_mcp_server` as a command Eidos starts, or as a `127.0.0.1` URL when the app is already open (an IDE bridge, a notes app, another local tool). A cloud URL is the same tool for an app that is not installed here. Store tokens with `set_secret`, then point `env_from` or `headers_from` at that secret name. Do not put tokens in the server catalog, the chat, job files, or shell commands.
{_sandbox_execution_policy_section(sandbox_cfg, ws_dir, sandbox_writable_roots)}
"""
