"""SSE (Server-Sent Events) support for real-time RFP ticket notifications.

Exposes an in-memory event bus that the ``create_ticket`` flow publishes to
and authenticated SSE subscribers consume. The bus is intentionally simple —
all connected clients receive every event. For a production deployment with
>~50 simultaneous dashboards, replace the single set-of-queues with Redis
Pub/Sub or a channel-per-user model.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, AsyncGenerator

from fastapi import APIRouter, Depends, Request
from starlette.responses import StreamingResponse

from services.api.auth import get_current_user
from services.api.models import User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/events", tags=["sse"])

# ── Event bus ─────────────────────────────────────────────────────────────
# One async Queue per connected subscriber. When a subscriber disconnects,
# its queue is removed on the next iteration.
_subscribers: set[asyncio.Queue[str]] = set()
_KEEPALIVE_INTERVAL = 30  # seconds
_MAX_QUEUE_SIZE = 256  # prevent unbounded memory when a subscriber is slow


async def _broadcast(event: str, data: dict[str, Any]) -> None:
    """Push one SSE frame to every connected subscriber."""
    payload = _format_sse(event, data)
    stale: list[asyncio.Queue[str]] = []
    for queue in _subscribers:
        try:
            # Non-blocking put; drop the oldest event if the queue is full
            # so a slow subscriber cannot OOM the server.
            if queue.qsize() >= _MAX_QUEUE_SIZE:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            stale.append(queue)
        except Exception:
            stale.append(queue)
    for queue in stale:
        _subscribers.discard(queue)


def _format_sse(event: str, data: dict[str, Any]) -> str:
    """Format one SSE frame: named event + JSON data."""
    lines = [f"event: {event}", f"data: {json.dumps(data, default=str)}", ""]
    return "\n".join(lines)


def _make_keepalive() -> str:
    return ": keepalive\n\n"


def publish_ticket_created(ticket_id: str, rfp_id: str, client_name: str | None,
                           client_country: str | None,
                           services_requested: list[str],
                           status: str,
                           created_at: str) -> None:
    """Publish an ``rfp_ticket_created`` event.

    Called synchronously after ``create_ticket`` so the SSE stream fires at the
    exact moment the ticket enters the system with ``status = analyzing``.
    """
    import asyncio
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("No running event loop — SSE event dropped for ticket %s", ticket_id)
        return
    data = {
        "ticket_id": ticket_id,
        "rfp_id": rfp_id,
        "client_name": client_name,
        "client_country": client_country,
        "services_requested": services_requested,
        "status": status,
        "created_at": created_at,
    }
    asyncio.ensure_future(_broadcast("rfp_ticket_created", data))


# ── SSE endpoint ──────────────────────────────────────────────────────────


async def _event_generator(request: Request, current_user: User) -> AsyncGenerator[str, None]:
    """Async generator that yields SSE frames until the client disconnects."""
    queue: asyncio.Queue[str] = asyncio.Queue()
    _subscribers.add(queue)
    logger.info("SSE client connected (user=%s)", current_user.id)
    try:
        # Send an initial comment so the client knows the stream is alive
        yield ": connected\n\n"

        last_keepalive = datetime.now(timezone.utc)
        while True:
            # If the request has been cancelled, stop
            if await request.is_disconnected():
                break

            # Non-blocking check for new events
            try:
                frame = queue.get_nowait()
                yield frame
                last_keepalive = datetime.now(timezone.utc)
                continue
            except asyncio.QueueEmpty:
                pass

            # Send keep-alive if we've been silent too long
            now = datetime.now(timezone.utc)
            if (now - last_keepalive).total_seconds() >= _KEEPALIVE_INTERVAL:
                yield _make_keepalive()
                last_keepalive = now

            # Brief sleep to avoid busy-waiting
            await asyncio.sleep(0.5)
    finally:
        _subscribers.discard(queue)
        logger.info("SSE client disconnected (user=%s)", current_user.id)


@router.get("/stream")
async def sse_stream(
    request: Request,
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """Subscribe to the real-time event stream.

    Requires a valid JWT bearer token. Returns a ``text/event-stream`` response
    that stays open. Each incoming event is a named SSE frame with a JSON body.
    """
    return StreamingResponse(
        _event_generator(request, current_user),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )