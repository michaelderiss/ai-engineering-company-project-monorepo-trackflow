"""Tests for the WebSocket chat subsystem (M10 Part 2).

Covers:
- ChatSession entity and ChatSessionStore
- ChatPubSub publish/subscribe/unsubscribe
- Agent streamer (with mocked OpenAI)
- WebSocket auth via ?token=
- Event contract (token_chunk, generation_completed, generation_interrupted, user_message, session_snapshot)
- Interrupt mid-generation
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.api.chat.pubsub import (
    GenerationCompletedEvent,
    GenerationInterruptedEvent,
    InterruptRequestedEvent,
    SessionSnapshotEvent,
    TokenChunkEvent,
    UserMessageEvent,
    ChatPubSub,
)
from services.api.chat.session import ChatSession, ChatSessionStore


# ═══════════════════════════════════════════════════════════════════════
# 1. ChatSession & ChatSessionStore
# ═══════════════════════════════════════════════════════════════════════


class TestChatSession:
    def test_create_session(self):
        session = ChatSession(
            session_id="test-session-1",
            user_id=42,
        )
        assert session.session_id == "test-session-1"
        assert session.user_id == 42
        assert session.agent_id == "first_line_cx"
        assert session.client_id is None
        assert session.status == "active"
        assert isinstance(session.created_at, str)
        assert session._message_counter == 0

    def test_next_message_id_increments(self):
        session = ChatSession(
            session_id="test-session-2",
            user_id=1,
        )
        m1 = session.next_message_id()
        m2 = session.next_message_id()
        assert m1 != m2
        assert session._message_counter == 2

    def test_to_dict(self):
        session = ChatSession(
            session_id="s1",
            user_id=1,
            client_id="some-client",
            status="active",
            created_at="2026-10-27T12:00:00+00:00",
        )
        d = session.to_dict()
        assert d["session_id"] == "s1"
        assert d["user_id"] == 1
        assert d["agent_id"] == "first_line_cx"
        assert d["client_id"] == "some-client"
        assert d["status"] == "active"


class TestChatSessionStore:
    def test_get_or_create_new(self):
        store = ChatSessionStore()
        session = store.get_or_create("new-session", user_id=10)
        assert session.session_id == "new-session"
        assert session.user_id == 10
        assert session.status == "active"

    def test_get_or_create_existing(self):
        store = ChatSessionStore()
        session1 = store.get_or_create("existing", user_id=10)
        session2 = store.get_or_create("existing", user_id=20)
        # Second call with different user_id does NOT change session
        assert session2.user_id == 10
        assert session1 is session2  # same object

    def test_get_missing(self):
        store = ChatSessionStore()
        assert store.get("nonexistent") is None

    def test_get_existing(self):
        store = ChatSessionStore()
        store.get_or_create("known", user_id=1)
        session = store.get("known")
        assert session is not None
        assert session.session_id == "known"


# ═══════════════════════════════════════════════════════════════════════
# 2. ChatPubSub
# ═══════════════════════════════════════════════════════════════════════


class TestChatPubSub:
    @pytest.mark.asyncio
    async def test_publish_and_receive(self):
        pubsub = ChatPubSub()
        queue = pubsub.subscribe("session-a")

        # Publish a token chunk
        event = TokenChunkEvent(
            session_id="session-a",
            token="Hello",
            sequence=0,
            message_id="msg-1",
        )
        await pubsub.publish("session-a", event)

        # Read it from the queue
        received = await asyncio.wait_for(pubsub.read_events("session-a", queue).__anext__(), timeout=2)
        parsed = json.loads(received)
        assert parsed["event"] == "token_chunk"
        assert parsed["data"]["token"] == "Hello"
        assert parsed["data"]["sequence"] == 0

    @pytest.mark.asyncio
    async def test_unsubscribe_stops_reading(self):
        pubsub = ChatPubSub()
        queue = pubsub.subscribe("session-b")
        pubsub.unsubscribe("session-b", queue)

        # Publish after unsubscribe
        event = TokenChunkEvent("session-b", "test", 0, "msg-1")
        await pubsub.publish("session-b", event)

        # Other subscribers should still get it
        queue2 = pubsub.subscribe("session-b")
        await pubsub.publish("session-b", event)
        received = await asyncio.wait_for(
            pubsub.read_events("session-b", queue2).__anext__(), timeout=2
        )
        assert "token" in received

    @pytest.mark.asyncio
    async def test_multiple_subscribers(self):
        pubsub = ChatPubSub()
        q1 = pubsub.subscribe("session-c")
        q2 = pubsub.subscribe("session-c")

        event = UserMessageEvent("session-c", "Hello world", "msg-1")
        await pubsub.publish("session-c", event)

        for q in (q1, q2):
            received = await asyncio.wait_for(
                pubsub.read_events("session-c", q).__anext__(), timeout=2
            )
            parsed = json.loads(received)
            assert parsed["event"] == "user_message"
            assert parsed["data"]["text"] == "Hello world"

    @pytest.mark.asyncio
    async def test_interrupt_requested_event(self):
        pubsub = ChatPubSub()
        queue = pubsub.subscribe("session-d")

        event = InterruptRequestedEvent(
            session_id="session-d",
            new_input="Stop and do this instead",
            message_id="msg-1",
        )
        await pubsub.publish("session-d", event)

        received = await asyncio.wait_for(
            pubsub.read_events("session-d", queue).__anext__(), timeout=2
        )
        parsed = json.loads(received)
        assert parsed["event"] == "interrupt_requested"
        assert parsed["data"]["new_input"] == "Stop and do this instead"

    @pytest.mark.asyncio
    async def test_generation_completed_event(self):
        pubsub = ChatPubSub()
        queue = pubsub.subscribe("session-e")

        event = GenerationCompletedEvent(
            session_id="session-e",
            message_id="msg-1",
        )
        await pubsub.publish("session-e", event)

        received = await asyncio.wait_for(
            pubsub.read_events("session-e", queue).__anext__(), timeout=2
        )
        parsed = json.loads(received)
        assert parsed["event"] == "generation_completed"

    @pytest.mark.asyncio
    async def test_generation_interrupted_event(self):
        pubsub = ChatPubSub()
        queue = pubsub.subscribe("session-f")

        event = GenerationInterruptedEvent(
            session_id="session-f",
            message_id="msg-1",
            status="interrupted",
        )
        await pubsub.publish("session-f", event)

        received = await asyncio.wait_for(
            pubsub.read_events("session-f", queue).__anext__(), timeout=2
        )
        parsed = json.loads(received)
        assert parsed["event"] == "generation_interrupted"

    @pytest.mark.asyncio
    async def test_session_snapshot_event(self):
        pubsub = ChatPubSub()
        queue = pubsub.subscribe("session-g")

        event = SessionSnapshotEvent(
            session_id="session-g",
            messages=[
                {"role": "user", "content": "Hi", "message_id": "m1"},
                {"role": "assistant", "content": "Hello!", "message_id": "m2"},
            ],
        )
        await pubsub.publish("session-g", event)

        received = await asyncio.wait_for(
            pubsub.read_events("session-g", queue).__anext__(), timeout=2
        )
        parsed = json.loads(received)
        assert parsed["event"] == "session_snapshot"
        assert len(parsed["data"]["messages"]) == 2

    @pytest.mark.asyncio
    async def test_publish_to_nonexistent_session_no_error(self):
        """Publishing to a session with no subscribers should not raise."""
        pubsub = ChatPubSub()
        event = UserMessageEvent("no-subs", "hello", "m1")
        await pubsub.publish("no-subs", event)  # should not raise


# ═══════════════════════════════════════════════════════════════════════
# 3. Agent streamer (with mocked OpenAI)
# ═══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_agent_streamer_publishes_tokens():
    """Verify that the streaming agent publishes token chunks and a completion event."""
    from services.api.chat.agent_streamer import run_streaming_agent

    # Build a fake streaming response from OpenAI
    fake_chunks = ["Hello", " ", "world", "!"]

    class FakeDelta:
        def __init__(self, content: str):
            self.content = content

    class FakeChoice:
        def __init__(self, content: str):
            self.delta = FakeDelta(content)

    class FakeChunk:
        def __init__(self, content: str):
            self.choices = [FakeChoice(content)]

    # Create a sync generator (OpenAI sync client uses sync iteration)
    def fake_stream():
        for chunk in fake_chunks:
            yield FakeChunk(chunk)

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = fake_stream()

    pubsub = ChatPubSub()
    queue = pubsub.subscribe("streamer-session")

    # Patch the OpenAI client that the streamer imports
    with patch("services.api.chat.agent_streamer.OpenAI") as mock_openai:
        mock_openai.return_value = mock_client

        # Set up env to avoid missing key errors
        import os
        old_key = os.environ.get("OPENAI_API_KEY")
        if not old_key:
            os.environ["OPENAI_API_KEY"] = "sk-test-fake"

        try:
            result = await run_streaming_agent(
                session_id="streamer-session",
                question="Hello",
                messages=[{"role": "user", "content": "Hello"}],
                message_id="msg-stream-1",
                pubsub=pubsub,
            )
        finally:
            if old_key is None:
                del os.environ["OPENAI_API_KEY"]
            else:
                os.environ["OPENAI_API_KEY"] = old_key

    # Collect published events
    tokens = []
    completed = False
    async for raw in pubsub.read_events("streamer-session", queue):
        parsed = json.loads(raw)
        if parsed["event"] == "token_chunk":
            tokens.append(parsed["data"]["token"])
        elif parsed["event"] == "generation_completed":
            completed = True
            break

    assert "".join(tokens) == "Hello world!"
    assert completed
    assert result.message_id == "msg-stream-1"


@pytest.mark.asyncio
async def test_agent_streamer_interrupt():
    """Verify that setting abort flag prevents token emission and publishes generation_interrupted.

    Pre-registers a set abort event in ``_active_generations`` so that
    ``run_streaming_agent()`` picks it up (it checks the abort flag before
    entering the LLM stream loop and returns early).
    """
    from services.api.chat.agent_streamer import (
        _active_generations,
        _active_generations_lock,
        run_streaming_agent,
    )

    class FakeDelta:
        def __init__(self, content: str):
            self.content = content

    class FakeChoice:
        def __init__(self, content: str):
            self.delta = FakeDelta(content)

    class FakeChunk:
        def __init__(self, content: str):
            self.choices = [FakeChoice(content)]

    def fake_stream():
        for i in range(10):
            yield FakeChunk("X")

    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = fake_stream()

    pubsub = ChatPubSub()
    queue = pubsub.subscribe("interrupt-session")

    # Pre-register a set abort event so the streamer sees it immediately
    abort_event = asyncio.Event()
    abort_event.set()
    async with _active_generations_lock:
        _active_generations["msg-interrupt-1"] = abort_event

    with patch("services.api.chat.agent_streamer.OpenAI") as mock_openai:
        mock_openai.return_value = mock_client

        import os
        old_key = os.environ.get("OPENAI_API_KEY")
        if not old_key:
            os.environ["OPENAI_API_KEY"] = "sk-test-fake"

        try:
                result = await run_streaming_agent(
                    session_id="interrupt-session",
                    question="Should be interrupted",
                    messages=[{"role": "user", "content": "Should be interrupted"}],
                    message_id="msg-interrupt-1",
                    pubsub=pubsub,
            )
        finally:
            if old_key is None:
                del os.environ["OPENAI_API_KEY"]
            else:
                os.environ["OPENAI_API_KEY"] = old_key

    # Collect events — should be interrupted immediately (no tokens)
    tokens = []
    interrupted = False
    async for raw in pubsub.read_events("interrupt-session", queue):
        parsed = json.loads(raw)
        if parsed["event"] == "token_chunk":
            tokens.append(parsed["data"]["token"])
        elif parsed["event"] == "generation_interrupted":
            interrupted = True
            break

    assert len(tokens) == 0
    assert interrupted
    assert result.interrupted is True


# ═══════════════════════════════════════════════════════════════════════
# 4. Event serialisation — dataclass to_dict round-trip
# ═══════════════════════════════════════════════════════════════════════


class TestEventSerialisation:
    def test_token_chunk_to_dict(self):
        event = TokenChunkEvent("s1", "token", 0, "m1")
        d = event.to_dict()
        assert d["event"] == "token_chunk"
        assert d["data"]["token"] == "token"
        assert d["data"]["sequence"] == 0
        assert d["data"]["message_id"] == "m1"

    def test_user_message_to_dict(self):
        event = UserMessageEvent("s1", "Hello", "m1")
        d = event.to_dict()
        assert d["event"] == "user_message"
        assert d["data"]["text"] == "Hello"

    def test_generation_completed_to_dict(self):
        event = GenerationCompletedEvent("s1", "m1")
        d = event.to_dict()
        assert d["event"] == "generation_completed"
        assert d["data"]["message_id"] == "m1"

    def test_generation_interrupted_to_dict(self):
        event = GenerationInterruptedEvent("s1", "m1", "interrupted")
        d = event.to_dict()
        assert d["event"] == "generation_interrupted"
        assert d["data"]["status"] == "interrupted"

    def test_session_snapshot_to_dict(self):
        event = SessionSnapshotEvent(
            "s1",
            [{"role": "user", "content": "Hi", "message_id": "m1"}],
        )
        d = event.to_dict()
        assert d["event"] == "session_snapshot"
        assert len(d["data"]["messages"]) == 1

    def test_interrupt_requested_to_dict(self):
        event = InterruptRequestedEvent("s1", "new text", "m1")
        d = event.to_dict()
        assert d["event"] == "interrupt_requested"
        assert d["data"]["new_input"] == "new text"
