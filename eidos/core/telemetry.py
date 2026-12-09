"""Thread-safe telemetry observer tracking Worker Eidos execution state.

Enables the Intercom conversational sidecar and remote clients to inspect
active task progress, current step, tool executions, and thought logs in real time.
"""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass, field
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class WorkerTelemetrySnapshot:
    """Immutable snapshot of the background worker's real-time state."""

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
    metadata: Dict[str, Any] = field(default_factory=dict)

    def elapsed_seconds(self) -> float:
        if not self.is_active or self.start_time <= 0:
            return 0.0
        return max(0.0, time.time() - self.start_time)


class AgentTelemetryObserver:
    """Thread-safe publisher-subscriber observer for AgentLoop execution telemetry."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current = WorkerTelemetrySnapshot()
        self._last_completed: Optional[WorkerTelemetrySnapshot] = None
        self._listeners: List[Callable[[WorkerTelemetrySnapshot], None]] = []

    def add_listener(self, listener: Callable[[WorkerTelemetrySnapshot], None]) -> None:
        """Register a callback for telemetry updates."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: Callable[[WorkerTelemetrySnapshot], None]) -> None:
        """Unregister a telemetry callback."""
        with self._lock:
            if listener in self._listeners:
                self._listeners.remove(listener)

    def update(self, **kwargs: Any) -> WorkerTelemetrySnapshot:
        """Update telemetry fields thread-safely and notify listeners."""
        with self._lock:
            for key, value in kwargs.items():
                if hasattr(self._current, key):
                    setattr(self._current, key, value)
            snapshot = copy.deepcopy(self._current)

        for listener in list(self._listeners):
            try:
                listener(snapshot)
            except Exception as exc:
                logger.debug("Error in telemetry listener callback: %s", exc)

        return snapshot

    def get_snapshot(self) -> WorkerTelemetrySnapshot:
        """Return a deep copy of the current telemetry state."""
        with self._lock:
            return copy.deepcopy(self._current)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize current snapshot to a JSON-compatible dictionary."""
        snap = self.get_snapshot()
        data = asdict(snap)
        data["elapsed_seconds"] = round(snap.elapsed_seconds(), 1)
        return data

    def reset(self) -> None:
        """Reset state to idle defaults when a task completes or aborts."""
        with self._lock:
            if self._current.is_active and self._current.goal:
                self._last_completed = copy.deepcopy(self._current)
        self.update(
            task_id="",
            goal="",
            step_number=0,
            step_ceiling=0,
            active_tool=None,
            active_tool_args=None,
            latest_thought="",
            last_action_result=None,
            start_time=0.0,
            status_label="Idle",
            is_active=False,
            metadata={},
        )

    def format_for_prompt(self) -> str:
        """Format telemetry into a clean <worker_telemetry> XML block for Intercom."""
        with self._lock:
            snap = copy.deepcopy(self._current)
            last_done = copy.deepcopy(self._last_completed)

        if not snap.is_active:
            if last_done is None or not last_done.goal:
                return (
                    "<worker_telemetry>\n"
                    "Worker Status: Idle (No active task running).\n"
                    "</worker_telemetry>"
                )
            lines = [
                "<worker_telemetry>",
                "Worker Status: Idle (No active task running).",
                f"Last Task Goal: {last_done.goal}",
                f"Last Task Steps: {last_done.step_number}/{last_done.step_ceiling}",
                f"Last Status: {last_done.status_label}",
            ]
            if last_done.last_action_result:
                res_snippet = str(last_done.last_action_result).strip().replace("\n", " ")
                if len(res_snippet) > 200:
                    res_snippet = res_snippet[:200] + "..."
                lines.append(f"Last Tool Result: {res_snippet}")
            lines.append("</worker_telemetry>")
            return "\n".join(lines)

        elapsed = round(snap.elapsed_seconds(), 1)
        lines = [
            "<worker_telemetry>",
            f"Active Goal: {snap.goal}",
            f"Progress: Step {snap.step_number}/{snap.step_ceiling} ({elapsed}s elapsed)",
            f"Current Action: {snap.status_label}",
        ]
        if snap.active_tool:
            lines.append(f"Active Tool: {snap.active_tool}")
        if snap.active_tool_args:
            args_snippet = str(snap.active_tool_args).strip().replace("\n", " ")
            if len(args_snippet) > 160:
                args_snippet = args_snippet[:160] + "..."
            lines.append(f"Active Tool Args: {args_snippet}")
        if snap.latest_thought:
            # Keep thought excerpt reasonably concise
            thought_snippet = snap.latest_thought.strip().replace("\n", " ")
            if len(thought_snippet) > 240:
                thought_snippet = thought_snippet[:240] + "..."
            lines.append(f"Latest Thought: {thought_snippet}")
        if snap.last_action_result:
            res_snippet = str(snap.last_action_result).strip().replace("\n", " ")
            if len(res_snippet) > 200:
                res_snippet = res_snippet[:200] + "..."
            lines.append(f"Last Tool Result: {res_snippet}")
        lines.append("</worker_telemetry>")
        return "\n".join(lines)
