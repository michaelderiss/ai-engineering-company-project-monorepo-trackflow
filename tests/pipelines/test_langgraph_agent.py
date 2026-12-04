"""Agent graph evaluations against the existing TrackFlow RAG pipeline."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

from services.agent.graph import get_compiled_graph, run_agent
from services.agent.tools import TicketLookupOutput, lookup_ticket


def _mock_mcp_client(monkeypatch, result, delay=0, discovery_delay=0):
    captured = {}

    class FakeTool:
        name = "get_incident"

        async def ainvoke(self, arguments):
            captured["arguments"] = arguments
            if delay:
                await asyncio.sleep(delay)
            return result

    class FakeClient:
        def __init__(self, connections, *, handle_tool_errors):
            captured["connections"] = connections
            captured["handle_tool_errors"] = handle_tool_errors

        async def get_tools(self):
            if discovery_delay:
                await asyncio.sleep(discovery_delay)
            return [FakeTool()]

    monkeypatch.setattr("services.agent.tools.MultiServerMCPClient", FakeClient)
    return captured


@patch("services.agent.graph.generate_answer")
@patch("services.agent.graph.retrieve")
def test_empty_question_stops_before_retrieval(mock_retrieve, mock_generate):
    result = run_agent("   ")

    mock_retrieve.assert_not_called()
    mock_generate.assert_not_called()
    assert result["error"] == "Question must not be empty."
    assert [entry["node"] for entry in result["trace"]["nodes"]] == [
        "receive",
        "empty_error",
    ]
    assert result["trace"]["status"] == "failed"


@patch("services.agent.graph.generate_answer")
@patch("services.agent.graph.retrieve")
def test_retrieval_runs_before_generation(mock_retrieve, mock_generate):
    chunk = {
        "source_document": "returns-policy",
        "section": "Standard Return Window",
        "text": "Eligible returns have a 30-day window.",
    }
    mock_retrieve.return_value = [chunk]
    mock_generate.return_value = "TrackFlow allows 30 days for eligible returns."

    result = run_agent("What is the return window?")

    mock_retrieve.assert_called_once_with("What is the return window?")
    mock_generate.assert_called_once_with(
        "What is the return window?",
        [chunk],
    )
    assert [entry["node"] for entry in result["trace"]["nodes"]] == [
        "receive",
        "input_guard",
        "classify",
        "retrieve",
        "generate",
        "output_guard",
    ]
    assert result["answer"] == "TrackFlow allows 30 days for eligible returns."


@patch("services.agent.graph.generate_answer")
@patch("services.agent.graph.retrieve")
def test_no_context_routes_to_honest_answer(mock_retrieve, mock_generate):
    mock_retrieve.return_value = []

    result = run_agent("Tell me about a policy not in the knowledge base.")

    mock_generate.assert_not_called()
    assert [entry["node"] for entry in result["trace"]["nodes"]] == [
        "receive",
        "input_guard",
        "classify",
        "retrieve",
        "no_context",
        "output_guard",
    ]
    assert "knowledge base" in result["answer"]


@patch("services.agent.graph.generate_answer")
@patch("services.agent.graph.retrieve")
def test_answer_is_grounded_in_retrieved_returns_policy(mock_retrieve, mock_generate):
    grounded_chunk = {
        "source_document": "returns-policy",
        "section": "Standard Return Window",
        "text": "TrackFlow offers a 30-day return window for eligible products.",
    }
    mock_retrieve.return_value = [grounded_chunk]
    mock_generate.side_effect = lambda question, context: (
        f"Based on {context[0]['source_document']}: "
        "eligible products have a 30-day return window."
    )

    result = run_agent("What is the TrackFlow return window?")

    assert "30-day" in result["answer"]
    assert "returns-policy" in result["answer"]
    assert result["trace"]["status"] == "completed"
    assert result["trace"]["checkpoints"]


def test_graph_is_compiled_before_execution():
    graph = get_compiled_graph()

    assert graph is not None


@patch("services.agent.graph.lookup_ticket")
@patch("services.agent.graph.retrieve")
@patch("services.agent.graph.generate_answer")
def test_ticket_question_routes_to_ticket_tool_only(
    mock_generate,
    mock_retrieve,
    mock_lookup,
):
    mock_lookup.return_value = TicketLookupOutput(
        found=True,
        ticket_id=482,
        status="in_progress",
        category="carrier_issue",
        title="Parcel delayed",
    )

    result = run_agent("What is the status of ticket 482?")

    mock_lookup.assert_called_once_with(482)
    mock_retrieve.assert_not_called()
    mock_generate.assert_not_called()
    assert [entry["node"] for entry in result["trace"]["nodes"]] == [
        "receive",
        "input_guard",
        "classify",
        "mcp_ticket_lookup",
        "ticket_answer",
        "output_guard",
    ]
    assert "in_progress" in result["answer"]
    assert "ticket" in result["trace"]["checkpoints"][-1]["sources"]


@patch("services.agent.graph.lookup_ticket")
@patch("services.agent.graph.retrieve")
@patch("services.agent.graph.generate_answer")
def test_policy_question_routes_to_rag_only(
    mock_generate,
    mock_retrieve,
    mock_lookup,
):
    chunk = {
        "source_document": "returns-policy",
        "section": "Standard Return Window",
        "text": "Eligible products have a 30-day return window.",
    }
    mock_retrieve.return_value = [chunk]
    mock_generate.return_value = "The policy allows 30 days."

    result = run_agent("What is the standard return policy?")

    mock_lookup.assert_not_called()
    mock_retrieve.assert_called_once_with("What is the standard return policy?")
    mock_generate.assert_called_once()
    assert [entry["node"] for entry in result["trace"]["nodes"]] == [
        "receive",
        "input_guard",
        "classify",
        "retrieve",
        "generate",
        "output_guard",
    ]
    assert "rag" in result["trace"]["checkpoints"][-1]["sources"]


@patch("services.agent.graph.lookup_ticket")
@patch("services.agent.graph.retrieve")
def test_bare_numeric_ticket_id_routes_to_tool(mock_retrieve, mock_lookup):
    mock_lookup.return_value = TicketLookupOutput(
        found=True,
        ticket_id=482,
        status="in_progress",
    )

    result = run_agent("What's the status of 482?")

    mock_lookup.assert_called_once_with(482)
    mock_retrieve.assert_not_called()
    assert [entry["node"] for entry in result["trace"]["nodes"]][-2:] == ["ticket_answer", "output_guard"]


def test_agent_ticket_lookup_uses_authenticated_mcp_client(monkeypatch):
    monkeypatch.setenv("MCP_SERVER_URL", "https://mcp.trackflow.test/mcp")
    monkeypatch.setenv("MCP_AGENT_ACCESS_TOKEN", "test-token")
    captured = _mock_mcp_client(
        monkeypatch,
        {
            "found": True,
            "id": 482,
            "title": "Parcel delayed",
            "category": "carrier_issue",
            "status": "in_progress",
            "origin": "customer",
            "branch": "la_office",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    )

    result = run_agent("What's the status of 482?")

    assert "in_progress" in result["answer"]
    assert [entry["node"] for entry in result["trace"]["nodes"]] == [
        "receive",
        "input_guard",
        "classify",
        "mcp_ticket_lookup",
        "ticket_answer",
        "output_guard",
    ]
    assert result["trace"]["checkpoints"][-1]["ticket"]["ticket_id"] == 482
    assert captured["connections"]["trackflow"]["transport"] == "streamable_http"
    assert captured["connections"]["trackflow"]["url"] == "https://mcp.trackflow.test/mcp"
    assert captured["connections"]["trackflow"]["headers"] == {
        "Authorization": "Bearer test-token"
    }
    assert captured["arguments"] == {"incident_id": 482}
    assert captured["handle_tool_errors"] is False


@patch("services.agent.graph.lookup_ticket")
@patch("services.agent.graph.retrieve")
@patch("services.agent.graph.generate_answer")
def test_numbered_policy_question_still_routes_to_rag(
    mock_generate,
    mock_retrieve,
    mock_lookup,
):
    mock_retrieve.return_value = [{"text": "Returns are accepted for 30 days."}]
    mock_generate.return_value = "Returns are accepted for 30 days."

    result = run_agent("What is the 30-day return policy?")

    mock_lookup.assert_not_called()
    mock_retrieve.assert_called_once()
    assert [entry["node"] for entry in result["trace"]["nodes"]][-2:] == ["generate", "output_guard"]


@patch("services.agent.graph.lookup_ticket")
@patch("services.agent.graph.retrieve")
def test_ticket_not_found_has_honest_fallback(mock_retrieve, mock_lookup):
    mock_lookup.return_value = TicketLookupOutput(
        found=False,
        ticket_id=999,
        fallback="not_found",
    )

    result = run_agent("Can you show ticket 999?")

    mock_retrieve.assert_not_called()
    assert result["answer"] == "I couldn't confirm that ticket's status right now."
    assert [entry["node"] for entry in result["trace"]["nodes"]][-2:] == ["ticket_answer", "output_guard"]


def test_ticket_tool_returns_not_found_contract(monkeypatch):
    monkeypatch.setenv("MCP_AGENT_ACCESS_TOKEN", "test-token")
    _mock_mcp_client(
        monkeypatch,
        {"found": False, "id": 999, "error_code": "NOT_FOUND"},
    )
    output = lookup_ticket(999)

    assert output.found is False
    assert output.fallback == "not_found"


def test_ticket_tool_times_out_with_numeric_fallback(monkeypatch):
    monkeypatch.setenv("MCP_AGENT_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr("services.agent.tools.INCIDENT_LOOKUP_TIMEOUT_SECONDS", 0.02)
    _mock_mcp_client(monkeypatch, {}, delay=0.1)

    started = time.monotonic()
    output = lookup_ticket(482)
    elapsed = time.monotonic() - started

    assert output.found is False
    assert output.fallback == "timeout"
    assert elapsed < 0.2


def test_ticket_tool_timeout_includes_mcp_tool_discovery(monkeypatch):
    monkeypatch.setenv("MCP_AGENT_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr("services.agent.tools.INCIDENT_LOOKUP_TIMEOUT_SECONDS", 0.02)
    _mock_mcp_client(monkeypatch, {}, discovery_delay=0.1)

    output = lookup_ticket(482)

    assert output.found is False
    assert output.fallback == "timeout"
