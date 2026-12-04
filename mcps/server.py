"""Authenticated Streamable HTTP MCP server for TrackFlow operations."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any, Literal

import httpx
import uvicorn
from mcpauth import MCPAuth
from mcpauth.config import AuthServerType
from mcpauth.types import ResourceServerConfig, ResourceServerMetadata
from mcpauth.utils import fetch_server_config
from mcp.server.fastmcp import FastMCP
from packages.shared.incidents import IncidentBranch, IncidentCategory, IncidentOrigin, IncidentStatus
from pydantic import BaseModel, Field
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Mount

logger = logging.getLogger("trackflow.mcps")

INCIDENT_READ_SCOPE = "incidents:read"
INCIDENT_WRITE_SCOPE = "incidents:write"
INVENTORY_READ_SCOPE = "inventory:read"
SUPPORTED_SCOPES = [
    INCIDENT_READ_SCOPE,
    INCIDENT_WRITE_SCOPE,
    INVENTORY_READ_SCOPE,
]


class ToolFailure(RuntimeError):
    """Expected, safe MCP tool failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class IncidentToolResult(BaseModel):
    """Incident details returned by ticket tools; fields mirror the manager API."""

    found: bool
    id: int
    title: str | None = None
    description: str | None = None
    category: IncidentCategory | None = None
    status: IncidentStatus | None = None
    origin: IncidentOrigin | None = None
    branch: IncidentBranch | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    error_code: Literal["NOT_FOUND"] | None = None
    message: str | None = None


class InventoryProduct(BaseModel):
    id: int
    name: str
    sku: str
    client_name: str
    category: Literal["fashion", "electronics", "cosmetics"]
    warehouse: Literal["LA", "ZGZ"]
    current_stock: int
    minimum_stock: int


class InventorySkuReference(BaseModel):
    id: int
    name: str
    sku: str
    client_name: str
    category: Literal["fashion", "electronics", "cosmetics"]
    warehouse: Literal["LA", "ZGZ"]


class InventoryMovement(BaseModel):
    id: int
    order_type: Literal["inbound", "outbound"]
    sku_id: int
    quantity: int
    reference: str | None = None
    exit_type: Literal["dispatch", "loss"] | None = None
    tracking_number: str | None = None
    warehouse: Literal["LA", "ZGZ"]
    created_at: datetime
    sku: InventorySkuReference


class InventoryQueryResult(BaseModel):
    operation: Literal["list_products", "get_product", "list_orders"]
    products: list[InventoryProduct] = Field(default_factory=list)
    product: InventoryProduct | None = None
    orders: list[InventoryMovement] = Field(default_factory=list)


def _result_summary(result: Any) -> str:
    if isinstance(result, IncidentToolResult):
        if not result.found:
            return f"not_found id={result.id}"
        return f"incident id={result.id} status={result.status}"
    if isinstance(result, InventoryQueryResult):
        if result.operation == "list_products":
            return f"products count={len(result.products)}"
        if result.operation == "get_product":
            product_id = result.product.id if result.product else "missing"
            return f"product id={product_id}"
        return f"orders count={len(result.orders)}"
    return "success"


def build_mcp_auth() -> tuple[MCPAuth, str]:
    """Configure MCP Auth as a resource server trusting an external OIDC issuer."""

    issuer = os.environ.get("MCP_AUTH_ISSUER", "").strip()
    resource = os.environ.get("MCP_RESOURCE_URL", "").strip()
    if not issuer or not resource:
        raise RuntimeError(
            "MCP_AUTH_ISSUER and MCP_RESOURCE_URL must be configured before startup."
        )

    authorization_server = fetch_server_config(issuer, AuthServerType.OIDC)
    auth = MCPAuth(
        protected_resources=ResourceServerConfig(
            metadata=ResourceServerMetadata(
                resource=resource,
                authorization_servers=[authorization_server],
                scopes_supported=SUPPORTED_SCOPES,
                resource_name="TrackFlow Operations MCP Server",
                resource_documentation=(
                    "https://github.com/michaelderiss/"
                    "ai-engineering-company-project-monorepo-trackflow"
                ),
            )
        )
    )
    return auth, resource


def create_app(
    *,
    auth: MCPAuth | None = None,
    resource_url: str | None = None,
    api_transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    """Create the MCP ASGI application; auth can be injected by isolated tests."""

    if auth is None:
        auth, configured_resource_url = build_mcp_auth()
        resource_url = configured_resource_url
    if not resource_url:
        raise RuntimeError("The MCP resource URL must be configured.")

    mcp = FastMCP(
        name="TrackFlow Operations",
        instructions=(
            "Manage Incidents Manager tickets and query read-only inventory. "
            "Ticket creation and status changes require incidents:write; ticket "
            "lookup requires incidents:read; inventory queries require "
            "inventory:read. Inventory writes are never permitted."
        ),
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
    )
    api_base_url = os.environ.get(
        "TRACKFLOW_API_BASE_URL", "http://127.0.0.1:8000"
    ).rstrip("/")

    async def request_api(
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        incident_auth: bool = False,
        allow_not_found: bool = False,
    ) -> dict[str, Any] | list[dict[str, Any]] | None:
        headers: dict[str, str] = {}
        if incident_auth:
            service_token = os.environ.get("MCP_TRACKFLOW_API_TOKEN", "").strip()
            if not service_token:
                raise ToolFailure(
                    "SERVER_CONFIGURATION_ERROR",
                    "The Incident Manager service credential is not configured.",
                )
            headers["Authorization"] = f"Bearer {service_token}"
        try:
            async with httpx.AsyncClient(
                base_url=api_base_url,
                timeout=5.0,
                transport=api_transport,
            ) as client:
                response = await client.request(
                    method,
                    path,
                    json=payload,
                    headers=headers,
                )
        except httpx.RequestError as exc:
            raise ToolFailure(
                "UPSTREAM_UNAVAILABLE",
                "The TrackFlow API could not be reached.",
            ) from exc

        if allow_not_found and response.status_code == 404:
            return None
        if response.status_code == 404:
            raise ToolFailure("NOT_FOUND", "The requested TrackFlow record was not found.")
        if response.status_code in {400, 422}:
            raise ToolFailure(
                "VALIDATION_ERROR",
                "The TrackFlow API rejected the supplied fields or lifecycle transition.",
            )
        if response.status_code in {401, 403}:
            raise ToolFailure(
                "UPSTREAM_AUTHENTICATION_ERROR",
                "The MCP service credential was rejected by the TrackFlow API.",
            )
        if response.status_code >= 500:
            raise ToolFailure(
                "UPSTREAM_ERROR",
                "The TrackFlow API could not complete the request.",
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise ToolFailure(
                "UPSTREAM_INVALID_RESPONSE",
                "The TrackFlow API returned an invalid response.",
            ) from exc
        if not isinstance(body, (dict, list)):
            raise ToolFailure(
                "UPSTREAM_INVALID_RESPONSE",
                "The TrackFlow API returned an invalid response.",
            )
        return body

    def require_scope(scope: str) -> str:
        auth_info = auth.auth_info
        if auth_info is None:
            raise ToolFailure(
                "AUTHENTICATION_REQUIRED",
                "A valid OAuth bearer token is required.",
            )
        if scope not in auth_info.scopes:
            raise ToolFailure(
                "INSUFFICIENT_SCOPE",
                f"The access token must include the '{scope}' scope.",
            )
        return auth_info.client_id or auth_info.subject

    async def execute_tool(
        name: str,
        scope: str,
        operation: Any,
    ) -> Any:
        client_id = auth.auth_info.client_id if auth.auth_info else None
        client_id = client_id or (auth.auth_info.subject if auth.auth_info else "unknown")
        try:
            require_scope(scope)
            result = await operation()
        except ToolFailure as exc:
            logger.info(
                "mcp_tool_invocation tool=%s client=%s result=error code=%s",
                name,
                client_id,
                exc.code,
            )
            raise RuntimeError(f"{exc.code}: {exc}") from exc
        except Exception as exc:
            logger.exception(
                "mcp_tool_invocation tool=%s client=%s result=error code=INTERNAL_ERROR",
                name,
                client_id,
            )
            raise RuntimeError(
                "INTERNAL_ERROR: The MCP tool could not complete the request."
            ) from exc
        logger.info(
            "mcp_tool_invocation tool=%s client=%s result=%s",
            name,
            client_id,
            _result_summary(result),
        )
        return result

    @mcp.tool()
    async def get_incident(
        incident_id: Annotated[int, Field(gt=0)],
    ) -> IncidentToolResult:
        """Read one Incidents Manager ticket by its numeric incident_id.

        Requires incidents:read. Returns the TrackFlow incident fields and an
        explicit found=false/NOT_FOUND result when no ticket exists.
        """

        async def operation() -> IncidentToolResult:
            data = await request_api(
                "GET",
                f"/api/incidents/{incident_id}",
                incident_auth=True,
                allow_not_found=True,
            )
            if data is None:
                return IncidentToolResult(
                    found=False,
                    id=incident_id,
                    error_code="NOT_FOUND",
                    message="Incident not found.",
                )
            if not isinstance(data, dict):
                raise ToolFailure(
                    "UPSTREAM_INVALID_RESPONSE",
                    "The Incident Manager returned an invalid incident record.",
                )
            return IncidentToolResult(found=True, **data)

        return await execute_tool("get_incident", INCIDENT_READ_SCOPE, operation)

    @mcp.tool()
    async def create_incident(
        title: Annotated[str, Field(min_length=1, max_length=120)],
        description: Annotated[str, Field(min_length=1)],
        category: IncidentCategory,
        status: IncidentStatus,
        origin: IncidentOrigin,
        branch: IncidentBranch,
    ) -> IncidentToolResult:
        """Create a TrackFlow incident using the Incidents Manager contract.

        Requires incidents:write. category, status, origin, and branch must use
        the existing API's documented domain values.
        """

        async def operation() -> IncidentToolResult:
            payload = {
                "title": title,
                "description": description,
                "category": category,
                "status": status,
                "origin": origin,
                "branch": branch,
            }
            data = await request_api(
                "POST",
                "/api/incidents",
                payload=payload,
                incident_auth=True,
            )
            if not isinstance(data, dict):
                raise ToolFailure(
                    "UPSTREAM_INVALID_RESPONSE",
                    "The Incident Manager returned an invalid incident record.",
                )
            return IncidentToolResult(found=True, **data)

        return await execute_tool("create_incident", INCIDENT_WRITE_SCOPE, operation)

    @mcp.tool()
    async def update_incident_status(
        incident_id: Annotated[int, Field(gt=0)],
        status: IncidentStatus,
    ) -> IncidentToolResult:
        """Change a ticket's status through its Incidents Manager lifecycle endpoint.

        Requires incidents:write. Updates use PATCH
        /api/incidents/{incident_id}/status and obey the manager's allowed
        transitions; a generic incident PATCH is not supported.
        """

        async def operation() -> IncidentToolResult:
            data = await request_api(
                "PATCH",
                f"/api/incidents/{incident_id}/status",
                payload={"status": status},
                incident_auth=True,
            )
            if not isinstance(data, dict):
                raise ToolFailure(
                    "UPSTREAM_INVALID_RESPONSE",
                    "The Incident Manager returned an invalid incident record.",
                )
            return IncidentToolResult(found=True, **data)

        return await execute_tool(
            "update_incident_status",
            INCIDENT_WRITE_SCOPE,
            operation,
        )

    @mcp.tool()
    async def query_inventory(
        operation: Literal["list_products", "get_product", "list_orders", "write"],
        sku_id: Annotated[int, Field(gt=0)] | None = None,
    ) -> InventoryQueryResult:
        """Query TrackFlow inventory without changing it.

        Requires inventory:read. list_products returns products with computed
        warehouse stock; get_product requires sku_id; list_orders returns
        inbound/outbound movement history. The write operation is included to
        explicitly reject attempted inventory mutations with READ_ONLY.
        """

        async def query() -> InventoryQueryResult:
            if operation == "write":
                raise ToolFailure(
                    "READ_ONLY",
                    "Inventory is read-only through this MCP server; no inventory write is allowed.",
                )
            if operation == "get_product":
                if sku_id is None:
                    raise ToolFailure(
                        "INVALID_ARGUMENT",
                        "sku_id is required when operation is get_product.",
                    )
                data = await request_api("GET", f"/inventory/products/{sku_id}")
                if not isinstance(data, dict):
                    raise ToolFailure(
                        "UPSTREAM_INVALID_RESPONSE",
                        "The Inventory API returned an invalid product record.",
                    )
                return InventoryQueryResult(
                    operation="get_product",
                    product=InventoryProduct.model_validate(data),
                )
            if operation == "list_products":
                data = await request_api("GET", "/inventory/products")
                if not isinstance(data, list):
                    raise ToolFailure(
                        "UPSTREAM_INVALID_RESPONSE",
                        "The Inventory API returned an invalid product list.",
                    )
                return InventoryQueryResult(
                    operation="list_products",
                    products=[InventoryProduct.model_validate(item) for item in data],
                )

            data = await request_api("GET", "/inventory/orders")
            if not isinstance(data, list):
                raise ToolFailure(
                    "UPSTREAM_INVALID_RESPONSE",
                    "The Inventory API returned an invalid movement list.",
                )
            return InventoryQueryResult(
                operation="list_orders",
                orders=[InventoryMovement.model_validate(item) for item in data],
            )

        return await execute_tool("query_inventory", INVENTORY_READ_SCOPE, query)

    @asynccontextmanager
    async def lifespan(_: Starlette):
        async with mcp.session_manager.run():
            yield

    auth_middleware = Middleware(
        auth.bearer_auth_middleware("jwt", resource=resource_url)
    )
    app = Starlette(
        routes=[
            *auth.resource_metadata_router().routes,
            Mount("/", app=mcp.streamable_http_app(), middleware=[auth_middleware]),
        ],
        lifespan=lifespan,
    )
    app.state.mcp_server = mcp
    app.state.mcp_auth = auth
    return app


def main() -> None:
    app = create_app()
    uvicorn.run(
        app,
        host=os.environ.get("MCP_HOST", "0.0.0.0"),
        port=int(os.environ.get("MCP_PORT", "8001")),
    )


if __name__ == "__main__":
    main()
