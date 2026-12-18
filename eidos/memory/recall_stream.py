"""Active Recall & Mid-Stream Injection interceptor for token-stream self-querying."""

from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from eidos.memory.episodic_store import EpisodicStore
from eidos.memory.types import ConversationHit, EpisodicSearchResult, TaskScope
from eidos.models.base import ModelResponse, ToolCall
from eidos.models.ollama_options import keep_alive_for_model

logger = logging.getLogger(__name__)


@dataclass
class RecallBinding:
    """Per-run recall target so two cloud tasks do not share one conversation."""

    scope: Any = None
    conversation_id: str = ""
    job_id: Optional[str] = None
    scope_bound: bool = False


recall_binding: ContextVar[Optional[RecallBinding]] = ContextVar(
    "eidos_recall_binding",
    default=None,
)

RECALL_TAG_PATTERN = re.compile(r"<recall>(.*?)</recall>", re.DOTALL | re.IGNORECASE)


def sanitize_recall_query(query: str) -> str:
    """Normalize a recall query string before episodic or OptimalX lookup.

    Strips outer whitespace and optional wrapping quotes (``'``, ``"``) or backticks.
    Entity prefix tags (``cmd:``, ``project:``, ``path:``, ``device:``, etc.) are left
    intact for ``EntityExtractor.extract_from_query`` inside ``EpisodicStore.search``.
    """
    cleaned = (query or "").strip()
    if len(cleaned) >= 2:
        opener, closer = cleaned[0], cleaned[-1]
        if opener == closer and opener in ("`", '"', "'"):
            cleaned = cleaned[1:-1].strip()
    return cleaned


def _stop_requested(should_stop: Optional[Callable[[], bool]]) -> bool:
    if should_stop is None:
        return False
    try:
        return bool(should_stop())
    except Exception:
        return False


def _cancelled_response(model_name: str) -> ModelResponse:
    return ModelResponse(content="", model=model_name, raw={"cancelled": True})


class RecallStreamInterceptor:
    """Interceps `<recall>query</recall>` tags during token streaming and splices episodic memory & OptimalX notes."""

    def __init__(
        self,
        episodic_store: Optional[EpisodicStore] = None,
        optimalx_bridge: Optional[Any] = None,
        max_recalls_per_turn: int = 3,
        min_similarity: float = 0.20,
        conversation_index: Optional[Any] = None,
    ):
        self.episodic_store = episodic_store
        self.optimalx = optimalx_bridge
        self.max_recalls_per_turn = max_recalls_per_turn
        self.min_similarity = min_similarity
        self.conversation_index = conversation_index
        self.current_scope: Optional[TaskScope] = None
        self.conversation_id: str = ""
        self.conversation_job_id: Optional[str] = None
        self.conversation_scope_bound: bool = False

    def set_current_scope(self, scope: Optional[TaskScope]) -> None:
        """Set the active environmental TaskScope for mid-stream recall queries."""
        self.current_scope = scope
        bound = recall_binding.get()
        if bound is not None:
            bound.scope = scope

    def set_conversation_ref(
        self,
        conversation_id: Optional[str],
        job_id: Optional[str],
        scope_bound: bool,
    ) -> None:
        """Point mid-thought chat search at the active conversation and its job scope."""
        self.conversation_id = (conversation_id or "").strip()
        self.conversation_job_id = (job_id or "").strip() or None
        self.conversation_scope_bound = bool(scope_bound)
        bound = recall_binding.get()
        if bound is not None:
            bound.conversation_id = self.conversation_id
            bound.job_id = self.conversation_job_id
            bound.scope_bound = self.conversation_scope_bound

    def _live_scope(self, scope: Optional[TaskScope] = None) -> Optional[TaskScope]:
        if scope is not None:
            return scope
        bound = recall_binding.get()
        if bound is not None:
            return bound.scope
        return self.current_scope

    def _live_conversation(self) -> Tuple[str, Optional[str], bool]:
        bound = recall_binding.get()
        if bound is not None:
            return bound.conversation_id, bound.job_id, bound.scope_bound
        return self.conversation_id, self.conversation_job_id, self.conversation_scope_bound

    def lookup_memory(
        self,
        query: str,
        scope: Optional[TaskScope] = None,
    ) -> Optional[EpisodicSearchResult]:
        """Query episodic memory via Hybrid Graph-Augmented Retrieval (GAR) and TaskScope.

        Delegates to ``EpisodicStore.search``. When the query contains entity
        prefixes or inferred entities (e.g. ``cmd:xrandr display brightness``,
        ``project:OptimalX audio setup``, ``device:HDMI-0``, ``path:/etc/pulse``),
        results are ranked with blended vector and entity-overlap scores. When scope is
        provided (or ``current_scope`` is set), calibrated re-ranking boosts and job boundary
        isolation are applied.
        """
        if not self.episodic_store:
            return None
        cleaned_query = sanitize_recall_query(query)
        if not cleaned_query:
            return None
        effective_scope = self._live_scope(scope)
        try:
            results = self.episodic_store.search(
                query=cleaned_query,
                top_k=1,
                min_similarity=self.min_similarity,
                scope=effective_scope,
            )
            return results[0] if results else None
        except Exception as e:
            logger.warning("Error querying episodic store for recall '%s': %s", cleaned_query, e)
            return None

    def lookup_optimalx_notes(
        self,
        query: str,
        limit: int = 2,
        scope: Optional[TaskScope] = None,
    ) -> List[Dict[str, Any]]:
        """Search personal OptimalX notes and knowledge bases for active recall context.

        When scope has a project_name, first queries OptimalX with parent_folder=project_name,
        falling back to global notes if no results are returned.
        """
        if not self.optimalx:
            return []
        cleaned_query = sanitize_recall_query(query)
        if not cleaned_query:
            return []

        effective_scope = self._live_scope(scope)
        notes: List[Dict[str, Any]] = []

        if effective_scope and effective_scope.project_name:
            try:
                notes = self.optimalx.search_notes(
                    query=cleaned_query,
                    limit=limit,
                    parent_folder=effective_scope.project_name,
                )
            except Exception as e:
                logger.debug(
                    "Project-scoped OptimalX note search failed for '%s' in '%s': %s",
                    cleaned_query,
                    effective_scope.project_name,
                    e,
                )

        if not notes:
            try:
                notes = self.optimalx.search_notes(query=cleaned_query, limit=limit)
            except Exception as e:
                logger.warning("Error querying OptimalX notes for recall '%s': %s", cleaned_query, e)
                return []

        return notes

    def lookup_conversation(self, query: str) -> Optional[ConversationHit]:
        """Search indexed chat exchanges with the active conversation's scope."""
        index = self.conversation_index
        conversation_id, job_id, scope_bound = self._live_conversation()
        if index is None or not conversation_id:
            return None
        cleaned_query = sanitize_recall_query(query)
        if not cleaned_query:
            return None
        try:
            hits = index.search(
                cleaned_query,
                conversation_id=conversation_id,
                job_id=job_id,
                scope_bound=scope_bound,
                top_k=1,
                min_similarity=self.min_similarity,
            )
            return hits[0] if hits else None
        except Exception as exc:
            logger.warning("Error querying conversation index for recall '%s': %s", cleaned_query, exc)
            return None

    def format_recalled_memory(
        self,
        result: Optional[EpisodicSearchResult],
        query: str,
        optimalx_notes: Optional[List[Dict[str, Any]]] = None,
        scope: Optional[TaskScope] = None,
        conversation_hit: Optional[ConversationHit] = None,
    ) -> str:
        """Format matching episodic memory and/or OptimalX notes into XML blocks for mid-stream splicing.

        Produces cleanly containerized, disambiguated XML:
        - `<recalled_memory episode="..." scope="..." job_id="...">`
        - `<recalled_memory episode="..." scope="ExternalJob" job_id="..." integration="..." cross_job="true">`
        - `<recalled_notes project="...">`
        """
        has_episodic = result is not None
        has_notes = bool(optimalx_notes)
        effective_scope = self._live_scope(scope)
        chat_block = ""
        if conversation_hit is not None and self.conversation_index is not None:
            chat_block = self.conversation_index.render_recall(conversation_hit).strip()

        if not has_episodic and not has_notes:
            if chat_block:
                return f"\n{chat_block}\nContinuing plan: "
            return (
                "\n<recalled_memory>\n"
                f'No past experience found matching query: "{query.strip()}".\n'
                "Proceed with deterministic command discovery.\n"
                "</recalled_memory>\nContinuing plan: "
            )

        parts: List[str] = []

        if has_episodic and result is not None:
            attrs = [f'episode="{result.episode_id}"']
            if getattr(result, "cross_job_shared", False):
                scope_val = result.project_name or "ExternalJob"
                attrs.append(f'scope="{scope_val}"')
                if getattr(result, "job_id", None):
                    attrs.append(f'job_id="{result.job_id}"')
                if getattr(result, "child_job_id", None):
                    attrs.append(f'child_job_id="{result.child_job_id}"')
                if getattr(result, "integration", None):
                    attrs.append(f'integration="{result.integration}"')
                attrs.append('cross_job="true"')
            else:
                if getattr(result, "project_name", None):
                    attrs.append(f'scope="{result.project_name}"')
                elif effective_scope and effective_scope.project_name:
                    attrs.append(f'scope="{effective_scope.project_name}"')
                if getattr(result, "job_id", None):
                    attrs.append(f'job_id="{result.job_id}"')
                if getattr(result, "child_job_id", None):
                    attrs.append(f'child_job_id="{result.child_job_id}"')
                if getattr(result, "integration", None):
                    attrs.append(f'integration="{result.integration}"')

            tag_header = f'\n<recalled_memory {" ".join(attrs)}>'
            lines = [tag_header]

            if getattr(result, "cross_job_shared", False) and getattr(result, "matched_entities", None):
                lines.append(f"- Notice: Recalled via shared entity '{', '.join(result.matched_entities)}'")

            lines.append(f"- Past Task: {result.task_goal}")
            lines.append(f"- Outcome: {result.outcome}")
            if result.summary:
                lines.append(f"- Resolution Summary: {result.summary}")
            if result.pitfalls_avoided:
                lines.append(f"- Dead Ends / Pitfalls Avoided: {result.pitfalls_avoided}")
            if result.lessons_learned:
                lines.append(f"- Lessons / Gotchas: {result.lessons_learned}")
            if result.key_actions:
                actions_str = " -> ".join(result.key_actions)
                lines.append(f"- Proven Tool Pattern: {actions_str}")
            if getattr(result, "matched_entities", None) and not getattr(result, "cross_job_shared", False):
                lines.append(f"- Matched Entities: {', '.join(result.matched_entities)}")
            lines.append("</recalled_memory>")
            parts.append("\n".join(lines))

        if has_notes and optimalx_notes:
            notes_proj = effective_scope.project_name if effective_scope and effective_scope.project_name else None
            if notes_proj:
                notes_lines = [f'\n<recalled_notes project="{notes_proj}">']
            else:
                notes_lines = ["\n<recalled_notes>"]

            for note in optimalx_notes:
                loc = note.get("location") or note.get("title") or "Personal Note"
                snip = note.get("snippet") or note.get("text") or note.get("summary") or ""
                snip_clean = snip.strip()
                if len(snip_clean) > 300:
                    snip_clean = snip_clean[:300] + "..."
                notes_lines.append(f"[OptimalX Note: {loc}]")
                notes_lines.append(f'"{snip_clean}"')
            notes_lines.append("</recalled_notes>")
            parts.append("\n".join(notes_lines))

        if chat_block:
            parts.append("\n" + chat_block)

        parts.append("Continuing plan: ")
        return "\n".join(parts)

    def _splice_recall(self, query: str) -> str:
        """Look up episodes, notes, and chat, then format one splice."""
        mem_result = self.lookup_memory(query, scope=self._live_scope())
        notes_result = self.lookup_optimalx_notes(query, limit=2, scope=self._live_scope())
        chat_hit = self.lookup_conversation(query)
        return self.format_recalled_memory(
            mem_result,
            query,
            optimalx_notes=notes_result,
            scope=self._live_scope(),
            conversation_hit=chat_hit,
        )

    def extract_recall_query(self, text: str) -> Optional[str]:
        """Extract the query string from the first complete `<recall>...</recall>` block."""
        match = RECALL_TAG_PATTERN.search(text)
        if match:
            return sanitize_recall_query(match.group(1))
        return None

    def execute_chat_with_recall(
        self,
        base_url: str,
        model_name: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        timeout: float = 120.0,
        on_recall_callback: Optional[Callable[[str, str], None]] = None,
        on_response: Optional[Callable[[Any], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        request_options: Optional[Dict[str, Any]] = None,
    ) -> ModelResponse:
        """Stream chat completion, intercepting `<recall>` tags and splicing memories until complete."""
        current_messages = list(messages)
        recall_count = 0
        total_thinking = ""
        total_content = ""
        accumulated_tool_calls: List[ToolCall] = []
        raw_final_data: Dict[str, Any] = {}

        while recall_count < self.max_recalls_per_turn:
            options = {
                "repeat_penalty": 1.15,
                "temperature": 0.7,
            }
            if request_options:
                options.update(request_options)
            payload: Dict[str, Any] = {
                "model": model_name,
                "messages": current_messages,
                "stream": True,
                "keep_alive": keep_alive_for_model(model_name),
                "options": options,
            }
            if tools:
                payload["tools"] = tools

            interception_triggered = False
            round_content = ""
            round_thinking = ""
            round_tool_calls: List[ToolCall] = []

            resp = None
            try:
                resp = requests.post(
                    f"{base_url.rstrip('/')}/api/chat",
                    json=payload,
                    stream=True,
                    timeout=timeout,
                )
                resp.raise_for_status()
                if on_response is not None:
                    on_response(resp)
                if _stop_requested(should_stop):
                    return _cancelled_response(model_name)

                for line in resp.iter_lines():
                    if _stop_requested(should_stop):
                        return _cancelled_response(model_name)
                    if not line:
                        continue

                    try:
                        chunk = json.loads(line)
                    except Exception:
                        continue

                    raw_final_data = chunk
                    msg = chunk.get("message", {})
                    c_delta = msg.get("content", "") or ""
                    t_delta = msg.get("thinking", "") or ""

                    if c_delta:
                        round_content += c_delta
                    if t_delta:
                        round_thinking += t_delta

                    # Parse streaming tool calls if emitted
                    tc_deltas = msg.get("tool_calls", [])
                    if tc_deltas and isinstance(tc_deltas, list):
                        for t in tc_deltas:
                            fn = t.get("function", {})
                            name = fn.get("name", "")
                            args = fn.get("arguments", {})
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    args = {"raw_input": args}
                            if name:
                                round_tool_calls.append(
                                    ToolCall(name=name, arguments=args, id=t.get("id"))
                                )

                    # Check for recall tag in either content or thinking
                    combined_check = round_content if "<recall>" in round_content else round_thinking
                    if "<recall>" in combined_check and "</recall>" in combined_check:
                        # Full recall tag received!
                        query = self.extract_recall_query(combined_check)
                        if query:
                            logger.info("Active Recall tag intercepted during streaming: '%s'", query)
                            interception_triggered = True

                            # Close HTTP stream before Ollama embed lookup (avoid concurrent requests).
                            resp.close()
                            resp = None

                            splice_text = self._splice_recall(query)

                            if on_recall_callback:
                                try:
                                    on_recall_callback(query, splice_text)
                                except Exception as cb_err:
                                    logger.warning("Error in on_recall_callback: %s", cb_err)

                            # Splice the recalled memory right after </recall>
                            if "</recall>" in round_thinking:
                                round_thinking = RECALL_TAG_PATTERN.sub(
                                    rf"<recall>\1</recall>{splice_text}", round_thinking, count=1
                                )
                                total_thinking += round_thinking
                                # Re-inject accumulated thought prefix for assistant continuation
                                assistant_prefix = f"<thought>\n{round_thinking}\n"
                            else:
                                round_content = RECALL_TAG_PATTERN.sub(
                                    rf"<recall>\1</recall>{splice_text}", round_content, count=1
                                )
                                total_content += round_content
                                assistant_prefix = round_content

                            current_messages.append({"role": "assistant", "content": assistant_prefix})
                            recall_count += 1
                            break

                    if chunk.get("done", False):
                        break

            except Exception as exc:
                if _stop_requested(should_stop):
                    logger.info("Ollama stream cancelled for model %s", model_name)
                    return _cancelled_response(model_name)
                logger.error("Error during streaming chat with recall: %s", exc)
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                return ModelResponse(
                    content=f"Error communicating with Ollama: {str(exc)}",
                    model=model_name,
                    raw={"error": str(exc)},
                )
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass

            if _stop_requested(should_stop):
                return _cancelled_response(model_name)

            if not interception_triggered:
                # Generation completed naturally without hitting new <recall> tags
                total_content += round_content
                total_thinking += round_thinking
                if round_tool_calls:
                    accumulated_tool_calls.extend(round_tool_calls)
                break

        # Fallback tool extraction from content if none parsed natively
        if not accumulated_tool_calls:
            accumulated_tool_calls = self._extract_json_tool_calls(total_content)

        # Parse <thought> tags if present in total_content
        thought_match = re.search(
            r"<(?:thought|thinking)>(.*?)</(?:thought|thinking)>", total_content, re.DOTALL
        )
        if thought_match:
            total_thinking = thought_match.group(1).strip()
            total_content = re.sub(
                r"<(?:thought|thinking)>.*?</(?:thought|thinking)>", "", total_content, flags=re.DOTALL
            ).strip()
        elif "<thought>" in total_content or "<thinking>" in total_content:
            unclosed_match = re.search(r"<(?:thought|thinking)>(.*)", total_content, re.DOTALL)
            if unclosed_match:
                total_thinking = (total_thinking + "\n" + unclosed_match.group(1).strip()).strip()
                total_content = re.sub(r"<(?:thought|thinking)>.*", "", total_content, flags=re.DOTALL).strip()

        return ModelResponse(
            content=total_content,
            tool_calls=accumulated_tool_calls,
            thinking=total_thinking,
            model=model_name,
            raw=raw_final_data,
        )

    def execute_openai_chat_with_recall(
        self,
        base_url: str,
        api_key: Optional[str],
        model_name: str,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        timeout: float = 180.0,
        headers: Optional[Dict[str, str]] = None,
        on_recall_callback: Optional[Callable[[str, str], None]] = None,
        on_response: Optional[Callable[[Any], None]] = None,
        should_stop: Optional[Callable[[], bool]] = None,
        extra_payload: Optional[Dict[str, Any]] = None,
        service_name: str = "Chutes AI",
    ) -> ModelResponse:
        """Stream OpenAI-compatible SSE chat completion, intercepting `<recall>` tags and splicing memories."""
        current_messages = list(messages)
        recall_count = 0
        total_thinking = ""
        total_content = ""
        accumulated_tool_calls: List[ToolCall] = []
        raw_final_data: Dict[str, Any] = {}

        url = f"{base_url.rstrip('/')}/chat/completions"
        req_headers = {"Content-Type": "application/json"}
        if api_key:
            req_headers["Authorization"] = f"Bearer {api_key}"
        if headers:
            req_headers.update(headers)

        while recall_count < self.max_recalls_per_turn:
            payload: Dict[str, Any] = {
                "model": model_name,
                "messages": current_messages,
                "stream": True,
            }
            if extra_payload:
                payload.update(extra_payload)
            if tools:
                payload["tools"] = tools
                payload["tool_choice"] = "auto"

            interception_triggered = False
            round_content = ""
            round_thinking = ""
            tool_call_deltas: Dict[int, Dict[str, Any]] = {}

            resp = None
            try:
                resp = requests.post(
                    url,
                    headers=req_headers,
                    json=payload,
                    stream=True,
                    timeout=timeout,
                )
                resp.raise_for_status()
                if on_response is not None:
                    on_response(resp)
                if _stop_requested(should_stop):
                    return _cancelled_response(model_name)

                for line in resp.iter_lines():
                    if _stop_requested(should_stop):
                        return _cancelled_response(model_name)
                    if not line:
                        continue

                    line_str = line.decode("utf-8") if isinstance(line, bytes) else line
                    if not line_str.startswith("data:"):
                        continue

                    body = line_str[5:].strip()
                    if not body:
                        continue
                    if body == "[DONE]":
                        break

                    try:
                        chunk = json.loads(body)
                    except Exception:
                        continue

                    raw_final_data = chunk
                    choices = chunk.get("choices", [])
                    if not choices:
                        continue
                    choice = choices[0]
                    delta = choice.get("delta", {})

                    c_delta = delta.get("content") or ""
                    t_delta = delta.get("reasoning_content") or ""

                    if c_delta:
                        round_content += c_delta
                    if t_delta:
                        round_thinking += t_delta

                    tc_deltas = delta.get("tool_calls", [])
                    if tc_deltas and isinstance(tc_deltas, list):
                        for tc in tc_deltas:
                            idx = tc.get("index", 0)
                            if idx not in tool_call_deltas:
                                tool_call_deltas[idx] = {
                                    "id": tc.get("id") or f"call_{idx}",
                                    "name": "",
                                    "arguments": "",
                                }
                            if tc.get("id"):
                                tool_call_deltas[idx]["id"] = tc["id"]
                            fn = tc.get("function", {})
                            if fn.get("name"):
                                tool_call_deltas[idx]["name"] = fn["name"]
                            if fn.get("arguments"):
                                tool_call_deltas[idx]["arguments"] += fn["arguments"]

                    combined_check = round_content if "<recall>" in round_content else round_thinking
                    if "<recall>" in combined_check and "</recall>" in combined_check:
                        query = self.extract_recall_query(combined_check)
                        if query:
                            logger.info("Active Recall tag intercepted in OpenAI stream: '%s'", query)
                            interception_triggered = True

                            resp.close()
                            resp = None

                            splice_text = self._splice_recall(query)

                            if on_recall_callback:
                                try:
                                    on_recall_callback(query, splice_text)
                                except Exception as cb_err:
                                    logger.warning("Error in on_recall_callback: %s", cb_err)

                            if "</recall>" in round_thinking:
                                round_thinking = RECALL_TAG_PATTERN.sub(
                                    rf"<recall>\1</recall>{splice_text}", round_thinking, count=1
                                )
                                total_thinking += round_thinking
                                assistant_prefix = f"<thought>\n{round_thinking}\n"
                            else:
                                round_content = RECALL_TAG_PATTERN.sub(
                                    rf"<recall>\1</recall>{splice_text}", round_content, count=1
                                )
                                total_content += round_content
                                assistant_prefix = round_content

                            current_messages.append({"role": "assistant", "content": assistant_prefix})
                            recall_count += 1
                            break

            except Exception as exc:
                if _stop_requested(should_stop):
                    logger.info("OpenAI stream cancelled for model %s", model_name)
                    return _cancelled_response(model_name)
                logger.error("Error during OpenAI streaming chat with recall: %s", exc)
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code == 429 or "429" in str(exc):
                    err_text = (
                        f"Error communicating with {service_name}: 429 Client Error "
                        "(Rate limit or concurrency quota exceeded). Please wait a moment "
                        "or switch provider preference to 'local' in Settings."
                    )
                else:
                    err_text = f"Error communicating with {service_name}: {exc}"
                return ModelResponse(
                    content=err_text,
                    model=model_name,
                    raw={"error": str(exc), "status_code": status_code},
                )
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass

            if _stop_requested(should_stop):
                return _cancelled_response(model_name)

            if not interception_triggered:
                total_content += round_content
                total_thinking += round_thinking
                for idx in sorted(tool_call_deltas.keys()):
                    tc_data = tool_call_deltas[idx]
                    args_str = tc_data["arguments"]
                    try:
                        parsed_args = json.loads(args_str) if args_str else {}
                    except Exception:
                        parsed_args = {"raw_input": args_str}
                    if tc_data["name"]:
                        accumulated_tool_calls.append(
                            ToolCall(
                                name=tc_data["name"],
                                arguments=parsed_args,
                                id=tc_data["id"]
                            )
                        )
                break

        if not accumulated_tool_calls:
            accumulated_tool_calls = self._extract_json_tool_calls(total_content)

        thought_match = re.search(
            r"<(?:thought|thinking)>(.*?)</(?:thought|thinking)>", total_content, re.DOTALL
        )
        if thought_match:
            total_thinking = (total_thinking + "\n" + thought_match.group(1).strip()).strip()
            total_content = re.sub(
                r"<(?:thought|thinking)>.*?</(?:thought|thinking)>", "", total_content, flags=re.DOTALL
            ).strip()
        elif "<thought>" in total_content or "<thinking>" in total_content:
            unclosed_match = re.search(r"<(?:thought|thinking)>(.*)", total_content, re.DOTALL)
            if unclosed_match:
                total_thinking = (total_thinking + "\n" + unclosed_match.group(1).strip()).strip()
                total_content = re.sub(r"<(?:thought|thinking)>.*", "", total_content, flags=re.DOTALL).strip()

        return ModelResponse(
            content=total_content,
            tool_calls=accumulated_tool_calls,
            thinking=total_thinking,
            model=model_name,
            raw=raw_final_data,
        )

    def _extract_json_tool_calls(self, text: str) -> List[ToolCall]:
        """Fallback tool extraction from markdown codeblocks or JSON snippets."""
        extracted: List[ToolCall] = []

        code_blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
        for block in code_blocks:
            try:
                parsed = json.loads(block)
                if isinstance(parsed, dict) and "name" in parsed:
                    args = parsed.get("arguments", parsed.get("parameters", {}))
                    extracted.append(ToolCall(name=parsed["name"], arguments=args))
            except Exception:
                pass

        tag_blocks = re.findall(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", text, re.DOTALL)
        for block in tag_blocks:
            try:
                parsed = json.loads(block)
                if isinstance(parsed, dict) and "name" in parsed:
                    args = parsed.get("arguments", {})
                    extracted.append(ToolCall(name=parsed["name"], arguments=args))
            except Exception:
                pass

        return extracted
