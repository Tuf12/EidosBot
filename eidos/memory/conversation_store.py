"""SQLite-backed conversation and message persistence store for EidosBot (~/.eidos/eidos.db)."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional
import uuid

logger = logging.getLogger(__name__)

DEFAULT_CONVERSATIONS_DB_PATH = Path.home() / ".eidos" / "eidos.db"


@dataclass
class Exchange:
    """One user message paired with the assistant message that followed it.

    ``message_id`` is the assistant message. That id is the conversation-index key.
    """

    conversation_id: str
    message_id: str
    user_text: str
    assistant_text: str
    created_at: int


def _generate_title_from_prompt(prompt: str, max_chars: int = 42) -> str:
    """Generate a clean, human-readable conversation title from the first prompt."""
    if not prompt:
        return "New Chat"

    # Strip code block fences or extract inner code content
    cleaned_full = re.sub(r"```[a-zA-Z0-9_\-\+]*\n?(.*?)```", r"\1", prompt, flags=re.DOTALL)

    # Take the first non-empty line
    lines = [line.strip() for line in cleaned_full.splitlines() if line.strip()]
    first_line = lines[0] if lines else prompt.strip()

    # Strip leading bullet/markdown markers like '- ', '* ', '# '
    cleaned = re.sub(r"^[\-*#>\s]+", "", first_line)
    # Strip backticks
    cleaned = cleaned.replace("`", "").strip()
    if not cleaned:
        cleaned = first_line

    # Truncate at word boundary if possible
    if len(cleaned) <= max_chars:
        title = cleaned
    else:
        truncated = cleaned[:max_chars]
        last_space = truncated.rfind(" ")
        if last_space > 15:
            title = truncated[:last_space] + "..."
        else:
            title = truncated + "..."

    # Capitalize first letter
    return title[:1].upper() + title[1:] if title else "New Chat"


class ConversationStore:
    """
    Manages persistent SQLite storage of conversations and message history.
    Stores conversations, forks, and messages in ~/.eidos/eidos.db.
    """

    def __init__(self, db_path: Optional[str | Path] = None):
        if db_path == ":memory:":
            self.db_path = ":memory:"
        else:
            self.db_path = Path(os.path.expanduser(str(db_path or DEFAULT_CONVERSATIONS_DB_PATH)))
        self._lock = threading.Lock()
        self._last_ts: int = 0
        self._ensure_storage()
        self._conn = sqlite3.connect(
            str(self.db_path) if self.db_path != ":memory:" else ":memory:",
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_database()

    def _get_timestamp_ms(self) -> int:
        """Return strictly monotonic millisecond timestamp to prevent clock collisions."""
        now_ms = int(time.time() * 1000)
        if now_ms <= self._last_ts:
            now_ms = self._last_ts + 1
        self._last_ts = now_ms
        return now_ms

    def _ensure_storage(self) -> None:
        """Create parent directory if necessary."""
        if self.db_path != ":memory:" and isinstance(self.db_path, Path):
            try:
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.error("Failed to create conversation database directory %s: %s", self.db_path.parent, e)

    def _init_database(self) -> None:
        """Create relational conversation and message tables matching eidos.db schema."""
        with self._lock:
            # Enable foreign keys and WAL journal mode
            try:
                self._conn.execute("PRAGMA foreign_keys = ON;")
                if self.db_path != ":memory:":
                    self._conn.execute("PRAGMA journal_mode = WAL;")
            except Exception as e:
                logger.debug("Could not set pragmas on conversation DB: %s", e)

            # 1. Conversation Table
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS Conversation (
                    id TEXT PRIMARY KEY,
                    userId TEXT NOT NULL,
                    title TEXT NOT NULL,
                    modelConfig TEXT NOT NULL,
                    createdAt INTEGER NOT NULL,
                    updatedAt INTEGER NOT NULL
                );
                """
            )

            # 2. Message Table
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS Message (
                    id TEXT PRIMARY KEY,
                    conversationId TEXT NOT NULL,
                    parentId TEXT,
                    content TEXT NOT NULL,
                    role TEXT NOT NULL,
                    isMainThread INTEGER NOT NULL DEFAULT 1,
                    createdAt INTEGER NOT NULL,
                    metadata TEXT,
                    thread TEXT NOT NULL DEFAULT 'main',
                    FOREIGN KEY (conversationId) REFERENCES Conversation(id) ON DELETE CASCADE,
                    FOREIGN KEY (parentId) REFERENCES Message(id) ON DELETE SET NULL
                );
                """
            )

            # 3. ConversationFork Table
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ConversationFork (
                    id TEXT PRIMARY KEY,
                    conversationId TEXT NOT NULL,
                    forkPointMessageId TEXT NOT NULL,
                    selectedText TEXT NOT NULL,
                    selectionStart INTEGER NOT NULL,
                    selectionEnd INTEGER NOT NULL,
                    isActive INTEGER NOT NULL DEFAULT 1,
                    createdAt INTEGER NOT NULL,
                    FOREIGN KEY (conversationId) REFERENCES Conversation(id) ON DELETE CASCADE,
                    FOREIGN KEY (forkPointMessageId) REFERENCES Message(id) ON DELETE CASCADE
                );
                """
            )

            # 4. ForkMessage Table
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ForkMessage (
                    id TEXT PRIMARY KEY,
                    forkId TEXT NOT NULL,
                    parentId TEXT,
                    content TEXT NOT NULL,
                    role TEXT NOT NULL,
                    createdAt INTEGER NOT NULL,
                    metadata TEXT,
                    FOREIGN KEY (forkId) REFERENCES ConversationFork(id) ON DELETE CASCADE,
                    FOREIGN KEY (parentId) REFERENCES ForkMessage(id) ON DELETE SET NULL
                );
                """
            )

            # Indices
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_conversation ON Message(conversationId);"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_parent ON Message(parentId);"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fork_conversation ON ConversationFork(conversationId);"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fork_message_fork ON ForkMessage(forkId);"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fork_message_parent ON ForkMessage(parentId);"
            )
            self._ensure_scope_columns()
            self._conn.commit()

    def _ensure_scope_columns(self) -> None:
        """Add per-conversation job scope and message thread columns on existing databases."""
        columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(Conversation)").fetchall()
        }
        if "jobId" not in columns:
            self._conn.execute("ALTER TABLE Conversation ADD COLUMN jobId TEXT")
        if "integrationFocus" not in columns:
            self._conn.execute("ALTER TABLE Conversation ADD COLUMN integrationFocus TEXT")
        if "residue" not in columns:
            self._conn.execute("ALTER TABLE Conversation ADD COLUMN residue TEXT")

        msg_columns = {
            row[1] for row in self._conn.execute("PRAGMA table_info(Message)").fetchall()
        }
        if "thread" not in msg_columns:
            self._conn.execute("ALTER TABLE Message ADD COLUMN thread TEXT NOT NULL DEFAULT 'main'")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_conv_thread ON Message(conversationId, thread);"
            )

    def get_conversation_scope(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        """Return the job scope bound to a conversation.

        ``bound`` is false until this conversation has been given an explicit scope.
        An explicit empty scope (new chat) is bound with no job and no integration.
        """
        with self._lock:
            cursor = self._conn.execute(
                """
                SELECT jobId, integrationFocus
                FROM Conversation
                WHERE id = ?
                """,
                (conversation_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            job_raw = row["jobId"]
            integration_raw = row["integrationFocus"]
            return {
                "bound": job_raw is not None or integration_raw is not None,
                "job_id": job_raw.strip() if isinstance(job_raw, str) and job_raw.strip() else None,
                "integration_focus": (
                    integration_raw.strip()
                    if isinstance(integration_raw, str) and integration_raw.strip()
                    else None
                ),
            }

    def set_conversation_scope(
        self,
        conversation_id: str,
        job_id: Optional[str] = None,
        integration_focus: Optional[str] = None,
    ) -> None:
        """Bind a job or standalone integration to this conversation.

        Empty values are stored explicitly so a new chat stays unscoped instead of
        inheriting another conversation's focus. Does not bump updatedAt.
        """
        job_val = str(job_id).strip() if job_id else ""
        integration_val = "" if job_val else (str(integration_focus).strip() if integration_focus else "")
        with self._lock:
            self._conn.execute(
                """
                UPDATE Conversation
                SET jobId = ?, integrationFocus = ?
                WHERE id = ?
                """,
                (job_val, integration_val, conversation_id),
            )
            self._conn.commit()

    def get_residue(self, conversation_id: str) -> str:
        """Return the stored residue summary, or an empty string when none exists."""
        with self._lock:
            row = self._conn.execute(
                "SELECT residue FROM Conversation WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if not row:
                return ""
            raw = row["residue"]
            return raw.strip() if isinstance(raw, str) else ""

    def set_residue(self, conversation_id: str, text: str) -> None:
        """Store a residue summary on the conversation. Does not change job scope."""
        with self._lock:
            self._conn.execute(
                "UPDATE Conversation SET residue = ? WHERE id = ?",
                (text or "", conversation_id),
            )
            self._conn.commit()

    def iter_exchanges(self, conversation_id: Optional[str] = None) -> List[Exchange]:
        """Pair each user message with the next assistant message.

        Roles other than user and assistant are skipped. ``conversation_id``
        None walks every conversation, oldest conversation first.
        """
        with self._lock:
            if conversation_id:
                conv_ids = [conversation_id]
            else:
                rows = self._conn.execute(
                    "SELECT id FROM Conversation ORDER BY createdAt ASC"
                ).fetchall()
                conv_ids = [row["id"] for row in rows]
            exchanges: List[Exchange] = []
            for conv_id in conv_ids:
                messages = self._conn.execute(
                    """
                    SELECT id, content, role, createdAt
                    FROM Message
                    WHERE conversationId = ? AND (thread = 'main' OR thread IS NULL)
                    ORDER BY createdAt ASC
                    """,
                    (conv_id,),
                ).fetchall()
                pending_user = None
                for message in messages:
                    role = (message["role"] or "").upper()
                    if role == "USER":
                        pending_user = message
                    elif role == "ASSISTANT" and pending_user is not None:
                        exchanges.append(
                            Exchange(
                                conversation_id=conv_id,
                                message_id=message["id"],
                                user_text=pending_user["content"] or "",
                                assistant_text=message["content"] or "",
                                created_at=int(message["createdAt"]),
                            )
                        )
                        pending_user = None
            return exchanges

    def create_conversation(
        self,
        title: str = "New Chat",
        model_config: Optional[Dict[str, Any]] = None,
        user_id: str = "default_user",
    ) -> str:
        """Create a new conversation session and persist it to SQLite."""
        conv_id = str(uuid.uuid4())
        config_str = json.dumps(model_config or {"provider": "local", "model": "chatgpt-oss-20b"})

        with self._lock:
            now_ms = self._get_timestamp_ms()
            self._conn.execute(
                """
                INSERT INTO Conversation (id, userId, title, modelConfig, createdAt, updatedAt)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (conv_id, user_id, title, config_str, now_ms, now_ms),
            )
            self._conn.commit()

        logger.debug("Created conversation %s ('%s')", conv_id, title)
        return conv_id

    def get_conversation(self, conversation_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve conversation metadata by ID."""
        with self._lock:
            cursor = self._conn.execute(
                """
                SELECT id, userId, title, modelConfig, createdAt, updatedAt
                FROM Conversation
                WHERE id = ?
                """,
                (conversation_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            return dict(row)

    def get_most_recent_conversation(self) -> Optional[Dict[str, Any]]:
        """Retrieve the most recently active / updated conversation."""
        with self._lock:
            cursor = self._conn.execute(
                """
                SELECT id, userId, title, modelConfig, createdAt, updatedAt
                FROM Conversation
                ORDER BY updatedAt DESC, rowid DESC
                LIMIT 1
                """
            )
            row = cursor.fetchone()
            if not row:
                return None
            return dict(row)

    def get_or_create_active_conversation_id(self, default_title: str = "New Chat") -> str:
        """
        Return the ID of the most recent conversation if available,
        otherwise create a new conversation and return its ID.
        """
        recent = self.get_most_recent_conversation()
        if recent and recent.get("id"):
            return recent["id"]
        return self.create_conversation(title=default_title)

    def list_conversations(
        self,
        limit: int = 200,
        search_query: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        List conversations ordered by most recently updated.
        Includes total message count and preview of the latest message.
        """
        with self._lock:
            if search_query and search_query.strip():
                pattern = f"%{search_query.strip()}%"
                cursor = self._conn.execute(
                    """
                    SELECT c.id, c.userId, c.title, c.modelConfig, c.createdAt, c.updatedAt,
                           COUNT(m.id) AS message_count,
                           (SELECT content FROM Message WHERE conversationId = c.id ORDER BY createdAt DESC, rowid DESC LIMIT 1) AS last_preview
                    FROM Conversation c
                    LEFT JOIN Message m ON m.conversationId = c.id
                    WHERE c.title LIKE ? OR c.id IN (SELECT conversationId FROM Message WHERE content LIKE ?)
                    GROUP BY c.id
                    ORDER BY c.updatedAt DESC, c.rowid DESC
                    LIMIT ?
                    """,
                    (pattern, pattern, limit),
                )
            else:
                cursor = self._conn.execute(
                    """
                    SELECT c.id, c.userId, c.title, c.modelConfig, c.createdAt, c.updatedAt,
                           COUNT(m.id) AS message_count,
                           (SELECT content FROM Message WHERE conversationId = c.id ORDER BY createdAt DESC, rowid DESC LIMIT 1) AS last_preview
                    FROM Conversation c
                    LEFT JOIN Message m ON m.conversationId = c.id
                    GROUP BY c.id
                    ORDER BY c.updatedAt DESC, c.rowid DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            rows = cursor.fetchall()
            return [dict(r) for r in rows]

    def update_conversation_title(self, conversation_id: str, title: str) -> None:
        """Update conversation title and bump updatedAt timestamp."""
        with self._lock:
            now_ms = self._get_timestamp_ms()
            self._conn.execute(
                """
                UPDATE Conversation
                SET title = ?, updatedAt = ?
                WHERE id = ?
                """,
                (title, now_ms, conversation_id),
            )
            self._conn.commit()

    def touch_conversation(self, conversation_id: str) -> None:
        """Bump updatedAt timestamp for a conversation."""
        with self._lock:
            now_ms = self._get_timestamp_ms()
            self._conn.execute(
                "UPDATE Conversation SET updatedAt = ? WHERE id = ?",
                (now_ms, conversation_id),
            )
            self._conn.commit()

    def delete_conversation(self, conversation_id: str) -> bool:
        """Delete conversation and all its messages."""
        with self._lock:
            # Delete child messages first (in case foreign key cascade is disabled)
            self._conn.execute("DELETE FROM Message WHERE conversationId = ?", (conversation_id,))
            self._conn.execute("DELETE FROM ConversationFork WHERE conversationId = ?", (conversation_id,))
            cursor = self._conn.execute("DELETE FROM Conversation WHERE id = ?", (conversation_id,))
            self._conn.commit()
            return cursor.rowcount > 0

    def clear_conversation_messages(self, conversation_id: str) -> None:
        """Remove all messages from a conversation without deleting the conversation container."""
        with self._lock:
            now_ms = self._get_timestamp_ms()
            self._conn.execute("DELETE FROM Message WHERE conversationId = ?", (conversation_id,))
            self._conn.execute("DELETE FROM ConversationFork WHERE conversationId = ?", (conversation_id,))
            self._conn.execute(
                "UPDATE Conversation SET updatedAt = ? WHERE id = ?",
                (now_ms, conversation_id),
            )
            self._conn.commit()

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        parent_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        thread: str = "main",
    ) -> str:
        """
        Append a message to the active conversation.
        Normalizes role to uppercase (USER, ASSISTANT, ERROR, TOOL, THOUGHT, SYSTEM).
        If conversation title is still default 'New Chat' and role is USER on the main thread,
        automatically derives a clean descriptive title from the prompt.
        """
        msg_id = str(uuid.uuid4())
        role_upper = (role or "ASSISTANT").upper()
        meta_str = json.dumps(metadata) if metadata else None
        thread_clean = (thread or "main").strip().lower()
        is_main = 1 if thread_clean == "main" else 0

        with self._lock:
            now_ms = self._get_timestamp_ms()
            # Ensure conversation exists; if not, create it
            cursor = self._conn.execute(
                "SELECT title FROM Conversation WHERE id = ?",
                (conversation_id,),
            )
            row = cursor.fetchone()
            current_title = row["title"] if row else None

            if current_title is None:
                # Auto-create conversation container
                new_title = _generate_title_from_prompt(content) if (role_upper == "USER" and is_main) else "New Chat"
                self._conn.execute(
                    """
                    INSERT INTO Conversation (id, userId, title, modelConfig, createdAt, updatedAt)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (conversation_id, "default_user", new_title, "{}", now_ms, now_ms),
                )
            elif role_upper == "USER" and is_main and (current_title == "New Chat" or not current_title.strip()):
                # Auto-title conversation on first main-thread user turn
                new_title = _generate_title_from_prompt(content)
                self._conn.execute(
                    "UPDATE Conversation SET title = ?, updatedAt = ? WHERE id = ?",
                    (new_title, now_ms, conversation_id),
                )
            else:
                self._conn.execute(
                    "UPDATE Conversation SET updatedAt = ? WHERE id = ?",
                    (now_ms, conversation_id),
                )

            # Insert message
            self._conn.execute(
                """
                INSERT INTO Message (id, conversationId, parentId, content, role, isMainThread, createdAt, metadata, thread)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg_id, conversation_id, parent_id, content, role_upper, is_main, now_ms, meta_str, thread_clean),
            )
            self._conn.commit()

        logger.debug("Appended %s message %s (thread=%s) to conversation %s", role_upper, msg_id, thread_clean, conversation_id)
        return msg_id

    def add_intercom_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        parent_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Append an out-of-band Intercom conversation message (thread='intercom')."""
        return self.add_message(
            conversation_id=conversation_id,
            role=role,
            content=content,
            parent_id=parent_id,
            metadata=metadata,
            thread="intercom",
        )

    def get_messages(
        self,
        conversation_id: str,
        limit: Optional[int] = None,
        thread: Optional[str] = "main",
    ) -> List[Dict[str, Any]]:
        """
        Fetch messages for a conversation ordered chronologically.
        If thread is 'main' (default), returns primary task messages.
        If thread is 'intercom', returns Intercom sidecar messages.
        If thread is 'all' or None, returns all messages across threads.
        """
        with self._lock:
            query = """
                SELECT id, conversationId, parentId, content, role, isMainThread, createdAt, metadata, thread
                FROM Message
                WHERE conversationId = ?
            """
            params: list = [conversation_id]
            if thread == "main":
                query += " AND (thread = 'main' OR thread IS NULL)"
            elif thread == "intercom":
                query += " AND thread = 'intercom'"
            elif thread and thread != "all":
                query += " AND thread = ?"
                params.append(thread)

            if limit is not None and limit > 0:
                query += " ORDER BY createdAt DESC, rowid DESC LIMIT ?"
                params.append(limit)
            else:
                query += " ORDER BY createdAt ASC, rowid ASC"

            cursor = self._conn.execute(query, params)
            rows = cursor.fetchall()
            if limit is not None and limit > 0:
                rows = list(reversed(rows))
            result = []
            for r in rows:
                item = dict(r)
                if item.get("metadata"):
                    try:
                        item["metadata"] = json.loads(item["metadata"])
                    except Exception:
                        pass
                result.append(item)
            return result

    def get_intercom_messages(
        self,
        conversation_id: str,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch chronological Intercom sidecar messages for a conversation."""
        return self.get_messages(conversation_id, limit=limit, thread="intercom")

    def promote_intercom_message(
        self,
        message_id: str,
        conversation_id: str,
    ) -> bool:
        """Promote an Intercom message into the main conversation thread."""
        with self._lock:
            row = self._conn.execute(
                "SELECT id, content, role, metadata FROM Message WHERE id = ? AND conversationId = ?",
                (message_id, conversation_id),
            ).fetchone()
            if not row:
                return False

            now_ms = self._get_timestamp_ms()
            promoted_id = str(uuid.uuid4())
            orig_content = row["content"]
            orig_role = row["role"]

            promoted_content = f"[Promoted from Intercom ({orig_role})]: {orig_content}"
            promoted_meta = {
                "promoted_from_id": message_id,
                "original_role": orig_role,
                "promoted_at": now_ms,
            }

            self._conn.execute(
                """
                INSERT INTO Message (id, conversationId, parentId, content, role, isMainThread, createdAt, metadata, thread)
                VALUES (?, ?, ?, ?, 'USER', 1, ?, ?, 'main')
                """,
                (promoted_id, conversation_id, message_id, promoted_content, now_ms, json.dumps(promoted_meta)),
            )
            self._conn.commit()
            logger.info("Promoted Intercom message %s into main thread as %s", message_id, promoted_id)
            return True

    def update_message(self, message_id: str, content: str) -> bool:
        """Update content of an existing message."""
        with self._lock:
            now_ms = self._get_timestamp_ms()
            cursor = self._conn.execute(
                """
                UPDATE Message
                SET content = ?
                WHERE id = ?
                """,
                (content, message_id),
            )
            self._conn.execute(
                """
                UPDATE Conversation
                SET updatedAt = ?
                WHERE id = (SELECT conversationId FROM Message WHERE id = ?)
                """,
                (now_ms, message_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def delete_message(self, message_id: str) -> bool:
        """Delete a specific message by ID."""
        with self._lock:
            cursor = self._conn.execute("DELETE FROM Message WHERE id = ?", (message_id,))
            self._conn.commit()
            return cursor.rowcount > 0

    def delete_messages_after(self, conversation_id: str, message_id: str, inclusive: bool = False) -> int:
        """Delete messages that were created after (or starting from) the given message in a conversation."""
        with self._lock:
            cursor = self._conn.execute("SELECT createdAt FROM Message WHERE id = ?", (message_id,))
            row = cursor.fetchone()
            if not row:
                return 0
            target_ts = row["createdAt"]
            op = ">=" if inclusive else ">"
            del_cursor = self._conn.execute(
                f"DELETE FROM Message WHERE conversationId = ? AND createdAt {op} ?",
                (conversation_id, target_ts),
            )
            self._conn.commit()
            return del_cursor.rowcount

    def close(self) -> None:
        """Close SQLite database connection cleanly."""
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
