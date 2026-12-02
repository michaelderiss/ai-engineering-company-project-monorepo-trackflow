# TrackFlow Operations MCP Server

This server exposes existing TrackFlow APIs to MCP clients over **Streamable
HTTP**. This transport is used instead of stdio because the service is intended
for multiple remote clients. It uses MCP Auth as an OAuth resource server; it
does not use FastMCP's built-in OAuth/auth layer and does not issue access tokens.

## Tools and permissions

| Tool | Purpose | Required scope | Input | Output |
| --- | --- | --- | --- | --- |
| `get_incident` | Read one Incidents Manager record | `incidents:read` | `incident_id` | `found`, API incident `id`, title, description, category, status, origin, branch, timestamps; not-found returns `found=false` |
| `create_incident` | Create an incident through `POST /api/incidents` | `incidents:write` | `title`, `description`, `category`, `status`, `origin`, `branch` | Created incident fields and ID |
| `update_incident_status` | Apply an allowed incident lifecycle transition | `incidents:write` | `incident_id`, `status` | Updated incident fields and ID |
| `query_inventory` | Read product stock or movement history | `inventory:read` | `operation`; `sku_id` for `get_product` | Product(s) with computed stock or inbound/outbound order history |

Incident categories, statuses, origins, branches, inventory categories,
warehouses, and entity IDs use the values defined by the existing APIs. Status
changes always call `PATCH /api/incidents/{incident_id}/status`; the server does
not issue a generic incident PATCH.

`query_inventory` supports `list_products`, `get_product`, and `list_orders`.
Its explicit `write` operation always returns `READ_ONLY` without making an API
request. `inventory:write` is not an advertised scope.

Each tool has a descriptive docstring and typed parameters/results. MCP clients
discover names, descriptions, input schemas, and output schemas through the
standard `tools/list` request.

## OAuth and configuration

Register the MCP resource with an OAuth 2.1 / OIDC provider that supports
standard OIDC discovery, JWT access tokens, JWKS verification, and
resource/audience-bound tokens. The provider must issue these scopes:

- `incidents:read`
- `incidents:write`
- `inventory:read`

Set `MCP_RESOURCE_URL` to the exact externally reachable resource URL, including
`/mcp`. This URL is published as the protected resource identifier and is the
expected access-token audience. In Codespaces, use the public forwarded URL,
not `localhost`. `MCP_AUTH_ISSUER` must be the provider's OIDC issuer URL.

The Incidents Manager API requires its own TrackFlow bearer credential. Set
`MCP_TRACKFLOW_API_TOKEN` to a server-side credential and
`TRACKFLOW_API_BASE_URL` to the existing API; never forward the MCP client's
OAuth token to that API. Inventory GET endpoints are public in the existing API
and are the only inventory endpoints called by this service.

The LangGraph agent is an MCP client and separately requires
`MCP_SERVER_URL` and `MCP_AGENT_ACCESS_TOKEN`. The agent token must be issued
for `MCP_RESOURCE_URL` with at least `incidents:read`. Store credentials only
in the runtime environment or a secret manager.

Example PowerShell setup for a local development server:

```powershell
$env:MCP_AUTH_ISSUER = "https://<oidc-issuer>"
$env:MCP_RESOURCE_URL = "http://localhost:8001/mcp"
$env:TRACKFLOW_API_BASE_URL = "http://localhost:8000"
$env:MCP_TRACKFLOW_API_TOKEN = "<server-side-api-token>"
$env:MCP_PORT = "8001"
uv run python -m mcps.server
```

For external MCP Playground validation, forward port `8001` publicly from
Codespaces, use that public URL in `MCP_RESOURCE_URL`, and authenticate the
client through the configured OIDC provider. The MCP client must request the
appropriate scopes. Protected Resource Metadata is served at the path derived
from the resource URL, normally
`/.well-known/oauth-protected-resource/mcp`.

## Error and audit behavior

| Condition | Protocol result |
| --- | --- |
| Missing or invalid OAuth token | HTTP `401` with a Bearer challenge and MCP Auth metadata reference |
| Valid token missing the tool's scope | MCP tool error `INSUFFICIENT_SCOPE` |
| Invalid arguments or rejected lifecycle transition | MCP tool error `INVALID_ARGUMENT` or `VALIDATION_ERROR` |
| Attempted inventory write | MCP tool error `READ_ONLY` |
| Missing incident or SKU | MCP tool result/error `NOT_FOUND` |
| Downstream service/network failure | MCP tool error `UPSTREAM_UNAVAILABLE`, `UPSTREAM_AUTHENTICATION_ERROR`, or `UPSTREAM_ERROR` |

Every tool execution logs the tool name, authenticated client ID, and success or
safe error code. Tokens, incident descriptions, and inventory payloads are not
written to the audit log.

## Agent integration

`services/agent/tools.py` loads `get_incident` from this server using
`MultiServerMCPClient` and `streamable_http`. The existing graph routes ticket
queries to `mcp_ticket_lookup`; RAG-only and combined ticket-plus-RAG routing
remain unchanged. The client uses a three-second timeout and returns a distinct
not-found result rather than creating a parallel incident store.

## Automated checks

From the repository root:

```powershell
uv sync
uv run pytest tests/mcps/test_server.py tests/pipelines/test_langgraph_agent.py -q
```

The tests cover resource metadata, discovery schemas, missing/invalid bearer
tokens, scope rejection, incident create/status API paths, inventory reads, and
explicit write denial. The public Codespaces MCP Playground flow additionally
requires an available Codespaces port forward and configured OIDC provider.
