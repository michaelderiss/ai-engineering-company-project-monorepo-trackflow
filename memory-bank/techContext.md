# Technical Context

## RFP response generation & evaluation (Milestone 9 Part 2)

- `data/pipelines/rfp_response/graph.py` has two graphs:
  - Outer graph: `prepare → Send section_loop × N → collect`.
  - Section subgraph: `generate → readability ‖ relevance ‖ compliance →
    judge`. The judge loops back to `generate` with
    `feedback_for_generator`, or ends as `passed` / `needs_human_review`.
  - Evaluators write to separate state keys, so parallel writes never
    conflict.
  - Input contract is `trackflow.rfp_intake.handoff/v1`. Output contract is
    `trackflow.rfp_response.approval_handoff/v1`.
- Generators are separate modules under `generators/`. Each exposes
  `template`, `pricing_block`, `tier_table` and `SLA_SCOPE`.
  - First draft: the LLM when `OPENAI_API_KEY` is set, otherwise the KB
    template.
  - Retry: an LLM rewrite, otherwise `reviser.revise(previous_draft,
    evaluation, ctx, department)`. The reviser re-uses the guideline checks
    line by line and inserts the best-matching KB template block.
  - `knowledge.py` parses `docs/company-knowledge-base/*.en.md` directly (no
    Qdrant needed), including the client rate card (shipment/return list
    prices and tiers). It never returns carrier rates.
- `guidelines.py` rule ids:
  - `brief-currency-by-country`
  - `brief-ontime-sla-pct`
  - `brief-returns-min-48h`
  - `brief-volume-discount-table`
  - `brief-no-carrier-rates`
  - `kb-discount-approval`
  - `kb-seasonal-sla-exception`
  - `kb-international-returns-manual`

  The proposal-level §5.2 SLA % is owned by one active section
  (`proposal_obligations`). The §5.4 tier table is required in every section.
- Ticket status is derived from the section rows on every event:
  - `drafting` while any section is pending, drafting or revising; otherwise
    `under_evaluation`.
  - Final status is `needs_human_review` if any section is provisional, else
    `under_evaluation` with `stage=approval_handoff_ready`.
  - Part 3 statuses are not used.
  - `rfp_store.RESTING_STAGES` marks the stages where no job is running.
    Reprocess and redraft return 409 while a job is running.
- Env settings:
  - `RFP_AUTO_DRAFT` (on)
  - `RFP_MAX_ITERATIONS` (3)
  - `RFP_ONTIME_SLA_PCT` (95)
  - `RFP_READABILITY_MAX_GRADE` (14)

## RFP intake & routing (Milestone 9 Part 1)

- Pipeline: `data/pipelines/rfp_intake/graph.py` is its own `StateGraph`:
  convert → classify → (discard | extract_metadata → orchestrate → Send
  `department_worker` × N → synthesize → route_handoff). Nodes do no DB I/O.
  `runner.process_ticket()` persists the result and reports `stage`.
- Department registry (`departments.py`), used exactly as in the BRIEFING:
  - `warehouse`: Ana Whitfield
  - `lastmile`: Carlos Vega
  - `reverse`: Sofía Ramos
  - Unowned requests escalate to Miguel Torres.
  - Currency follows the client country: US→USD, ES→EUR.
- Agents: rules-based by default. With `OPENAI_API_KEY` set, the classifier and
  workers ask the LLM first and fall back to the rules when the answer is
  missing or invalid. `RFP_INTAKE_LLM=off` forces the rules. Workers drop
  any LLM aspect that cites a number not found in the subtask.
- Readability: py-readability-metrics. Texts under 100 words get the same
  formulas applied to the library's counts and are flagged `low_confidence`.
  When NLTK `punkt_tab` is missing, a regex sentence splitter is used.
- Persistence: `services/api/rfp_models.py` and `rfp_store.py` on the inventory
  engine (`DATABASE_URL`). Tables are `rfp_tickets`, `rfp_metadata` and
  `rfp_department_sections` (Part 2/3 columns already exist). Status
  vocabulary follows the BRIEFING. A crashed job stays `analyzing` with
  `stage=failed` plus the error. At startup, stale `analyzing` tickets are
  marked failed.
- API: `services/api/routes/rfp.py` (`/api/rfp/*`, existing app, reached
  through the backoffice `/api` rewrite). Upload uses FastAPI BackgroundTasks.
  The Part 2 handoff contract `trackflow.rfp_intake.handoff/v1` is stored in
  `rfp_tickets.handoff` with the `ready_for_drafting` flag (see the pipeline
  README).

## DEV-55 Celery async reporting

- `services/celery_app.py` creates the shared Celery app using `REDIS_URL` for both broker and result backend; Compose defaults to `redis://redis:6379/0`. A host-launched worker must use `redis://localhost:6379/0` when Redis is published by Compose.
- `services/reporting/routes.py` enqueues the existing weekly warehouse/client performance flow; its message contains only `week_start`. The status endpoint maps Celery states and exposes JSON result/error for terminal tasks.
- `services/reporting/tasks.py` runs the ETL in a separate worker process, late-acks on success, enforces 840s soft/900s hard time limits, retries three times at 2/4/8 seconds, then writes terminal attempt/error/time to `reporting.task_dead_letters` and posts a compact notice to the unconsumed `dead_letter` queue. DLQ persistence requires `TELEMETRY_DATABASE_URL` and schema write access.
- Compose starts Redis with AOF/noeviction, the independent `worker`, and Flower at `localhost:5555`; the worker consumes only the normal `celery` queue. README contains startup/stop instructions.

## Nightly telemetry orchestration

- `scripts/nightly_export.py` is an independent CLI worker, not an API lifespan/background task. It targets yesterday in UTC by default; `TARGET_DATE=YYYY-MM-DD` supports replay/testing.
- `services/job_runner.py` owns the `job_runs` lifecycle and status queries. `services/telemetry/job_runs.sql` installs the table/indexes in the same PostgreSQL database as telemetry (`TELEMETRY_DATABASE_URL`). A partial unique index on `job_name` where status is `processing` makes the status-based lock atomic across processes; no second lock is used.
- The worker exports a deterministic UTC-day snapshot to `data/raw/telemetry_YYYY-MM-DD.csv` only when absent, then executes the existing `data.pipelines.pipeline` CLI in a subprocess. The CSV is audit backup only; Milestone 6 reads from telemetry DB. `job_runs` is orchestration metadata and remains separate from `reporting.pipeline_runs`.
- Production scheduling is host crontab at 02:15 UTC (`CRON_TZ=UTC`, `15 2 * * *`); operational setup, environment, and sample log lines are in `scripts/NIGHTLY_EXPORT.md`. No host crontab is changed by repository code.

## Telemetry Event Storage

- Telemetry persistence uses the dedicated PostgreSQL engine in
  `services/api/telemetry_database.py`; it requires TLS and
  `TELEMETRY_DATABASE_URL`, leaving inventory's `DATABASE_URL` isolated.
- `services/telemetry/schema.sql` is the idempotent Supabase setup; the API
  ingestion route is `/api/telemetry/events`. Server emitters share the same
  strict schema/allowlist and use null session/user IDs rather than account data.
- Technical request timing is emitted from FastAPI middleware; supplier outcome
  events are emitted by the supplier service routes after a persisted mutation
  or a real not-found failure. No frontend instrumentation is required for these
  server-side event types.
- `GET /telemetry/report` and `/api/telemetry/report` require manager/admin
  authentication and query the telemetry engine over a UTC half-open date range.
  `services/telemetry/analysis.py` loads bounded rows into Pandas, refines types
  and timestamps, then groups daily event volume, API error ratio, and mean/p95
  latency by canonical route. A bounded cache keys normalized windows for 60s;
  no dashboard or separate auth metric is included.

## Current repository baseline

## LangGraph RAG Agent

- `services/agent/graph.py` defines an explicit `AgentState` TypedDict containing
  only `question`, `context`, `answer`, and `error`.
- `StateGraph` nodes are single-responsibility: receive, retrieve, generate,
  no-context fallback, and empty-question rejection. Conditional edges route
  after receive and retrieve rather than using a fixed sequence.
- The graph is compiled once before execution with `MemorySaver`; each run uses
  a unique thread ID. The in-memory trace store exposes node order and checkpoint
  snapshots by run ID through `GET /agent/traces/{run_id}`.
- `retrieve_context` calls `data.pipelines.rag.retrieve()` and
  `generate_grounded_answer` calls `data.pipelines.rag.generate_answer()`.
  The monolithic `query()` function is not called from the graph.

## LangGraph External Tools

- `services/agent/tools.py` defines `TicketLookupInput` and `TicketLookupOutput`
  Pydantic contracts. `lookup_ticket()` calls `get_incident` on the OAuth-
  protected server in `mcps/` using `MultiServerMCPClient` over Streamable HTTP,
  with a 3-second timeout.
- The MCP server owns the Incidents Manager HTTP boundary and read-only
  inventory query boundary. The agent has no direct Incidents Manager code path.
- The incident tool is separate from RAG retrieval. Routing is inferred by the
  question, can select RAG, the MCP ticket tool, or both, and records `sources`
  and node order in every trace.
- Bare numeric IDs are interpreted as ticket references only when the question
  contains a status/state/lookup intent; numbers in ordinary RAG policy questions
  do not alone cause ticket routing.

## OAuth MCP Server

- `mcps/server.py` exposes `get_incident`, `create_incident`,
  `update_incident_status`, and `query_inventory` over Streamable HTTP at `/mcp`.
- MCP Auth is configured as an OAuth resource server using OIDC discovery,
  JWKS-backed bearer JWT validation, Protected Resource Metadata, resource
  audience binding, and tool-specific `incidents:read`, `incidents:write`, or
  `inventory:read` scope checks. No inventory write scope exists; the explicit
  `write` operation returns `READ_ONLY`.
- The MCP server calls existing Incidents Manager and inventory API endpoints;
  status changes use only `PATCH /api/incidents/{id}/status`. MCP OAuth access
  tokens are not forwarded to the existing API; incident calls use the separate
  server-side `MCP_TRACKFLOW_API_TOKEN`.
- MCP Auth's published PyPI release predates its resource-server API, so the
  project pins the upstream `v0.2.0b1` commit. The MCP server requires
  `MCP_AUTH_ISSUER` and the externally reachable `MCP_RESOURCE_URL`; the agent
  client additionally requires an audience-bound `MCP_AGENT_ACCESS_TOKEN`.
- Automated tests cover tool discovery, authentication rejection, scope
  enforcement, API contract paths, and inventory write denial. External MCP
  Playground verification through a public Codespaces port and a configured
  OIDC provider remains an operator validation step.

## CX Agent Harness and Guardrails (Milestone 8 Part 2)

- The hardened agent is the same CX LangGraph/RAG/MCP/memory agent. Graph flow:
  `receive -> input_guard -> (END if blocked | casual_answer | order_answer |
  classify -> ...) -> output_guard -> END`. `run_agent(question, session=None)`.
- `services/agent/prompts.py` holds the CX system prompt (Valentina Cruz's
  first-line agent; domain = tracking, returns/SLAs by US vs Spain, incidents).
  Messages: system prompt + server-built session system message; RAG/tool/memory
  text goes in `<untrusted_document>` tags and customer text in `<user_message>`
  tags inside the user role. The prompt contains a canary used for leak detection.
  `data.pipelines.rag.generate_answer` (salesperson prompt) is still used by
  `/knowledge/query` only.
- `services/agent/guardrails.py` layers: instruction override (EN/ES, leetspeak,
  zero-width, spaced letters), session order authorization, personal use,
  sensitive-data requests, US/ES policy mixing (rewrites the retrieval question
  to the order's country), scope redirect, external-content isolation, memory
  poisoning filter, output validation (JSON/empty/oversize, prompt leak, carrier
  rates, commercial terms, warehouse locations, foreign order IDs).
- Every trigger is logged on `trackflow.agent.guardrails` with failure type
  `structural|content|security` and counted in-process; exposed by
  `GET /agent/guardrails/summary` (`POST /agent/guardrails/reset`) and by
  `uv run python scripts/guardrail_report.py` (offline, stubs LLM/RAG).
- `services/agent/session.py` `DEMO_SESSIONS` stands in for real customer-portal
  auth; `/agent/query` accepts optional `session_id` (unknown id -> 401).
  Order references require a session that owns them; bare incident ticket IDs
  keep the previous MCP ticket behavior.
- Deterministic tests: `tests/pipelines/test_agent_guardrails.py` (no live LLM).

This repository now combines three active implementation layers:

- repo-level agent governance and memory-bank rules
- Milestone 2 logistics utilities and test interface in `src/`
- Next.js UI surfaces in `uis/website` and `uis/backoffice`

## Existing implementation surfaces

### 1. Milestone 2 TypeScript utility layer in src

The `src/` folder now includes a substantial Milestone 2 implementation, not only static prototype files.

Core modules:

- `src/types/models.ts`: domain types for products, shipments, carriers, inventory movements, and sample datasets.
- `src/utils/collections.ts`: filtering and sorting utilities for product and carrier operations.
- `src/utils/search.ts`: linear search and binary search utilities.
- `src/utils/transformations.ts`: shipping-cost calculation, carrier scoring/selection, and aggregation utilities.
- `src/utils/validations.ts`: validation helpers for product, shipment, and carrier entities.
- `src/index.ts`: central export barrel.
- `src/demo.ts`: demo runner that exercises all major utility functions.

Milestone UI/test surface:

- `src/index.html`: browser testing console for Milestone 2 operations.
- `src/testing-interface.js`: event handlers and in-browser operation orchestration for filters, search, sorting, carrier scoring, reports, and validations.
- `src/milestone2-output.js`: shared Milestone 2 output helper that powers dummy-order output generation for both browser testing and Node scripts.
- `scripts/generate_milestone2_output.cjs` now reads `products`, `carriers`, `shipments`, and optional `milestone2OrderContext` directly from `src/testing-interface.js`, making the sync artifacts source-aligned with the UI test dataset.
- `scripts/generate_milestone2_output.cjs` supports `--shipment=<shipmentId>` to force output generation for a specific testing-interface shipment.
- `scripts/generate_milestone2_output.cjs` also supports `TRACKFLOW_SHIPMENT_ID=<shipmentId>` as an environment override when no `--shipment` argument is passed.
- `src/milestone2-output.js` now supports `selectedShipmentId`, enabling generation from the shipment currently selected in `src/testing-interface.js`.
- `src/testing-interface.js` now maintains an `activeShipmentId` context updated by user operations and passes it to milestone output generation.
- `src/TrackFlow.html` includes anchor-based top navigation links targeting `#header`, `#site-nav-target`, `#contact`, and `#footer`, with `Apply` linking to `application.html`.

Implication:

- Milestone 2 logic currently has a concrete home in `src/` and can be manually exercised from the test interface.
- This logic is not yet packaged for direct reuse from `packages/shared`.

### 2. Public website app

`uis/website` is now a TypeScript Next.js app with Milestone 1 section parity restored.

Observed characteristics:

- App Router files use TypeScript (`layout.tsx`, `page.tsx`).
- `package.json` includes `typecheck` and TypeScript dev dependencies.
- `tsconfig.json` and `next-env.d.ts` are present.
- The page includes header/nav, hero, benefits/services, contact section, and footer.

### 3. Backoffice app

`uis/backoffice` is now a TypeScript Next.js app and no longer computes carrier mapping inline in the page component.

Observed characteristics:

- App Router files use TypeScript (`layout.tsx`, `page.tsx`).
- `package.json` includes `typecheck` and TypeScript dev dependencies.
- `tsconfig.json` and `next-env.d.ts` are present.
- Route `/` is now an Operations Home launcher with a dropdown for available internal pages.
- `uis/backoffice/lib/milestone2.ts` parses `.trackflow-dummy-order.txt` and returns structured values.
- `uis/backoffice/lib/milestone2.ts` reads `.trackflow-milestone2-output.json` as the single source for rendered Milestone 2 output.
- `uis/backoffice/app/milestone-2-output/page.tsx` renders imported Milestone 2 output on screen.
- `uis/backoffice/package.json` now runs `milestone2:sync` automatically before `dev` and `build`.

Implication:

- Backoffice depends on a file-based integration path to generated output, which is good for milestone visibility but can become stale without regeneration.

### 4. Legacy/internal reference app

`uis/talent-pipeline-tracker` remains a functional TypeScript Next.js app but is domain-misaligned (recruitment rather than logistics). It should be treated as reference or migration candidate, not as the business source-of-truth UI.

### 5. Shared package

`packages/shared` retains placeholder TypeScript types (`Id`, `BaseEntity`) and now also owns Python incident CSV validation and manager contracts/mappings. Milestone 2 TypeScript domain models remain in `src/`.

### 6. Auth/API service layer

The API service now includes a TinyDB-backed identity layer for TrackFlow users and profiles. Relevant implementation details:

- `services/api/auth.py` centralizes JWT creation, decoding, and bearer-token validation via `OAuth2PasswordBearer` and `python-jose`.
- `services/api/database.py` persists user and profile records in `services/api/data/users.json` with a one-to-one profile mapping on `user_id`.
- `services/api/routes/auth.py`, `services/api/routes/users.py`, and `services/api/routes/profiles.py` expose the login and protected CRUD flow.
- `main.py` protects the internal API routes and seeds an admin user by default so the service can authenticate staff requests with a bearer token.

### 7. Frontend auth layer (AUTH-02)

The backoffice and talent-pipeline-tracker apps now implement a complete JWT-based authentication flow:

**Auth library** (`uis/backoffice/lib/auth.ts`):
- Token storage in `localStorage` under key `trackflow_access_token`.
- `getToken()` / `setToken()` / `clearToken()` — safe localStorage access with try/catch fallback.
- `isAuthenticated()` — boolean check for existing token.
- `redirectToLogin()` / `redirectToHome()` — window-level redirects.
- `apiFetch<T>(path, options?)` — generic fetch wrapper that attaches `Authorization: Bearer <token>`, auto-sets `Content-Type: application/json` (skipped for `FormData` bodies), and handles 401 responses by clearing the token and redirecting to `/login`. Parses structured error responses (string `detail` or array of validation errors).
- `API_BASE` sourced from `NEXT_PUBLIC_INCIDENTS_API_BASE_URL` env var (default `http://localhost:8000`).

**Route-level auth guard** (`uis/backoffice/app/layout.tsx` and `uis/talent-pipeline-tracker/app/layout.tsx`):
- Inline `<AuthGuardScript />` in the `<head>` that runs before any page content.
- Public paths (`/login`, `/register`, `/logout`) are exempt from auth checks.
- All other paths redirect to `/login` if no token is found in localStorage.
- Talent pipeline tracker uses the same shared token for route protection (no login UI — users are redirected to the backoffice login page).

**Auth pages** (all under `uis/backoffice/app/`):
- `/login` — email/password form → POST `/auth/login` (form-urlencoded) → stores JWT → redirects to `/`.
- `/register` — email/password + optional profile fields → POST `/users` (JSON) → POST `/auth/login` → stores JWT → redirects to `/`.
- `/account/profile` — loads user from GET `/auth/me` and profile from GET `/profiles/me` → editable form for display_name/phone/address → saves via PATCH `/profiles/me`.
- `/logout` — calls `clearToken()` → redirects to `/login`.

**Protected page updates** (existing pages that now send Bearer tokens):
- `uis/backoffice/app/suppliers/page.tsx` — all 4 API calls use local `authFetch()` wrapper with token injection and 401 handling.
- `uis/backoffice/app/incident-file-analyzer/page.tsx` — POST to analysis endpoint uses `authFetch()`, correctly handling FormData (no Content-Type override).

**API endpoint added** (`services/api/routes/profiles.py`):
- `PATCH /profiles/me` — creates profile if missing (via `create_profile_for_user`), updates if existing (via `update_profile_for_user`). Accepts `ProfileCreate` payload, returns `Profile` response model.

**Scope**:
- `uis/website/` — completely unaffected (no auth guard, no changes).

### 8. Password recovery and change (AUTH-03)

- `POST /auth/forgot-password` looks up active users, issues a signed JWT with a `password_reset` purpose and configured expiry, persists a hashed token ID in the TinyDB `password_reset_tokens` table, and queues reset email delivery through FastAPI background tasks. Its response is identical for registered and unknown emails; delivery failures are logged without changing that response or waiting on Resend latency.
- `POST /auth/reset-password` validates signature, expiry, token purpose, matching server-side state, and unused status. It stores the new bcrypt hash and marks the token used. The token record stores no raw reset token.
- `POST /auth/change-password` requires a valid bearer token and verifies the current password before calling the existing user update path.
- Token expiry is configured with `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` (default 30). The email link base is `BACKOFFICE_URL` (default `http://localhost:3000`). Resend uses `RESEND_API_KEY` and `RESEND_FROM_EMAIL`; `services/api/main.py` loads the root `.env` (not `uis/.env`) through `python-dotenv` before importing auth settings. `JWT_SECRET_KEY` is also loaded from the environment; the development fallback is generated per process, so deployments must configure one stable value shared by API instances. Reset email delivery falls back to printing the reset link in the API console when Resend is unconfigured, blocked by the network, or rejects the sender, so the local flow works without real mail delivery.
- Backoffice reads the API base from `uis/backoffice/.env.local` (`NEXT_PUBLIC_INCIDENTS_API_BASE_URL`, git-ignored); that value is baked in at build/start time, so it must stay in sync with the root `.env` when the API URL changes.
- Backoffice routes: `/forgot-password` and `/reset-password` are public; `/account/change-password` remains behind the existing auth guard. Login and profile pages link to the respective workflows.
- Root `.env.example` documents required settings; `.gitignore` excludes `.env` and other local env files while permitting examples. `services/api/README.md` documents Resend setup and API startup.
- TinyDB reset-token consumption is serialized within one API process. For multi-worker production deployments, move identity/token persistence to a transactional database to guarantee race-free one-time consumption across processes.

### 9. Centralized Incident Manager (CIM1-CIM3)

- Business contract: `trackflow-BRIEFING.en.md`. Shared CSV rules are in `packages/shared/incident_validation.py`; manager Pydantic contracts, allowed values, display labels, transformations, and lifecycle transitions are in `packages/shared/incidents.py`.
- `shared/incidents_analysis/analysis.py` imports the extracted validator, preserving analyzer behavior. `scripts/seed_incidents.py` reuses it before mapping valid CSV rows to customer incidents; date/title/branch/category/status mapping matches the briefing.
- `services/api/incidents.py` uses standard-library SQLite with database CHECK constraints, parameterized queries, transactional status changes, and a separate unique import ledger. Storage: git-ignored `services/api/data/incidents.sqlite3`. No new dependencies; auth/suppliers remain TinyDB-backed.
- `services/api/routes/incidents.py` exposes bearer-protected POST/GET `/api/incidents`, GET detail, PATCH status, GET summary, and GET options. Static analyzer routes remain registered before the detail route. Options supply the frontend's labels and valid next statuses, avoiding duplicate frontend enums.
- The API returns scoped JSON 400 field errors for manager validation, 404 for missing records, and generic JSON 500 responses for unexpected errors. Read endpoints support empty storage. Summary is global, independent of list filters, with zeros for every allowed value.
- `/incidents` is a protected backoffice page with form, list, filters, and summary sections. `uis/backoffice/lib/incidents.ts` provides a timeout-aware authenticated API client and typed field errors. The page isolates request states, preserves form input on failure, and rolls optimistic status changes back if the update fails.
- Historical seed is explicit (`python scripts/seed_incidents.py`), never an automatic startup import. Expected seed-only totals are 95 incidents, statuses 29 open/52 resolved/14 discarded, categories 14 lost_parcel/45 carrier_issue/19 delivery_failure/17 returns_issue, and branches 50 la_office/45 zaragoza_office.
- Tests in `tests/test_incidents_api.py` isolate persistence using temporary databases. Browser failure checks use intercepted responses rather than disrupting the user's running API. Setup and manual verification live in existing app/API READMEs.

### 10. Test infrastructure (AUTH-088 / API-042 / FE-019)

- **Backend (pytest).** Configured in root `pyproject.toml`: `[tool.pytest.ini_options]`
  sets `pythonpath = ["."]` (so `services` / `packages` resolve), `testpaths = ["tests"]`,
  and `addopts = "--cov --cov-report=term-missing"`. Coverage: `[tool.coverage.run]`
  `source = ["services.api"]`, `omit = ["services/api/data/*"]`. Dev deps
  (`[dependency-groups] dev`): **`httpx<0.28` (CRITICAL pin — 0.28.1 breaks
  starlette TestClient)**, pytest>=9.2.0, pytest-cov>=7.1.0, freezegun>=1.5.0.
  Run with `uv run pytest` from the repo root (NOT bare `pytest`). Shared fixtures
  in `tests/conftest.py` (isolated TinyDB, TestClient, frozen clock). Auth token
  expiry tests rely on `freezegun.freeze_time` because
  `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` is read at module import time and must be
  `monkeypatch`ed on `services.api.auth`.
- **Backend results (last full run):** 152 passed; `auth.py` 100%, `routes/auth.py`
  100%, `routes/users.py` 96%, `routes/profiles.py` 93%, `routes/suppliers.py`
  100%, `database.py` 94%, overall `services.api` 93%. Auth-only: 51 tests.
  Endpoint suites: users/profiles/suppliers = 56 tests.
- **Frontend (Jest).** `uis/backoffice` has Jest 30 + ts-jest as devDeps and a
  `"test": "jest"` script. `jest.config.ts` is non-trivial: `rootDir = "../.."`
  (monorepo root) so `packages/shared/http.ts` gets coverage-attributed; the ts-jest
  transform uses the **explicit** path `<rootDir>/uis/backoffice/node_modules/ts-jest`
  (the `preset: "ts-jest"` shortcut fails because rootDir is not the app dir);
  `moduleDirectories` includes `uis/backoffice/node_modules`; `collectCoverageFrom`
  scopes to `uis/backoffice/lib/auth.ts`, `uis/backoffice/lib/incidents.ts`,
  `packages/shared/http.ts`. Run with `npx jest --coverage` from `uis/backoffice`.
- **Frontend results (last full run):** 25 passed across 3 suites;
  `http.ts` 85.45% stmts, `auth.ts` 79.54%, `incidents.ts` 100%.
- **TS pitfalls encountered:** the `jsonResponse` helper needed parentheses —
  `ok ?? (status >= 200 && status < 300)` — to satisfy TS5076; the localStorage
  test mock is typed `MockedStorage = Storage & { jest.Mock methods }` so
  `.mockImplementation` typechecks (casting `as unknown as Storage` alone erases
  the jest types).
- `TESTING.md` at the repo root is the canonical testing guide (run commands,
  per-case plans, AI findings, real coverage numbers, test counts).

### 11. Cross-Cutting Error Handling

- `packages/shared/http.ts` is the shared TypeScript request boundary: 15-second default timeout, safe status mapping, controlled field errors, guarded JSON parsing, and optional domain validators. Backoffice auth/CIM/supplier/analyzer clients and tracker requests use it; raw response bodies and native fetch/parser messages are not shown in the UI.
- Backoffice now separates profile 404 from load failure, exposes supplier mutation/recovery states, and downloads CSV via authenticated fetch with object-URL cleanup. Tracker read failures have retry controls. All Next.js apps have route error/loading components.
- FastAPI errors are consistently JSON, preserve HTTP auth headers, and expose field errors without echoing invalid inputs. CIM uses 400 validation responses, other schema validation 422; unexpected failures return generic 500. The global handler logs exception type rather than sensitive payloads. Failed startup storage reports health 503 without leaking details.
- CSV header/row-width validation is shared in `packages/shared/incident_validation.py`. Seed/analyzer scripts catch specific file, encoding, parse and storage errors; the Git memory guard fails closed on subprocess failure. CLI diagnostics go to stderr with nonzero critical exits.
- Reset console delivery is disabled unless `ALLOW_PASSWORD_RESET_CONSOLE_FALLBACK=true`; enable only for local development. This supersedes older notes describing an automatic fallback. Default provider failures expose no reset links or recipients in logs.
- Auth regression tests now isolate TinyDB storage. `tests/test_error_handling.py` and `tests/http-errors.test.cjs` cover safe failure contracts; see `docs/ERROR_HANDLING.md` for audit evidence and browser/CLI checks. Tracker's Next.js bundler root includes the repository so shared TypeScript imports compile.

### 12. Backend Inventory Management (Milestone 5)

- Canonical entity/seed brief: `trackflowcompany-BRIEFING.en.md`. Inventory is
  part of the existing FastAPI service under `services/api`; do not create a
  parallel service at `services/` root. TinyDB auth/users remain unchanged.
- SQLModel tables are in `services/api/inventory_models.py` (`SKU`, `StockEntry`,
  `StockExit`); Pydantic request/response contracts are in
  `services/api/inventory_schemas.py`. Tables are `inventory_skus`,
  `inventory_stock_entries`, and `inventory_stock_exits`. Both movement tables
  have database-enforced FKs to the SKU table; SQLite test engines also enable
  `PRAGMA foreign_keys=ON`.
- `services/api/inventory_database.py` loads the root `.env`, creates the
  SQLModel engine from `DATABASE_URL`, provides the request-scoped session, and
  runs idempotent seed data after TinyDB's admin user has been initialized.
  Root `pyproject.toml` already declares `sqlmodel` and `psycopg2-binary`; both
  are also listed in `services/api/requirements.txt`. `.env.example` contains a
  non-secret transaction-pooler placeholder. Never print or commit the actual
  connection string.
- `services/api/main.py` initializes SQLModel metadata and seed rows at startup
  and registers `services/api/routes/inventory.py` with `/inventory` prefix.
  Product/order GETs are public; create SKU, inbound, and outbound routes require
  `get_current_user`. `user_uuid` is a stringified TinyDB ID because current
  TinyDB `User.id` is an integer; there is no SQLModel User table.
- `current_stock` exists only in response schemas and is calculated from sums
  grouped by `(sku_id, warehouse)`. SKU records are warehouse-specific; LA and
  ZGZ totals are never combined. There is no direct stock-mutation endpoint.
  Outbound creation locks the SKU row and checks available stock in the same
  transaction before inserting; the response uses the exact insufficient-stock
  message from the milestone brief. Dispatches require a nonblank tracking number;
  losses require null.
- Startup seeds 6 SKUs, 4 entries (including repeated receipts for one SKU), and
  3 exits (dispatch and loss). Seeded totals include 25 units for the LA sneaker,
  14 for the ZGZ sneaker, and 11 LA earbuds.
- `tests/conftest.py` swaps the production engine for a disposable SQLite engine
  per test and disposes it at teardown. `tests/test_inventory_api.py` covers all
  routes and critical constraints. Last full run: **167 passed**, 94% total API
  coverage; inventory routes 92%, inventory database 97%.
- Live Supabase smoke verification passed after startup: six SKUs were listed
  with expected per-warehouse stock, authenticated create/inbound/dispatch flows
  worked, oversell returned 400, and missing dispatch tracking returned 422.
  A random temporary account and uniquely named test SKU/movements were removed
  after verification; seeded stock was unchanged. Do not retain the API server
  between work sessions unless actively testing.
- TinyDB already contained an admin account whose password hash did not match
  the initial default. `seed_users()` intentionally skips existing admin
  records, so changing `TRACKFLOW_ADMIN_PASSWORD` does not reset that password.
  Never store credentials or password hashes in memory; use the current local
  admin credential or a temporary account for future write smoke tests.
- Setup and route access rules are documented in `services/api/README.md`.

### 13. Inventory Backoffice Interface (Milestone 5.2)

- The four protected UI routes are `/inventory/products`,
  `/inventory/orders/inbound`, `/inventory/orders/outbound`, and
  `/inventory/orders`; protection comes from the existing root layout auth
  script, which covers all routes except the explicit auth pages.
- `uis/backoffice/lib/inventory.ts` is the only inventory API integration point.
  It reads `NEXT_PUBLIC_INVENTORY_API_URL` (fallback: existing API base), adds
  the `Authorization: Bearer` token from `trackflow_access_token`, handles 401
  by clearing the token and redirecting, and validates response payloads.
  Components do not call `fetch` directly.
- The product list displays computed stock by warehouse and links into
  preselected movement forms. Outbound selection fetches the individual SKU to
  show fresh stock before quantity entry; an over-stock warning is advisory and
  API rejection remains authoritative. Movement history is read-only and shows
  nested SKU data, entry/exit type, quantity, timestamp, and `user_uuid`.
- Stock visual thresholds are currently 0 = out, 1–9 = low, 10+ = healthy. They
  are documented next to the CSS rules and should be replaced with per-SKU
  reorder points if operations defines them.
- `uis/backoffice/.env.local` sets `NEXT_PUBLIC_INVENTORY_API_URL` to local API
  origin. This public environment variable is embedded at build time; restart the
  dev server or rebuild after changes. Root `.env.example` has a non-secret local
  placeholder.
- The shared HTTP safe-message validator permits only inventory oversell errors
  matching the expected SKU/integer format. Do not expose arbitrary response
  details. Tests cover that safe format and reject malformed details.
- Backoffice Jest: 32 tests in 4 suites, inventory client 88.88% statements,
  aggregate 87.74%. `npm run typecheck` and `npm run build` pass. Build changed
  `tsconfig.json` to the required `jsx: preserve` setting.

## Feedback-related status

- Website section parity issue: resolved in `uis/website`.
- JavaScript vs TypeScript issue for website/backoffice: resolved.
- Backoffice inline logic issue: resolved by importing generated output based on `src/testing-interface.js` data.
- Milestone output consistency is now driven by `scripts/generate_milestone2_output.cjs`, which writes both `.trackflow-dummy-order.txt` and `.trackflow-milestone2-output.json` from the shared helper using `src/testing-interface.js` data as input.
- The shared TrackFlow website surface was restored to the componentized state expected by the review: reusable `Header` and `FeatureCard` components, a shared content file in `src/trackflow-website/content.ts`, and the public/backoffice apps both rendering the same screen.
- The Next.js 16 app boundary issue was fixed by aliasing the source content with `@trackflow-content` and adding the matching webpack/Turbopack config in both app folders so the root-level content file resolves correctly without breaking the build.
- Final validation status: both `uis/website` and `uis/backoffice` pass `npm run build` in the current restored baseline.

## Technical constraints and assumptions

- Work must preserve monorepo structure and remain Windows-friendly.
- Milestone 2 logic in `src/` is currently authoritative for local utility behavior and demo coverage.
- A future decision is needed on consolidation: keep `src/` as milestone playground vs move reusable logic to `packages/shared`.

## DEV-53 nightly export worker notes

- The standalone worker uses the UTC day for CSV and orchestration idempotency, then passes the Monday of that date's ISO week to the existing weekly ETL (`data.pipelines.pipeline --week-start`). This preserves Milestone 6's weekly aggregation contract; it does not read from the CSV.
- Worker CLI loads repository-root `.env.worker` for local development with `override=False`. Production should provide `TELEMETRY_DATABASE_URL` via the host's secret environment file.
- The installed Prefect 2 API uses `get_run_logger()` with no positional module name. Optional task failures must be caught explicitly by the load subflow if they are not to fail the pipeline.
- End-to-end live check passed for target 2026-11-10: 20 CSV data rows, `job_runs` completed, `reporting.pipeline_runs` completed, zero processing locks. ETL extracted zero rows because none of the day's events match its supported business KPI event types.
- Production cron is documented but not installed from this Windows environment. Operator deployment remains required.

## Validation and working practices

- Website and backoffice have local validation commands: `npm run typecheck` and `npm run build`.
- Memory updates remain mandatory when architecture, milestone output, or workflow interpretation changes.
- Git hygiene from earlier GH001 issue remains relevant: generated artifacts (`node_modules`, `.next`, `out`) must stay untracked.

## Sales model evaluation (ETM)

- `scripts/train_sales_forecast.py` now performs an end-to-end regression evaluation for `revenue_eur` from consolidated TrackFlow rows. The 8-year/2-year split is anchored to the original series (2016-01–2023-12 vs 2024-01–2025-12); lag warm-up means 84 training feature rows and 24 holdout rows.
- Features are one-step-ahead and causal (past-only revenue, shipments, revenue-per-shipment lags and shifted rolling means, plus calendar/seasonality features). Five-fold expanding-window TimeSeriesSplit is used without shuffling; models are fit only on each fold's training prefix. Validation can use prior observed months, consistent with rolling monthly forecasts.
- `data/eval/evaluation_report.md` records train/validation MAE and RMSE, CV mean ± sample SD, explicit diagnosis, concrete action, business metric rationale, and MSE/Gini/K2 holdout measures. A country operation-mix PSI is unavailable from consolidated-only data and is not fabricated. Learning curve and holdout charts plus JSON/CSV metric artifacts are generated by rerunning the script.
- `scikit-learn` and `matplotlib` are declared in `pyproject.toml` and `uv.lock` for reproducibility.

## Milestone 7 � RAG & Knowledge Base (tech context)

- Qdrant vector search + OpenAI embeddings/generation for the TrackFlow knowledge assistant.
- `data/process/rag.py` handles chunking/embedding/ingestion; `data/pipelines/rag.py` handles retrieval/generation/query orchestration. Both import `OpenAI` at module level so tests can patch `data.process.rag.OpenAI` / `data.pipelines.rag.OpenAI`.
- Env vars: `QDRANT_URL`, `QDRANT_API_KEY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`. Collection `trackflow_docs` (dim 1536, model `text-embedding-3-small`). Generation model `gpt-4o-mini`.
- Chunking strategy: fixed-size overlapping chunks (see `docs/rag/rag-design.md`); `min_score` filter on retrieval.
- API: `POST /knowledge/query` in `services/api/routes/knowledge.py` (registered in `services/api/main.py`). UI: `uis/rag-query/index.html`.
- Tests: `tests/pipelines/test_rag.py` (11 tests) use a `FakeScoredPoint` helper and mocked OpenAI/Qdrant � no live external services required.
- External service assumption: a running Qdrant instance and valid OpenAI key are required for `setup()`/live queries; unit tests do not touch these.
