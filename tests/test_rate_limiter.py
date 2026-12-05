"""Tests for the in-memory sliding-window rate limiter (NIST PR.AC-7)."""

from __future__ import annotations

import time

import pytest
from fastapi import HTTPException
from starlette.datastructures import URL, Headers
from starlette.requests import Request

from services.api.rate_limiter import (
    _store,
    get_rate_limit_stats,
    identity_from_request,
    rate_limit,
    reset_rate_limits,
)


# ---------------------------------------------------------------------------
# Identity extraction
# ---------------------------------------------------------------------------
def _fake_request(
    *,
    path: str = "/agent/query",
    client_host: str = "127.0.0.1",
    query_params: str = "",
    method: str = "POST",
    body: dict | None = None,
    user_identity: str | None = None,
) -> Request:
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "query_string": query_params.encode(),
        "headers": Headers({}).raw,
        "client": (client_host, 8000),
        "scheme": "http",
        "server": ("test", 8000),
    }
    req = Request(scope)
    if user_identity:
        class FakeUser:
            id = user_identity
        req.state.user = FakeUser()
    if body:
        req.state.parsed_body = body
    return req


class TestIdentityFromRequest:
    def test_uses_jwt_subject(self):
        req = _fake_request(user_identity="user-abc")
        assert identity_from_request(req) == "user:user-abc"

    def test_uses_session_id_query(self):
        req = _fake_request(query_params="session_id=sess-001")
        assert identity_from_request(req) == "session:sess-001"

    def test_uses_session_id_body(self):
        req = _fake_request(body={"session_id": "sess-002"})
        assert identity_from_request(req) == "session:sess-002"

    def test_falls_back_to_ip(self):
        req = _fake_request(client_host="10.0.0.42")
        assert identity_from_request(req) == "ip:10.0.0.42"

    def test_unknown_ip_fallback(self):
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/health",
            "query_string": b"",
            "headers": Headers({}).raw,
            "scheme": "http",
            "server": ("test", 8000),
        }
        req = Request(scope)
        assert identity_from_request(req) == "ip:unknown"


# ---------------------------------------------------------------------------
# Core rate-limiting logic
# ---------------------------------------------------------------------------
class TestRateLimit:
    def setup_method(self):
        reset_rate_limits()

    def test_allows_within_limit(self):
        dep = rate_limit(route="/agent/query", max_requests=5, window_seconds=60.0)
        for _ in range(5):
            dep(_fake_request())  # should not raise

    def test_blocks_exceeding_limit(self):
        dep = rate_limit(route="/agent/query", max_requests=3, window_seconds=60.0)
        for _ in range(3):
            dep(_fake_request())
        with pytest.raises(HTTPException) as excinfo:
            dep(_fake_request())
        assert excinfo.value.status_code == 429

    def test_429_has_retry_header(self):
        dep = rate_limit(route="/agent/query", max_requests=1, window_seconds=30.0)
        dep(_fake_request())
        with pytest.raises(HTTPException) as excinfo:
            dep(_fake_request())
        assert excinfo.value.status_code == 429
        assert excinfo.value.headers.get("Retry-After") == "30"

    def test_window_slides(self):
        """Requests from outside the window should not count."""
        dep = rate_limit(route="/agent/query", max_requests=2, window_seconds=0.5)
        dep(_fake_request())  # t=0
        dep(_fake_request())  # t=0 — hits limit
        with pytest.raises(HTTPException):
            dep(_fake_request())  # blocked
        time.sleep(0.6)  # wait for window to slide
        dep(_fake_request())  # should be allowed again

    def test_different_identities_different_buckets(self):
        dep = rate_limit(route="/agent/query", max_requests=1, window_seconds=60.0)
        dep(_fake_request(client_host="10.0.0.1"))  # allowed
        dep(_fake_request(client_host="10.0.0.2"))  # allowed (different IP)

    def test_different_routes_different_buckets(self):
        """Each route has its own counter."""
        agent_dep = rate_limit(route="/agent/query", max_requests=1, window_seconds=60.0)
        knowledge_dep = rate_limit(route="/knowledge/query", max_requests=1, window_seconds=60.0)
        agent_dep(_fake_request(path="/agent/query"))  # allowed
        knowledge_dep(_fake_request(path="/knowledge/query"))  # allowed (different route)

    def test_unconfigured_route_always_allowed(self):
        dep = rate_limit(route="/unconfigured")
        for _ in range(100):
            dep(_fake_request(path="/unconfigured"))  # never blocks

    def test_reset_clears_all(self):
        dep = rate_limit(route="/agent/query", max_requests=1, window_seconds=60.0)
        dep(_fake_request())
        with pytest.raises(HTTPException):
            dep(_fake_request())
        reset_rate_limits()
        dep(_fake_request())  # allowed after reset

    def test_stats(self):
        reset_rate_limits()
        dep = rate_limit(route="/agent/query", max_requests=5, window_seconds=60.0)
        dep(_fake_request(client_host="1.2.3.4"))
        dep(_fake_request(client_host="1.2.3.4"))
        stats = get_rate_limit_stats()
        assert "routes" in stats
        route_stats = stats["routes"]
        for route_buckets in route_stats.values():
            for identity, count in route_buckets.items():
                assert count == 2
                break