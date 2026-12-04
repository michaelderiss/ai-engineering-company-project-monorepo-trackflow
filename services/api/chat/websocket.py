"""WebSocket endpoint for the first-line CX agent chat.

Implements the M10 Part 2 BRIEFING specification:

- Endpoint: ``GET /ws/chat/{session_id}``
- Auth: JWT via ``?token=`` query parameter
- Events: ``token_chunk``, ``interrupt_requested``, ``generation_interrupted``,
  ``generation_completed``, ``session_snapshot``, ``user_message``
- Session binding via ``session_id`` in the URL path
- Pub/sub pattern: each session has a ``chat.<session_id>`` channel
- Interrupt: abort current generation, mark partial message, start new turn
- Reconnect: rehydrate from conversation history
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, status

from services.api.auth import decode_access_token
from services.api.chat.agent_streamer import (
    abort_current_generation,
    build_streaming_messages,
    run_streaming_agent,
)
from services.api.chat.pubsub import (
    InterruptRequestedEvent,
    SessionSnapshotEvent,
    UserMessageEvent,
    get_pubsub,
)
from services.api.chat.session import get_session_store

logger = logging.getLogger(__name__)
router = APIRouter()


# ── Conversation history per session ─────────────────────────────────────
# In-memory store of conversation turns per session.
_history: dict[str, list[dict[str, Any]]] = {}
_history_lock = asyncio.Lock()


async def get_history(session_id: str) -> list[dict[str, Any]]:
    async with _history_lock:
        return list(_history.get(session_id, []))


async def append_history(session_id: str, entry: dict[str, Any]) -> None:
    async with _history_lock:
        if session_id not in _history:
            _history[session_id] = []
        _history[session_id].append(entry)


async def clear_history(session_id: str) -> None:
    async with _history_lock:
        _history.pop(session_id, None)


# ── Current message tracking per session ─────────────────────────────────
_current_generation_message: dict[str, str] = {}
_current_gen_lock = asyncio.Lock()


async def set_current_message_id(session_id: str, message_id: str) -> None:
    async with _current_gen_lock:
        _current_generation_message[session_id] = message_id


async def get_current_message_id(session_id: str) -> str | None:
    async with _current_gen_lock:
        return _current_generation_message.get(session_id)


async def clear_current_message_id(session_id: str) -> None:
    async with _current_gen_lock:
        _current_generation_message.pop(session_id, None)


# ── Auth helper ──────────────────────────────────────────────────────────


async def authenticate_websocket(websocket: WebSocket) -> int | None:
    """Extract and validate JWT from query param.

    Returns ``user_id`` on success, ``None`` on failure.
    Browsers cannot set ``Authorization`` headers on the WebSocket handshake,
    so the token is passed via ``?token=`` as specified in the BRIEFING.
    """
    token = websocket.query_params.get("token")
    if not token:
        return None
    try:
        token_data = decode_access_token(token)
        return token_data.user_id
    except Exception:
        return None


# ── WebSocket endpoint ───────────────────────────────────────────────────


@router.websocket("/ws/chat/{session_id}")
async def chat_websocket(websocket: WebSocket, session_id: str) -> None:
    """WebSocket chat endpoint for the first-line CX agent.

    Steps:
    1. Authenticate via ``?token=`` query parameter.
    2. Create/resume chat session.
    3. Subscribe to the session's pub/sub channel.
    4. On reconnect: send ``session_snapshot`` with conversation history.
    5. Listen for incoming messages and interrupt signals.
    6. Stream agent responses token by token.
    """
    # ── 1. Auth ──────────────────────────────────────────────────────
    user_id = await authenticate_websocket(websocket)
    if user_id is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    logger.info(
        "WebSocket connected: session=%s user=%d",
        session_id,
        user_id,
    )

    # ── 2. Session ───────────────────────────────────────────────────
    store = get_session_store()
    session = store.get_or_create(session_id, user_id)
    pubsub = get_pubsub()
    queue = pubsub.subscribe(session_id)

    # ── 3. On reconnect: send snapshot ───────────────────────────────
    history = await get_history(session_id)
    if history:
        await websocket.send_text(
            json.dumps(
                SessionSnapshotEvent(
                    session_id=session_id,
                    messages=history,
                ).to_dict()
            )
        )

    # ── 4. Task: read from pub/sub and forward to WebSocket ──────────
    async def forward_pubsub():
        try:
            async for payload in pubsub.read_events(session_id, queue):
                try:
                    await websocket.send_text(payload)
                except Exception:
                    break
        except asyncio.CancelledError:
            pass

    forward_task = asyncio.create_task(forward_pubsub())

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            event = msg.get("event", "")
            data = msg.get("data", {})

            if event == "user_message":
                # ── Handle new user message ──────────────────────────
                text = data.get("text", "").strip()
                if not text:
                    continue

                # Check if there's a running generation we should abort
                current_msg_id = await get_current_message_id(session_id)
                if current_msg_id is not None:
                    # Publish interrupt_requested
                    await pubsub.publish(
                        session_id,
                        InterruptRequestedEvent(
                            session_id=session_id,
                            new_input=text,
                            message_id=current_msg_id,
                        ),
                    )
                    # Abort the running generation
                    await abort_current_generation(
                        session_id, text, current_msg_id, pubsub
                    )
                    await clear_current_message_id(session_id)

                # Publish user_message event
                new_msg_id = session.next_message_id()
                await pubsub.publish(
                    session_id,
                    UserMessageEvent(
                        session_id=session_id,
                        text=text,
                        message_id=new_msg_id,
                    ),
                )

                # Append to history
                await append_history(session_id, {
                    "role": "user",
                    "content": text,
                    "message_id": new_msg_id,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

                # Run streaming agent
                await set_current_message_id(session_id, new_msg_id)
                refreshed_history = await get_history(session_id)

                # Build streaming messages
                streaming_msgs = build_streaming_messages(
                    question=text,
                    session=None,  # No session context for now
                    conversation_history=refreshed_history[:-1],
                )

                result = await run_streaming_agent(
                    session_id=session_id,
                    question=text,
                    messages=streaming_msgs,
                    message_id=new_msg_id,
                    pubsub=pubsub,
                )

                await clear_current_message_id(session_id)

                # Append assistant response to history
                full_response = "".join(result.tokens)
                assistant_msg_id = session.next_message_id()
                await append_history(session_id, {
                    "role": "assistant",
                    "content": full_response,
                    "message_id": result.message_id,
                    "interrupted": result.interrupted,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                })

                # If generation was interrupted, the new input is already
                # queued — the client will send the redirected message
                # as a new user_message.

            elif event == "interrupt_requested":
                # Explicit interrupt from client
                current_msg_id = await get_current_message_id(session_id)
                new_input = data.get("new_input", "")
                if current_msg_id is not None:
                    await abort_current_generation(
                        session_id, new_input, current_msg_id, pubsub
                    )
                    await clear_current_message_id(session_id)

    except WebSocketDisconnect:
        logger.info("WebSocket disconnected: session=%s", session_id)
    except Exception as exc:
        logger.exception(
            "WebSocket error session=%s: %s", session_id, exc
        )
    finally:
        forward_task.cancel()
        try:
            await forward_task
        except asyncio.CancelledError:
            pass
        pubsub.unsubscribe(session_id, queue)
        # Mark session closed if it was interrupted
        if session.status == "interrupted":
            session.status = "closed"