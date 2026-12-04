from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from mcpauth import MCPAuth
from mcpauth.config import (
    AuthServerConfig,
    AuthServerType,
    AuthorizationServerMetadata,
)
from mcpauth.types import AuthInfo, ResourceServerConfig, ResourceServerMetadata
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel

from mcps.server import SUPPORTED_SCOPES, create_app


RESOURCE_URL = "http://testserver/mcp"


def _auth() -> MCPAuth:
    issuer = "https://issuer.trackflow.test"
    server = AuthServerConfig(
        type=AuthServerType.OIDC,
        metadata=AuthorizationServerMetadata(
            issuer=issuer,
            authorization_endpoint=f"{issuer}/authorize",
            token_endpoint=f"{issuer}/token",
            jwks_uri=f"{issuer}/jwks",
            response_types_supported=["code"],
        ),
    )
    return MCPAuth(
        protected_resources=ResourceServerConfig(
            metadata=ResourceServerMetadata(
                resource=RESOURCE_URL,
                authorization_servers=[server],
                scopes_supported=SUPPORTED_SCOPES,
                resource_name="TrackFlow Operations MCP Server",
            )
        )
    )


def _app(handler=None) -> tuple[object, MCPAuth, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if handler:
            return handler(request)
        return httpx.Response(200, json=[], request=request)

    auth = _auth()
    app = create_app(
        auth=auth,
        resource_url=RESOURCE_URL,
        api_transport=httpx.MockTransport(handle),
    )
    return app, auth, requests


def _call_tool(app, auth: MCPAuth, name: str, arguments: dict, scopes: list[str]):
    auth._context_var.set(
        AuthInfo(
            token="test-token",
            issuer="https://issuer.trackflow.test",
            client_id="test-mcp-client",
            scopes=scopes,
            subject="test-subject",
            claims={},
        )
    )
    try:
        return asyncio.run(
            app.state.mcp_server._tool_manager.call_tool(name, arguments)
        )
    finally:
        auth._context_var.set(None)


def _result_payload(result) -> dict:
    if isinstance(result, BaseModel):
        return result.model_dump(mode="json")
    if result.isError:
        text = "\n".join(item.text for item in result.content if item.type == "text")
        raise AssertionError(text)
    if result.structuredContent:
        return result.structuredContent
    return json.loads(result.content[0].text)


def test_resource_metadata_and_tool_discovery_are_descriptive():
    app, _, _ = _app()
    with TestClient(app) as client:
        response = client.get("/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["resource"] == RESOURCE_URL
    assert metadata["scopes_supported"] == SUPPORTED_SCOPES
    assert "inventory:write" not in metadata["scopes_supported"]

    tools = app.state.mcp_server._tool_manager.list_tools()
    by_name = {tool.name: tool for tool in tools}
    input_schemas = {name: tool.parameters for name, tool in by_name.items()}
    assert set(by_name) == {
        "get_incident",
        "create_incident",
        "update_incident_status",
        "query_inventory",
    }
    for tool in tools:
        assert tool.description
        assert input_schemas[tool.name]["properties"]
        assert tool.fn_metadata.output_schema["properties"]
    assert {"incident_id"} <= set(
        input_schemas["get_incident"]["properties"]
    )
    assert {
        "title",
        "description",
        "category",
        "status",
        "origin",
        "branch",
    } <= set(input_schemas["create_incident"]["properties"])
    assert "incident_id" in input_schemas["update_incident_status"]["properties"]
    assert "status" in input_schemas["update_incident_status"]["properties"]
    assert "write" in input_schemas["query_inventory"]["properties"]["operation"]["enum"]


def test_streamable_http_requires_a_valid_bearer_token():
    app, _, _ = _app()
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with TestClient(app) as client:
        missing = client.post("/mcp", json=request)
        invalid = client.post(
            "/mcp",
            json=request,
            headers={"Authorization": "Bearer not-a-jwt"},
        )
    assert missing.status_code == 401
    assert "WWW-Authenticate" in missing.headers
    assert invalid.status_code == 401


def test_incident_creation_uses_existing_api_fields_and_auth(monkeypatch):
    monkeypatch.setenv("MCP_TRACKFLOW_API_TOKEN", "service-token")
    payload = {
        "id": 31,
        "title": "Parcel delayed",
        "description": "Carrier scan is overdue.",
        "category": "carrier_issue",
        "status": "open",
        "origin": "customer",
        "branch": "la_office",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    app, auth, requests = _app(
        lambda request: httpx.Response(201, json=payload, request=request)
    )

    result = _call_tool(
        app,
        auth,
        "create_incident",
        {
            "title": "Parcel delayed",
            "description": "Carrier scan is overdue.",
            "category": "carrier_issue",
            "status": "open",
            "origin": "customer",
            "branch": "la_office",
        },
        ["incidents:write"],
    )
    output = _result_payload(result)

    assert output["found"] is True
    assert output["id"] == 31
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/api/incidents"
    assert requests[0].headers["Authorization"] == "Bearer service-token"
    assert json.loads(requests[0].read()) == {
        "title": "Parcel delayed",
        "description": "Carrier scan is overdue.",
        "category": "carrier_issue",
        "status": "open",
        "origin": "customer",
        "branch": "la_office",
    }


def test_status_update_uses_lifecycle_endpoint(monkeypatch):
    monkeypatch.setenv("MCP_TRACKFLOW_API_TOKEN", "service-token")
    payload = {
        "id": 31,
        "title": "Parcel delayed",
        "description": "Carrier scan is overdue.",
        "category": "carrier_issue",
        "status": "in_progress",
        "origin": "customer",
        "branch": "la_office",
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-02T00:00:00Z",
    }
    app, auth, requests = _app(
        lambda request: httpx.Response(200, json=payload, request=request)
    )

    result = _call_tool(
        app,
        auth,
        "update_incident_status",
        {"incident_id": 31, "status": "in_progress"},
        ["incidents:write"],
    )

    assert _result_payload(result)["status"] == "in_progress"
    assert requests[0].method == "PATCH"
    assert requests[0].url.path == "/api/incidents/31/status"
    assert json.loads(requests[0].read()) == {"status": "in_progress"}


def test_inventory_query_works_and_write_is_explicitly_rejected():
    product = {
        "id": 7,
        "name": "Runner",
        "sku": "RUN-01",
        "client_name": "PureStep Footwear",
        "category": "fashion",
        "warehouse": "LA",
        "current_stock": 12,
        "minimum_stock": 3,
    }
    app, auth, requests = _app(
        lambda request: httpx.Response(200, json=[product], request=request)
    )

    result = _call_tool(
        app,
        auth,
        "query_inventory",
        {"operation": "list_products"},
        ["inventory:read"],
    )
    assert _result_payload(result)["products"][0]["sku"] == "RUN-01"
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/inventory/products"

    with pytest.raises(ToolError, match="READ_ONLY"):
        _call_tool(
            app,
            auth,
            "query_inventory",
            {"operation": "write"},
            ["inventory:read"],
        )
    assert len(requests) == 1


def test_tool_scope_failure_is_distinct_from_authentication():
    app, auth, requests = _app()
    with pytest.raises(ToolError, match="INSUFFICIENT_SCOPE") as error:
        _call_tool(
            app,
            auth,
            "get_incident",
            {"incident_id": 31},
            [],
        )
    assert "incidents:read" in str(error.value)
    assert requests == []
