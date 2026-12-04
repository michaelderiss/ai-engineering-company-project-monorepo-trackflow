"""WebSocket chat module for TrackFlow's first-line CX agent (M10 Part 2).

Provides the in-memory pub/sub layer, chat session management, and the
WebSocket endpoint that streams the agent's response token by token and
handles client interrupt signals.
"""

from services.api.chat.session import (
    ChatSession,
    ChatSessionStore,
    get_session_store,
)
from services.api.chat.pubsub import (
    ChatEvent,
    ChatPubSub,
    get_pubsub,
    TokenChunkEvent,
    GenerationCompletedEvent,
    GenerationInterruptedEvent,
    UserMessageEvent,
    SessionSnapshotEvent,
)
from services.api.chat.websocket import router as ws_router

__all__ = [
    "ChatSession",
    "ChatSessionStore",
    "get_session_store",
    "ChatEvent",
    "ChatPubSub",
    "get_pubsub",
    "TokenChunkEvent",
    "GenerationCompletedEvent",
    "GenerationInterruptedEvent",
    "UserMessageEvent",
    "SessionSnapshotEvent",
    "ws_router",
]