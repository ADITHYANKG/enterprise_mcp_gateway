# Universal Enterprise MCP Gateway

A centralized gateway that connects to multiple [Model Context Protocol](https://modelcontextprotocol.io)
servers, discovers their tools, resources and prompts at runtime, and puts
authentication, per-user authorization, human approval, audit logging and
observability in front of every tool call, whether it comes from a person, the
API, or an LLM agent.

- Design and rationale: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- Registering the Filesystem, PostgreSQL, GitHub and Weather servers: [docs/MCP_SERVERS.md](docs/MCP_SERVERS.md)

## What it does

| Area | Summary |
|---|---|
| Server registry | Register, update, remove, enable, disable, connect, disconnect, health-check. stdio and Streamable HTTP. Automatic reconnect with backoff. |
| Discovery | Tools, resources and prompts are read from each server, stored with their origin, refreshed on demand and when the server announces a change. Nothing about a specific server is hardcoded. |
| Execution | One code path for every tool call: authorize, validate arguments against the tool's JSON Schema, rate-limit, time out, record, audit. |
| Access control | JWT access tokens with rotating refresh tokens. Roles (Admin, Developer, Viewer) plus per-user server grants and per-tool allow / deny. Default deny. |
| Approval | Sensitive tools pause in a LangGraph workflow (`interrupt()` / `Command(resume=...)`) stored in PostgreSQL. Approvals are bound to the exact arguments, single-use, expiring, and cannot be self-granted. |
| Agent | A LangGraph agent on any OpenAI-compatible model (Ollama by default) that can only use the tools its user can. |
| Observability | Structured JSON logs with secret redaction, request IDs, an audit log, a metrics summary API, OpenTelemetry traces and metrics, optional Langfuse tracing. |
| Dashboard | React app: overview, servers, tool explorer, execution log, approval center, users, audit log, agent. |

## Stack

Python 3.12+, FastAPI, Pydantic v2, MCP Python SDK 2.x, LangGraph, SQLAlchemy 2 +
Alembic, PostgreSQL, Redis, structlog, OpenTelemetry. React 19, TypeScript,
Tailwind CSS 4, Vite. Docker Compose.

## Quick start (Docker)

Prerequisite: Docker with Compose.

```
cp .env.example .env
```

Edit `.env` and replace every `CHANGE_ME`:

| Variable | How to fill it |
|---|---|
| `POSTGRES_PASSWORD`, `REDIS_PASSWORD` | `python -c "import secrets; print(secrets.token_hex(24))"` (URL-safe characters only) |
| `GATEWAY_JWT_SECRET_KEY` | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `GATEWAY_SECRETS_ENCRYPTION_KEY` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `GATEWAY_BOOTSTRAP_ADMIN_PASSWORD` | The first administrator's password, at least 12 characters |

Then:

```
docker compose up --build -d
```

Open **http://localhost:8080** and sign in with `GATEWAY_BOOTSTRAP_ADMIN_EMAIL`
and the password you chose. Register a server next: see
[docs/MCP_SERVERS.md](docs/MCP_SERVERS.md) (the bundled Weather server needs no
credentials).

What Compose starts: PostgreSQL, Redis, a one-shot `migrate` job (Alembic), the
gateway, and nginx serving the dashboard and proxying `/api`. Only the dashboard
port is published, on loopback. For the agent, point `GATEWAY_LLM_BASE_URL` at
your model endpoint; an Ollama on the host is
`http://host.docker.internal:11434/v1`.

## Local development

Prerequisites: Python 3.12+, Node 20+, Docker.

```
cp .env.example .env                     # fill in as above
docker compose up -d postgres redis      # infrastructure only

cd backend
python -m venv .venv
.venv\Scripts\activate                   # Windows;  source .venv/bin/activate elsewhere
pip install -c requirements.lock -e ".[dev]"
alembic upgrade head
uvicorn app.main:create_app --factory --reload

cd ../frontend
npm install
npm run dev                              # http://localhost:5173, proxies /api to :8000
```

API docs (outside production): http://localhost:8000/docs

If port 5433 or 6379 is taken, change `POSTGRES_PORT` / `REDIS_PORT` in `.env`
and the matching `GATEWAY_DATABASE_URL` / `GATEWAY_REDIS_URL`.

## Roles

| | Admin | Developer | Viewer |
|---|---|---|---|
| See servers, tools, metrics | yes | yes | yes |
| Execute tools | all enabled tools | only tools granted to them, on servers granted to them | no |
| Run the agent | yes | yes | no |
| Register / edit / remove servers, toggle tools | yes | no | no |
| Connect / refresh a server | yes | servers they hold a `manage` grant on | no |
| Decide approval requests | yes, except their own | no | no |
| Manage users and grants, read the audit log | yes | no | no |
| See execution history | everyone's | their own | their own |

An explicit per-user **deny** on a tool overrides everything, including Admin.
Self-registration, when enabled, creates Viewers.

## API

All under `/api/v1`, JSON, `Authorization: Bearer <access token>`. Errors are
`{"error": {"code", "message", "request_id", "details?"}}`.

| Group | Endpoints |
|---|---|
| Auth | `POST /auth/register`, `/auth/login`, `/auth/refresh`, `/auth/logout`; `GET /auth/me` |
| Users | `GET /roles`; `GET, POST /users`; `GET, PATCH /users/{id}`; `GET /users/{id}/permissions`; `PUT, DELETE /users/{id}/servers/{server_id}`; `PUT, DELETE /users/{id}/tools/{tool_id}` |
| Servers | `GET, POST /servers`; `GET, PATCH, DELETE /servers/{id}`; `POST /servers/{id}/enable`, `/disable`, `/connect`, `/disconnect`, `/refresh`; `GET /servers/{id}/health` |
| Tools | `GET /tools` (search, filter, paginate); `GET, PATCH /tools/{id}`; `POST /tools/{id}/execute` |
| Resources, prompts | `GET /resources`; `POST /resources/{id}/read`; `GET /prompts`; `POST /prompts/{id}/get` |
| Executions | `GET /executions`; `GET /executions/{id}` |
| Approvals | `GET /approvals`; `GET /approvals/{id}`; `POST /approvals/{id}/approve`, `/reject` |
| Agent | `POST /agent/runs`; `GET /agent/runs/{thread_id}` |
| Observability | `GET /metrics/summary`; `GET /audit-logs` |
| Health (no prefix, no auth) | `GET /health/live`, `/health/ready` |

`POST /tools/{id}/execute` returns **200** with the result, or **202** with an
`approval_request_id` when the tool requires approval. After someone else
approves, the operation runs as the requester and its result appears on the
approval.

## Configuration

Every setting is a `GATEWAY_*` environment variable, documented in
[.env.example](.env.example) and defined in
[backend/app/core/config.py](backend/app/core/config.py).

With `GATEWAY_ENVIRONMENT=production` the gateway refuses to start if debug is
on, CORS is a wildcard, private-network MCP targets are allowed, the secrets
encryption key is missing, or rate limiting / workflow state would be held in
memory. Remote MCP URLs must then be `https`, and the API docs are off.

Observability:

- **OpenTelemetry**: set `GATEWAY_OTEL_ENABLED=true` and
  `GATEWAY_OTEL_EXPORTER_OTLP_ENDPOINT` (OTLP over HTTP). Metrics:
  `gateway.tool.executions`, `gateway.tool.duration`,
  `gateway.mcp.active_connections`, `gateway.approvals`, `gateway.llm.tokens`,
  `gateway.llm.cost`, plus HTTP server metrics.
- **Langfuse**: `pip install ".[langfuse]"` and set the standard `LANGFUSE_*`
  variables; agent model calls are then traced.

## Tests and checks

```
cd backend
pytest                       # needs no database, Redis, network or LLM
ruff check . && ruff format --check .
mypy

cd frontend
npm test
npm run build                # type-checks, then builds
```

The default suite uses SQLite, in-process and subprocess mock MCP servers built
with the MCP SDK, and a scripted chat model. To also run the suite against real
services, point it at **throwaway** instances (the database is wiped):

```
GATEWAY_TEST_DATABASE_URL=postgresql+asyncpg://user:pw@127.0.0.1:5432/gateway_test
GATEWAY_TEST_REDIS_URL=redis://127.0.0.1:6379/15
pytest tests/test_postgres.py
```

## Layout

```
backend/
  app/
    main.py, container.py    application factory, composition root
    core/                    settings, logging, security, RBAC, telemetry
    api/                     routes and dependencies
    services/                registry, client manager, discovery, executor,
                             authorization, approvals, workflows, SSRF guard, ...
    agents/                  LangGraph graphs, LLM boundary, checkpointer
    models/, repositories/, schemas/, database/, middleware/
  mcp_servers/weather/       the custom Weather MCP server
  alembic/                   migrations
  tests/                     tests and mock MCP servers
frontend/                    React dashboard, nginx config
docs/
docker-compose.yml
```

## Operating notes and limits

- **One gateway process.** MCP connections live in the process, so run a single
  instance (the image runs one worker). Scaling out is not implemented.
- **TLS** is not terminated by this stack. The dashboard is published on
  loopback; put a TLS-terminating proxy in front for anything else.
- **Dashboard sessions**: the access token is kept in memory and the refresh
  token in `sessionStorage` (per tab). An HttpOnly cookie would be stronger
  against script injection and is not implemented.
- **Tool results are not stored** in the execution history (they can hold
  whatever a tool read); history keeps arguments (redacted), status, error and
  duration.
- **No retention policy** for audit logs or execution history.
- `npx` / `uvx` servers download their packages on first connect and run them.
  Only Admins can register servers; pin package versions.
- Rotating `GATEWAY_SECRETS_ENCRYPTION_KEY` makes stored server credentials
  unreadable; re-enter them after a rotation.
