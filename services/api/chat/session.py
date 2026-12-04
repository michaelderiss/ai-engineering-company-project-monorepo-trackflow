"""Chat session entity and in-memory store.

Matches the Part 2 BRIEFING ChatSession specification:
- ``session_id``, ``agent_id`` (``first_line_cx``), ``user_id``, ``client_id``,
  ``status`` (``active``, ``interrupted``, ``closed``), ``created_at``
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from threading import Lock
from typing import Literal

ChatStatus = Literal["active", "interrupted", "closed"]

logger = logging.getLogger(__name__)


class ChatSession:
    """A persistent chat session between a client and the first-line CX agent."""

    def __init__(
        self,
        session_id: str,
        user_id: int,
        client_id: str | None = None,
        status: ChatStatus = "active",
        created_at: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.agent_id: str = "first_line_cx"
        self.user_id = user_id
        self.client_id = client_id
        self.status = status
        self.created_at = created_at or datetime.now(timezone.utc).isoformat()
        self._message_counter: int = 0

    def next_message_id(self) -> str:
        self._message_counter += 1
        return f"msg_{self.session_id}_{self._message_counter:04d}"

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "client_id": self.client_id,
            "status": self.status,
            "created_at": self.created_at,
        }


class ChatSessionStore:
    """Thread-safe in-memory store for chat sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, ChatSession] = {}
        self._lock = Lock()

    def get_or_create(
        self,
        session_id: str,
        user_id: int,
        client_id: str | None = None,
    ) -> ChatSession:
        with self._lock:
            existing = self._sessions.get(session_id)
            if existing:
                return existing
            session = ChatSession(
                session_id=session_id,
                user_id=user_id,
                client_id=client_id,
            )
            self._sessions[session_id] = session
            logger.info("Created chat session %s for user %s", session_id, user_id)
            return session

    def get(self, session_id: str) -> ChatSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def set_status(self, session_id: str, status: ChatStatus) -> None:
        with self._lock:
            session = self._sessions.get(session_id)
            if session:
                session.status = status

    def to_dict(self, session_id: str) -> dict | None:
        session = self.get(session_id)
        return session.to_dict() if session else None


_store: ChatSessionStore | None = None
_store_lock = Lock()


def get_session_store() -> ChatSessionStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = ChatSessionStore()
        return _store