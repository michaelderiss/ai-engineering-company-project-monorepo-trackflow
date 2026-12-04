"""In-memory publish/subscribe for chat events per session.

Implements the BRIEFING's requirement:
    "Use one channel per session (for example, chat.<session_id>) so the
     producer (the agent generating tokens) stays decoupled from the consumers
     (subscribed WebSocket connections)."

Events match the Part 2 BRIEFING specification:
    token_chunk, interrupt_requested, generation_interrupted,
    generation_completed, session_snapshot, user_message.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from threading import Lock
from typing import Any, AsyncGenerator

logger = logging.getLogger(__name__)

# ── Event types ──────────────────────────────────────────────────────────


@dataclass
class TokenChunkEvent:
    session_id: str
    token: str
    sequence: int
    message_id: str

    def to_dict(self) -> dict:
        return {
            "event": "token_chunk",
            "data": {
                "session_id": self.session_id,
                "token": self.token,
                "sequence": self.sequence,
                "message_id": self.message_id,
            },
        }


@dataclass
class GenerationCompletedEvent:
    session_id: str
    message_id: str

    def to_dict(self) -> dict:
        return {
            "event": "generation_completed",
            "data": {
                "session_id": self.session_id,
                "message_id": self.message_id,
            },
        }


@dataclass
class GenerationInterruptedEvent:
    session_id: str
    message_id: str
    status: str = "interrupted"

    def to_dict(self) -> dict:
        return {
            "event": "generation_interrupted",
            "data": {
                "session_id": self.session_id,
                "message_id": self.message_id,
                "status": self.status,
            },
        }


@dataclass
class UserMessageEvent:
    session_id: str
    text: str
    message_id: str

    def to_dict(self) -> dict:
        return {
            "event": "user_message",
            "data": {
                "session_id": self.session_id,
                "text": self.text,
                "message_id": self.message_id,
            },
        }


@dataclass
class InterruptRequestedEvent:
    session_id: str
    new_input: str
    message_id: str

    def to_dict(self) -> dict:
        return {
            "event": "interrupt_requested",
            "data": {
                "session_id": self.session_id,
                "new_input": self.new_input,
                "message_id": self.message_id,
            },
        }


@dataclass
class SessionSnapshotEvent:
    session_id: str
    messages: list[dict[str, Any]]

    def to_dict(self) -> dict:
        return {
            "event": "session_snapshot",
            "data": {
                "session_id": self.session_id,
                "messages": self.messages,
            },
        }


ChatEvent = (
    TokenChunkEvent
    | GenerationCompletedEvent
    | GenerationInterruptedEvent
    | UserMessageEvent
    | InterruptRequestedEvent
    | SessionSnapshotEvent
)


# ── Pub/Sub ──────────────────────────────────────────────────────────────


class ChatPubSub:
    """In-memory pub/sub. One channel per ``chat.<session_id>``.

    The producer (agent stream) publishes ``ChatEvent`` instances to the
    channel. Each WebSocket consumer subscribes to its session's channel and
    receives every event published there.

    For a multi-process deployment, replace the in-memory channels with Redis
    Pub/Sub keyspaced as ``chat:<session_id>``.
    """

    def __init__(self) -> None:
        self._channels: dict[str, set[asyncio.Queue[str]]] = {}
        self._lock = Lock()
        self._max_queue = 512

    def subscribe(self, session_id: str) -> asyncio.Queue[str]:
        """Return a new queue for a subscriber on this session's channel."""
        channel = f"chat.{session_id}"
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._max_queue)
        with self._lock:
            self._channels.setdefault(channel, set()).add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[str]) -> None:
        channel = f"chat.{session_id}"
        with self._lock:
            consumers = self._channels.get(channel)
            if consumers:
                consumers.discard(queue)
                if not consumers:
                    del self._channels[channel]

    async def publish(self, session_id: str, event: ChatEvent) -> None:
        """Serialize and push an event to every subscriber on the channel."""
        payload = json.dumps(event.to_dict())
        channel = f"chat.{session_id}"
        with self._lock:
            consumers = list(self._channels.get(channel, set()))
        stale: list[asyncio.Queue[str]] = []
        for queue in consumers:
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                # Drop oldest event for slow consumers
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                try:
                    queue.put_nowait(payload)
                except asyncio.QueueFull:
                    stale.append(queue)
            except Exception:
                stale.append(queue)
        if stale:
            with self._lock:
                consumers = self._channels.get(channel)
                if consumers:
                    for q in stale:
                        consumers.discard(q)

    async def read_events(
        self, session_id: str, queue: asyncio.Queue[str]
    ) -> AsyncGenerator[str, None]:
        """Yield serialized JSON events from the queue until cancelled."""
        try:
            while True:
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=30)
                    yield payload
                except asyncio.TimeoutError:
                    # Send keepalive comment
                    yield json.dumps({"event": ":keepalive", "data": {}})
        except asyncio.CancelledError:
            pass
        finally:
            self.unsubscribe(session_id, queue)


_pubsub: ChatPubSub | None = None
_pubsub_lock = Lock()


def get_pubsub() -> ChatPubSub:
    global _pubsub
    with _pubsub_lock:
        if _pubsub is None:
            _pubsub = ChatPubSub()
        return _pubsub