"""In-memory sliding-window rate limiter for TrackFlow API endpoints.

Implements NIST PR.AC-7 (Access Control / Rate Limiting) to protect
model-triggering endpoints from abuse. Uses a per-client-identity sliding
window with configurable limits per route.

Design choices:
- In-memory (no Redis dependency) — suitable for single-process deployments.
  For multi-replica deployments, replace the store with Redis.
- Sliding window (not fixed bucket) to avoid burst bounding at window edges.
- Client identity is the caller's session_id, JWT subject, or IP; the route
  decides which key function to use.
- Exposed as a FastAPI dependency so individual routes opt in.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException, Request

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default limits (requests per sliding window). Override via env vars.
# ---------------------------------------------------------------------------
DEFAULT_LIMITS: dict[str, tuple[int, float]] = {
    # (max_requests, window_seconds)
    "/agent/query": (30, 60.0),       # 30 requests per minute per identity
    "/knowledge/query": (60, 60.0),    # 60 requests per minute
    "/auth/login": (10, 300.0),        # 10 login attempts per 5 minutes
}


def _parse_limit_from_env(route: str, default: tuple[int, float]) -> tuple[int, float]:
    """Override a rate limit from environment, e.g.
    RATELIMIT__AGENT_QUERY=20,60  → 20 requests / 60 seconds.
    """
    from os import getenv

    key = f"RATELIMIT_{route.strip('/').upper().replace('/', '_')}"
    val = getenv(key)
    if val:
        try:
            parts = val.split(",")
            return (int(parts[0]), float(parts[1]))
        except (ValueError, IndexError):
            logger.warning("Invalid RATELIMIT env var %s=%s — using default", key, val)
    return default


# ---------------------------------------------------------------------------
# The per-identity store
# ---------------------------------------------------------------------------
class _SlidingWindowStore:
    """In-memory sliding-window store. Thread-safe for sync endpoints via GIL."""

    def __init__(self) -> None:
        self._windows: dict[str, dict[str, list[float]]] = defaultdict(
            lambda: defaultdict(list)
        )

    def _prune(self, route: str, identity: str, window_sec: float) -> None:
        now = time.monotonic()
        timestamps = self._windows[route][identity]
        cutoff = now - window_sec
        # Trim expired entries from the front (they are in chronological order)
        while timestamps and timestamps[0] < cutoff:
            timestamps.pop(0)

    def check(self, route: str, identity: str, max_req: int, window_sec: float) -> bool:
        """Return True if the request is allowed (under the limit)."""
        self._prune(route, identity, window_sec)
        timestamps = self._windows[route][identity]
        if len(timestamps) >= max_req:
            return False
        timestamps.append(time.monotonic())
        return True

    def remaining(self, route: str, identity: str, max_req: int, window_sec: float) -> int:
        self._prune(route, identity, window_sec)
        used = len(self._windows[route][identity])
        return max(0, max_req - used)

    def reset_identity(self, route: str, identity: str) -> None:
        self._windows[route].pop(identity, None)

    def reset_route(self, route: str) -> None:
        self._windows.pop(route, None)

    @property
    def stats(self) -> dict[str, dict[str, int]]:
        return {
            route: {id_: len(ts) for id_, ts in id_map.items()}
            for route, id_map in self._windows.items()
        }


_store = _SlidingWindowStore()


# ---------------------------------------------------------------------------
# Identity extraction helpers
# ---------------------------------------------------------------------------
def identity_from_request(request: Request) -> str:
    """Derive a caller identity from JWT subject, session_id query, or IP."""
    # Prefer JWT subject if present
    if hasattr(request.state, "user") and request.state.user:
        uid = getattr(request.state.user, "id", None) or getattr(
            request.state.user, "sub", None
        )
        if uid:
            return f"user:{uid}"
    # Then check for session_id in query or body
    session_id: str | None = request.query_params.get("session_id")
    if not session_id and request.method in ("POST", "PUT", "PATCH"):
        try:
            body = getattr(request.state, "parsed_body", None)
            if body and isinstance(body, dict):
                session_id = body.get("session_id")
        except Exception:
            pass
    if session_id:
        return f"session:{session_id}"
    # Fall back to client IP
    ip = request.client.host if request.client else "unknown"
    return f"ip:{ip}"


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------
def rate_limit(
    route: str | None = None,
    max_requests: int | None = None,
    window_seconds: float | None = None,
    identity_fn: Callable[[Request], str] | None = None,
) -> Callable[[Request], None]:
    """FastAPI dependency that enforces a sliding-window rate limit.

    Parameters
    ----------
    route : str, optional
        Route key for lookup. Defaults to ``request.url.path``.
    max_requests : int, optional
        Override the default limit for this route.
    window_seconds : float, optional
        Override the default window for this route.
    identity_fn : callable, optional
        Custom identity extractor. Defaults to :func:`identity_from_request`.

    Usage::

        @router.post("/query")
        def agent_query(
            payload: Payload,
            _rate_limited: None = Depends(rate_limit(route="/agent/query")),
        ):
            ...

    Raises HTTPException(429) when the limit is exceeded.
    """
    limits_by_route = {
        route_key: _parse_limit_from_env(route_key, default)
        for route_key, default in DEFAULT_LIMITS.items()
    }

    def dependency(request: Request) -> None:
        nonlocal route, max_requests, window_seconds
        _route = route or request.url.path
        _max = max_requests
        _win = window_seconds
        if _max is None or _win is None:
            default = limits_by_route.get(_route)
            if default:
                _max = _max or default[0]
                _win = _win or default[1]
            else:
                # Routes with no configured limit are always allowed
                return

        fn = identity_fn or identity_from_request
        identity = fn(request)

        if not _store.check(_route, identity, _max, _win):
            remaining = _store.remaining(_route, identity, _max, _win)
            logger.warning(
                "Rate limit exceeded route=%s identity=%s limit=%d/%ds",
                _route,
                identity,
                _max,
                _win,
            )
            raise HTTPException(
                status_code=429,
                detail={
                    "message": "Too many requests. Please wait before trying again.",
                    "retry_after_seconds": int(_win),
                },
                headers={"Retry-After": str(int(_win))},
            )

    return dependency


# ---------------------------------------------------------------------------
# Admin helpers (for testing and management)
# ---------------------------------------------------------------------------
def reset_rate_limits(route: str | None = None, identity: str | None = None) -> dict[str, Any]:
    """Reset rate-limit counters. Used for testing."""
    if route and identity:
        _store.reset_identity(route, identity)
    elif route:
        _store.reset_route(route)
    else:
        # Reset all
        _store._windows.clear()
    return {"status": "ok"}


def get_rate_limit_stats() -> dict[str, Any]:
    """Return current rate-limit state for monitoring."""
    return {"routes": _store.stats}