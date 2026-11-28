"""MCP-backed tools used by the TrackFlow support agent."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Literal

from langchain_mcp_adapters.client import MultiServerMCPClient
from pydantic import BaseModel, Field

INCIDENT_LOOKUP_TIMEOUT_SECONDS = 3.0
MCP_SERVER_URL = "http://127.0.0.1:8001/mcp"


class TicketLookupInput(BaseModel):
    ticket_id: int = Field(..., gt=0)


class TicketLookupOutput(BaseModel):
    found: bool
    ticket_id: int
    status: str | None = None
    category: str | None = None
    origin: str | None = None
    branch: str | None = None
    title: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    fallback: Literal["none", "not_found", "timeout"] = "none"


class AgentMCPError(RuntimeError):
    """Safe error raised when the agent cannot use its configured MCP server."""


def _client() -> MultiServerMCPClient:
    token = os.environ.get("MCP_AGENT_ACCESS_TOKEN", "").strip()
    if not token:
        raise AgentMCPError("The agent MCP access token is not configured.")
    url = os.environ.get("MCP_SERVER_URL", MCP_SERVER_URL).strip()
    if not url:
        raise AgentMCPError("The agent MCP server URL is not configured.")
    return MultiServerMCPClient(
        {
            "trackflow": {
                "transport": "streamable_http",
                "url": url,
                "headers": {"Authorization": f"Bearer {token}"},
            }
        },
        handle_tool_errors=False,
    )


def _decode_tool_result(result: object) -> dict[str, object]:
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        try:
            decoded = json.loads(result)
        except json.JSONDecodeError as exc:
            raise AgentMCPError("The MCP server returned an invalid ticket response.") from exc
        if isinstance(decoded, dict):
            return decoded
    raise AgentMCPError("The MCP server returned an invalid ticket response.")


async def _lookup_ticket(ticket_id: int) -> TicketLookupOutput:
    client = _client()

    async def invoke_tool() -> object:
        tools = await client.get_tools()
        tool = next((candidate for candidate in tools if candidate.name == "get_incident"), None)
        if tool is None:
            raise AgentMCPError("The MCP server does not expose the get_incident tool.")
        return await tool.ainvoke({"incident_id": ticket_id})

    try:
        raw_result = await asyncio.wait_for(
            invoke_tool(),
            timeout=INCIDENT_LOOKUP_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        return TicketLookupOutput(
            found=False,
            ticket_id=ticket_id,
            fallback="timeout",
        )
    except AgentMCPError:
        raise
    except Exception as exc:
        raise AgentMCPError("The ticket service could not be reached.") from exc

    record = _decode_tool_result(raw_result)
    if record.get("found") is False:
        return TicketLookupOutput(
            found=False,
            ticket_id=ticket_id,
            fallback="not_found",
        )
    record_id = record.get("id")
    if record_id != ticket_id:
        raise AgentMCPError("The MCP server returned a mismatched ticket identifier.")
    return TicketLookupOutput(
        found=True,
        ticket_id=ticket_id,
        status=str(record["status"]) if record.get("status") is not None else None,
        category=str(record["category"]) if record.get("category") is not None else None,
        origin=str(record["origin"]) if record.get("origin") is not None else None,
        branch=str(record["branch"]) if record.get("branch") is not None else None,
        title=str(record["title"]) if record.get("title") is not None else None,
        created_at=str(record["created_at"]) if record.get("created_at") is not None else None,
        updated_at=str(record["updated_at"]) if record.get("updated_at") is not None else None,
    )


def lookup_ticket(ticket_id: int) -> TicketLookupOutput:
    """Read an incident through the authenticated TrackFlow MCP server."""

    validated = TicketLookupInput(ticket_id=ticket_id)
    try:
        return asyncio.run(_lookup_ticket(validated.ticket_id))
    except AgentMCPError:
        raise
    except Exception as exc:
        raise AgentMCPError("The ticket service could not be reached.") from exc
