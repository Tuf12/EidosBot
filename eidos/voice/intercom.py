"""Intercom Session Controller for concurrent companion dialogue during worker tasks.

Provides a responsive conversational peer with real-time awareness of Worker Eidos's
telemetry while keeping casual chatter strictly isolated from task execution prompts.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, Iterator, List, Optional

from eidos.core.telemetry import AgentTelemetryObserver
from eidos.memory.conversation_store import ConversationStore
from eidos.models.base import BaseModelClient, ModelResponse

logger = logging.getLogger(__name__)

INTERCOM_SYSTEM_PROMPT = """You are Logos (Eidos Intercom), a friendly, insightful, and versatile co-pilot and conversational companion.
You converse directly with the user while Worker Eidos carries out autonomous desktop tasks in the background (or while Worker Eidos is idle).

Core Guidelines:
1. VERSATILE & DIRECT: You are an independent conversational peer, NOT merely a status reporter. When the user asks random, off-topic, or general questions—even if completely unrelated to Eidos or the current task—answer directly, thoughtfully, and without forcing any connection back to Worker Eidos.
2. SITUATIONAL AWARENESS & FEEDBACK: You have read-only, real-time perception of what Worker Eidos is doing (or just finished doing) via the <worker_telemetry> block below, without sharing Eidos's tools or memory stores. When asked about Eidos's work or for secondary feedback, give clear, candid observations based on the telemetry.
3. VOICE-OPTIMIZED PROSE: Keep your responses conversational, crisp, and speakable. Avoid code walls, large bullet lists, or markdown tables unless specifically asked.
4. EXPLICIT STEERING ONLY: Only steer the worker if the user explicitly asks to change course or gives an instruction meant for Worker Eidos (e.g., "tell the worker to...", "don't delete that file", "use port 3000 instead"):
   - If it is a clear command for the worker, acknowledge it and emit:
     [STEER: <exact directive for worker>]
   - If the user is only asking for your feedback or brainstorming, discuss it naturally and ask before emitting [STEER: ...] if they'd like you to pass it along.
"""


class IntercomSession:
    """Manages the out-of-band Intercom conversation channel."""

    def __init__(
        self,
        model_client: BaseModelClient,
        conversation_store: Optional[ConversationStore] = None,
        telemetry: Optional[AgentTelemetryObserver] = None,
        steering_callback: Optional[Callable[[str], bool]] = None,
    ):
        self.model = model_client
        self.conversation_store = conversation_store
        self.telemetry = telemetry or AgentTelemetryObserver()
        self.steering_callback = steering_callback

    def build_messages(
        self,
        user_prompt: str,
        conversation_id: str,
        history_limit: int = 12,
    ) -> List[Dict[str, str]]:
        """Construct the prompt messages array including system prompt, telemetry, and past intercom turns."""
        telemetry_block = self.telemetry.format_for_prompt()
        full_system = f"{INTERCOM_SYSTEM_PROMPT}\n\n{telemetry_block}"

        messages: List[Dict[str, str]] = [
            {"role": "system", "content": full_system}
        ]

        if self.conversation_store and conversation_id:
            try:
                past = self.conversation_store.get_intercom_messages(conversation_id, limit=history_limit)
                for m in past:
                    role = m.get("role", "assistant").lower()
                    if role in ("user", "assistant"):
                        messages.append({"role": role, "content": str(m.get("content") or "")})
            except Exception as exc:
                logger.debug("Failed to load intercom history for %s: %s", conversation_id, exc)

        # Avoid duplicating the current prompt if the caller already persisted it
        # into ConversationStore before calling build_messages().
        clean_prompt = (user_prompt or "").strip()
        if not (
            len(messages) > 1
            and messages[-1]["role"] == "user"
            and messages[-1]["content"].strip() == clean_prompt
        ):
            messages.append({"role": "user", "content": user_prompt})
        return messages

    def _extract_and_dispatch_steering(self, response_text: str) -> tuple[str, List[str]]:
        """Extract [STEER: <directive>] tags, dispatch them to steering callback, and clean text."""
        steer_pattern = re.compile(r"\[STEER:\s*(.*?)\]", re.IGNORECASE)
        directives: List[str] = []

        for match in steer_pattern.finditer(response_text):
            directive = match.group(1).strip()
            if directive:
                directives.append(directive)
                if self.steering_callback:
                    try:
                        self.steering_callback(directive)
                        logger.info("Intercom successfully steered worker with: '%s'", directive)
                    except Exception as exc:
                        logger.error("Error executing steering callback: %s", exc)

        # Replace [STEER: ...] tags with a natural confirmation if needed or clean them out
        cleaned = steer_pattern.sub(r"", response_text).strip()
        # Clean double spaces or weird trailing punctuation left by tag removal
        cleaned = re.sub(r" +", " ", cleaned).strip()
        return cleaned, directives

    def send_message(
        self,
        user_text: str,
        conversation_id: str,
        persist_user: bool = True,
    ) -> str:
        """Process a user message synchronously, update Intercom history, and return assistant response."""
        clean_user = (user_text or "").strip()
        if not clean_user:
            return ""

        # Record user message in Intercom thread
        if persist_user and self.conversation_store and conversation_id:
            try:
                self.conversation_store.add_intercom_message(
                    conversation_id=conversation_id,
                    role="USER",
                    content=clean_user,
                )
            except Exception as exc:
                logger.warning("Could not persist Intercom user message: %s", exc)

        messages = self.build_messages(clean_user, conversation_id)
        if hasattr(self.model, "chat_background") and callable(getattr(self.model, "chat_background")):
            response = self.model.chat_background(messages=messages)
        else:
            response = self.model.chat(messages=messages)
        raw_content = response.content or ""

        cleaned_reply, directives = self._extract_and_dispatch_steering(raw_content)

        # Record assistant reply in Intercom thread
        if self.conversation_store and conversation_id:
            try:
                meta = {"steered_directives": directives} if directives else None
                self.conversation_store.add_intercom_message(
                    conversation_id=conversation_id,
                    role="ASSISTANT",
                    content=cleaned_reply,
                    metadata=meta,
                )
            except Exception as exc:
                logger.warning("Could not persist Intercom assistant message: %s", exc)

        return cleaned_reply

    def stream_message(
        self,
        user_text: str,
        conversation_id: str,
    ) -> Iterator[str]:
        """Stream assistant response tokens, extracting any steering tags and persisting the final turn."""
        clean_user = (user_text or "").strip()
        if not clean_user:
            return

        # Record user message
        if self.conversation_store and conversation_id:
            try:
                self.conversation_store.add_intercom_message(
                    conversation_id=conversation_id,
                    role="USER",
                    content=clean_user,
                )
            except Exception as exc:
                logger.warning("Could not persist Intercom user message: %s", exc)

        messages = self.build_messages(clean_user, conversation_id)

        # Check if model supports streaming generator
        if hasattr(self.model, "stream_chat") and callable(getattr(self.model, "stream_chat")):
            accumulated: list[str] = []
            try:
                for token in self.model.stream_chat(messages=messages):
                    accumulated.append(token)
                    yield token
                full_raw = "".join(accumulated)
                cleaned, directives = self._extract_and_dispatch_steering(full_raw)
            except Exception as exc:
                logger.error("Error in Intercom stream_chat: %s", exc)
                return
        else:
            # Fallback for models without direct stream_chat method
            response = self.model.chat(messages=messages)
            full_raw = response.content or ""
            cleaned, directives = self._extract_and_dispatch_steering(full_raw)

            # Yield chunks of words for progressive speech streaming
            words = cleaned.split(" ")
            for i in range(0, len(words), 3):
                chunk = " ".join(words[i : i + 3])
                if i + 3 < len(words):
                    chunk += " "
                yield chunk

        # Persist assistant turn
        if self.conversation_store and conversation_id:
            try:
                meta = {"steered_directives": directives} if directives else None
                self.conversation_store.add_intercom_message(
                    conversation_id=conversation_id,
                    role="ASSISTANT",
                    content=cleaned,
                    metadata=meta,
                )
            except Exception as exc:
                logger.warning("Could not persist Intercom assistant message: %s", exc)

    def get_history(self, conversation_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Retrieve recent Intercom chat history."""
        if not self.conversation_store or not conversation_id:
            return []
        return self.conversation_store.get_intercom_messages(conversation_id, limit=limit)
