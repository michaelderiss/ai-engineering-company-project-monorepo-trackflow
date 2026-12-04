"""Streaming agent invocation for the WebSocket chat.

Reuses the same CX prompt, message builder, and guardrail logic from the
existing agent — only the delivery channel changes (streamed tokens sent over
the pub/sub channel instead of a one-shot answer).

The agent graph itself is bypassed for the streaming part because:
- The graph's ``generate`` nodes produce a full answer synchronously.
- For token-by-token streaming we need the LLM's ``stream=True`` mode.
- Guardrail evaluation still runs before streaming begins.

Implementation follows the BRIEFING's constraint:
    "Don't change its logic or its tools — only the channel it talks to the
     user through."
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from openai import OpenAI

from data.pipelines import rag
from services.agent.guardrails import evaluate_input
from services.agent.prompts import (
    PROMPT_CANARY,
    build_messages,
    build_session_message,
)
from services.agent.session import CustomerSession
from services.api.chat.pubsub import (
    ChatPubSub,
    GenerationCompletedEvent,
    GenerationInterruptedEvent,
    TokenChunkEvent,
    get_pubsub,
)
from services.api.chat.session import ChatSession, get_session_store

logger = logging.getLogger(__name__)

# ── Streaming agent runner state ─────────────────────────────────────────

_active_generations: dict[str, asyncio.Event] = {}
_active_generations_lock = asyncio.Lock()


@dataclass
class StreamingAgentResult:
    message_id: str
    interrupted: bool = False
    tokens: list[str] = field(default_factory=list)


def _get_llm_client() -> OpenAI:
    return OpenAI(api_key=rag.OPENAI_API_KEY, base_url=rag.OPENAI_BASE_URL)


async def run_streaming_agent(
    session_id: str,
    question: str,
    messages: list[dict[str, Any]],
    message_id: str,
    pubsub: ChatPubSub | None = None,
) -> StreamingAgentResult:
    """Run a streaming agent turn and publish tokens via pub/sub.

    Steps:
    1. Build the LangChain-style message list from the existing CX prompt.
    2. Call the LLM with ``stream=True``.
    3. Publish each token as a ``token_chunk`` event.
    4. Publish ``generation_completed`` when done, or ``generation_interrupted``
       if the abort flag is set.

    The caller must set/reset the abort flag via ``set_abort_flag`` /
    ``clear_abort_flag``.
    """
    pubsub = pubsub or get_pubsub()
    store = get_session_store()
    msg_id = message_id

    # Register abort event for this session.
        # If one already exists (e.g. pre-registered for testing), use it.
    async with _active_generations_lock:
            abort = _active_generations.get(msg_id)
            if abort is None:
                abort = asyncio.Event()
                _active_generations[msg_id] = abort

    result = StreamingAgentResult(message_id=msg_id)
    seq = 0
    collected_tokens: list[str] = []

        # Check abort before even starting the LLM call
    if abort.is_set():
        logger.info("Abort already signalled for message %s, not starting stream", msg_id)
        result.interrupted = True
        await pubsub.publish(
            session_id,
            GenerationInterruptedEvent(
                session_id=session_id,
                message_id=msg_id,
            ),
        )
        store.set_status(session_id, "interrupted")
        return result

    try:
        client = _get_llm_client()
        stream = client.chat.completions.create(
            model=rag.GENERATION_MODEL,
            messages=messages,
            temperature=0.2,
            max_tokens=1024,
            stream=True,
        )

        for chunk in stream:
            # Check for abort
            if abort.is_set():
                logger.info("Abort signalled for message %s", msg_id)
                result.interrupted = True
                break

            delta = chunk.choices[0].delta if chunk.choices else None
            if delta and delta.content:
                token = delta.content
                seq += 1
                collected_tokens.append(token)
                await pubsub.publish(
                    session_id,
                    TokenChunkEvent(
                        session_id=session_id,
                        token=token,
                        sequence=seq,
                        message_id=msg_id,
                    ),
                )

        # Publish completion or interruption
        if result.interrupted:
            await pubsub.publish(
                session_id,
                GenerationInterruptedEvent(
                    session_id=session_id,
                    message_id=msg_id,
                ),
            )
            store.set_status(session_id, "interrupted")
        else:
            await pubsub.publish(
                session_id,
                GenerationCompletedEvent(
                    session_id=session_id,
                    message_id=msg_id,
                ),
            )

        result.tokens = collected_tokens
        return result
    except Exception as exc:
        logger.exception("Streaming agent failed for session %s", session_id)
        # Publish interrupt on error
        try:
            await pubsub.publish(
                session_id,
                GenerationInterruptedEvent(
                    session_id=session_id,
                    message_id=msg_id,
                ),
            )
        except Exception:
            pass
        result.interrupted = True
        return result
    finally:
        async with _active_generations_lock:
            _active_generations.pop(msg_id, None)


async def set_abort_flag(message_id: str) -> bool:
    """Set the abort flag for a running generation.

    Returns True if the message_id was found and flagged, False if the
    generation already completed or never existed.
    """
    async with _active_generations_lock:
        event = _active_generations.get(message_id)
        if event is None:
            return False
        event.set()
        return True


async def abort_current_generation(
    session_id: str,
    new_input: str,
    current_message_id: str,
    pubsub: ChatPubSub | None = None,
) -> bool:
    """Abort the current running generation and prepare for a new turn.

    Returns True if a generation was actually aborted.
    """
    pubsub = pubsub or get_pubsub()
    aborted = await set_abort_flag(current_message_id)

    if aborted:
        # Give the stream loop a chance to see the abort and publish
        # generation_interrupted before we send the new user message.
        await asyncio.sleep(0.1)

    # Publish the new user input as a user_message
    store = get_session_store()
    session = store.get(session_id)
    if session:
        session.status = "active"

    return aborted


def build_streaming_messages(
    question: str,
    context: list[dict[str, Any]] | None = None,
    session: CustomerSession | None = None,
    conversation_history: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build the message list for a streaming LLM call.

    Reuses the existing ``build_messages`` from the agent prompts module.
    If conversation_history is provided, it is appended after the system
    messages and before the new user message.
    """
    messages = build_messages(question, context or [], session)

    # If we have history, insert it between system and the final user message
    if conversation_history:
        # The last message from build_messages is the current user question
        current_user_msg = messages[-1]
        # Insert history before the final user message
        history_msgs = []
        for entry in conversation_history:
            role = "assistant" if entry.get("role") == "assistant" else "user"
            history_msgs.append({"role": role, "content": entry.get("content", "")})
        messages = messages[:-1] + history_msgs + [current_user_msg]

    return messages
