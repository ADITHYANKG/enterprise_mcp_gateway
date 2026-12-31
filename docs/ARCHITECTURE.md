# Architecture

This describes the gateway as built. Setup and usage are in the
[README](../README.md); registering specific servers is in
[MCP_SERVERS.md](MCP_SERVERS.md).

## 1. System overview

```mermaid
flowchart TD
    UI[React dashboard] -->|HTTPS + JWT| API[FastAPI API layer]
    Agent[LangGraph agent] --> EXEC
    API --> AUTH[Authentication + AuthorizationService]
    AUTH --> EXEC[ToolExecutor]
    API --> REG[Server registry]
    EXEC --> TOOLS[Tool / resource / prompt registry]
    EXEC --> MGR[MCP client manager]
    REG --> MGR
    MGR -->|stdio| S1[Filesystem MCP]
    MGR -->|stdio| S2[PostgreSQL MCP]
    MGR -->|Streamable HTTP| S3[GitHub MCP]
    MGR -->|stdio| S4[Weather MCP - custom]
    EXEC --> AUDIT[Audit + execution history]
    API & EXEC & REG --> DB[(PostgreSQL)]
    API & EXEC --> REDIS[(Redis: rate limits)]
```

Layering inside the backend, with dependencies pointing downward only:

| Layer | Package | Responsibility |
|---|---|---|
| API | `app/api/routes` | HTTP, request/response schemas, dependency wiring. No business logic. |
| Services | `app/services` | Business rules: registry, discovery, execution, authorization, audit. |
| Agents | `app/agents` | LangGraph graphs. Call services; never call MCP sessions directly. |
| Integrations | `app/services/mcp_client_manager.py` | The only code that touches the MCP SDK's client API. |
| Repositories | `app/repositories` | Reusable queries for users, permissions and MCP capabilities. |
| Models | `app/models`, `app/database` | SQLAlchemy 2.0 models, session factory. |
| Core | `app/core` | Settings, logging, security primitives, RBAC definitions, telemetry. |
| Composition | `app/container.py` | Builds the long-lived services once at start-up and owns their shutdown order. |

**The central invariant:** `ToolExecutor.execute()` is the only caller of the
client manager's `call_tool`. The REST API, the LangGraph agent and
the approval workflow all go through it, and it always authorizes first. This is
what makes "the LLM cannot bypass authorization" a structural property rather
than a convention.

Adding an MCP server is a data operation (a row in `mcp_servers`), not a code
change: nothing in the gateway knows the names of specific servers or tools.

## 2. MCP connection lifecycle

The SDK is **`mcp` 2.4.x**, used through its high-level `mcp.Client`. Its API
differs from the 1.x API most published examples use; every call was checked
against the installed package. Two consequences of protocol revision 2026-07-28
are handled explicitly:

- `ping` no longer exists there. The health probe sends a discovery request to
  servers on the new revision and `ping` to servers on older ones.
- List-changed events arrive over a `subscriptions/listen` stream rather than as
  pushed notifications. The supervisor follows that stream, and also handles the
  older notifications.

Each registered, enabled server gets one **supervisor task** that owns its
connection for its whole life:

```mermaid
stateDiagram-v2
    [*] --> DISCONNECTED
    DISCONNECTED --> CONNECTING: connect / auto-start
    CONNECTING --> CONNECTED: initialize OK
    CONNECTING --> BACKOFF: timeout / error
    CONNECTED --> BACKOFF: transport closed / ping failed
    BACKOFF --> CONNECTING: delay elapsed
    BACKOFF --> FAILED: retry budget exhausted
    FAILED --> CONNECTING: manual connect
    CONNECTED --> DISCONNECTED: disconnect / disable / delete
    BACKOFF --> DISCONNECTED: disconnect / disable / delete
```

1. **Validate** the stored config (transport-specific Pydantic model; stdio
   command allowlist; SSRF checks for remote URLs). Decrypt credentials in memory.
2. **Open the transport** (stdio parameters, or `streamable_http_client` with the
   gateway's SSRF-guarded HTTP client) inside the supervisor task, under
   `mcp_connect_timeout_seconds`.
3. **Initialize** the session and record the server's declared capabilities.
4. **Discover** tools, resources and prompts (section 3). State becomes `CONNECTED`;
   `last_connected_at` and `health_status` are persisted.
5. **Serve**: other tasks call the session concurrently (the protocol multiplexes
   requests by id). Each call has its own timeout.
6. **Health**: periodic probe. A failed probe or closed transport moves to `BACKOFF`.
7. **Reconnect** with exponential backoff and jitter, capped, with a retry budget.
   A server that exhausts it becomes `FAILED` and waits for a manual connect, so a
   permanently broken server does not retry forever. Failures that retrying
   cannot fix (a policy refusal, a missing executable) go straight to `FAILED`.
8. **Shutdown**: the supervisor is cancelled and exits its own context managers.

Design decisions:

- **One task owns enter and exit.** MCP transports are built on anyio cancel
  scopes, which must be exited by the task that entered them. Opening a session
  in one request handler and closing it in another corrupts cancellation. The
  supervisor pattern makes this impossible by construction and is also what
  prevents session leaks: a connection cannot outlive its task.
- **Failure isolation.** Supervisors are independent tasks; an exception or hang
  in one server's transport is contained in its task. Calls to a server that is
  not `CONNECTED` fail fast with a typed error instead of queueing.
- **Per-server concurrency limit** (semaphore) so one slow server cannot absorb
  all worker capacity.
- **Desired vs. observed state.** `enabled` (admin intent) is stored separately
  from `health_status` (what the manager observes).

## 3. Dynamic discovery

On every successful connect, on demand via a refresh endpoint, and when the
server announces a list change:

1. Call `list_tools` / `list_resources` / `list_resource_templates` /
   `list_prompts`, following pagination cursors, only for capabilities the server
   declared.
2. **Reconcile** against the database for that server:
   - new item: insert;
   - existing item: update description/schema, recompute `schema_hash`;
   - item no longer reported: set `is_available = false` (never delete).
3. Emit an audit event summarising added / changed / removed items.

Decisions:

- **Identity is `(server_id, name)`.** Two servers may expose tools with the same
  name. For LLM consumption each tool gets a namespaced alias
  (`<server_slug>__<tool_name>`), resolved back to `(server_id, name)` by the gateway.
- **Soft removal** keeps permissions and execution history intact if a tool
  disappears and later returns.
- **Admin `enabled` is separate from discovered `is_available`.** A tool is
  executable only when both are true, and refresh never re-enables something an
  admin disabled.
- **Default deny.** A newly discovered tool is visible to admins but not
  executable by other roles until granted.
- **Definitions are untrusted input.** Tool descriptions come from a third party
  and reach the LLM, so they are a prompt-injection vector. They are cleaned of
  control characters, length-capped, stored as data, and a change to a tool's
  description or schema after discovery is recorded (`definition_changed_at`,
  audit event) rather than silently trusted.
- **Approval by default for destructive tools.** A newly discovered tool whose
  annotations say it is destructive, or whose name suggests it (`delete_*`,
  `drop_*`, `remove_*`, ...), starts with `requires_approval` on. A server's
  "read-only" hint never switches that off. An admin sets the real policy, and
  a refresh never changes what the admin set.
- **Resources and prompts are first-class**, with their own tables and
  permissions, not modelled as tools.

## 4. Authentication and authorization

**Authentication.** Argon2id password hashes. Short-lived JWT access tokens
(15 min default) carrying only `sub`, `jti`, `exp` and token type; roles are
loaded from the database per request so a role change or deactivation takes
effect immediately rather than at token expiry. Refresh tokens are opaque random
values stored hashed, rotated on every use; reuse of a rotated token revokes the
whole token family.

**Authorization.** One service, `AuthorizationService`, returns an allow / deny
decision with a reason, plus whether approval is required. Evaluation order for
executing a tool:

1. User is active.
2. Role holds `tools:execute`.
3. Server is enabled.
4. Tool is enabled and still offered by its server.
5. An explicit user-level **deny** on the tool refuses, for every role
   including Admin.
6. Anyone without the all-servers permission (that is, non-Admins) needs a
   server-level grant **and** a tool-level allow.
7. If the tool requires approval, the decision says so.

Roles: **Admin** (everything), **Developer** (execute granted tools, operate
servers they hold a `manage` grant on, run the agent), **Viewer** (read-only).
Roles map to permissions through a join table that is synchronised from
`app/core/rbac.py` at start-up. The first Admin is created from configuration
while the users table is empty; self-registration only ever creates Viewers.

Enforcement points:

- Route dependencies enforce coarse permissions (who may call the endpoint).
- `ToolExecutor` enforces the full decision on **every** execution, including
  those triggered by the agent or by an approval being granted.
- The agent is only shown tools the current user may use (so it does not plan
  with forbidden tools), but that filter is a usability measure. The executor
  check is the security control.
- The acting user's identity comes from the authenticated request context held
  server-side in workflow state. It is never taken from LLM output.

## 5. Human-in-the-loop approval and the agent

Two LangGraph graphs share a database-backed checkpointer
(`langgraph-checkpoint-postgres`):

- the **approval graph**, for a direct API call to a tool that requires
  approval: request, `interrupt()`, then execute or stop;
- the **agent graph**: model, tool dispatch, and an approval gate that
  `interrupt()`s once per sensitive tool call.

An approver's decision is committed to `approval_requests` first; the graph is
then resumed with `Command(resume=...)`. The resumed node reads the decision
from the database, not from the resume value.

- **Bound to the exact operation.** The request stores a SHA-256 digest over the
  canonical JSON of `(tool_id, schema_hash, arguments, requester_id)`. On resume
  the digest is recomputed from the checkpointed state and must match. Changed
  arguments, or a tool whose definition changed in the meantime, invalidate the
  approval.
- **Approval does not grant permission.** After approval the executor re-runs
  the full authorization check for the *requester*. Approval only satisfies the
  "requires approval" condition.
- **Who may approve.** Requires the `approvals:decide` permission, and the
  approver must not be the requester.
- **Single-use and expiring.** A request transitions `pending -> approved |
  rejected | expired` exactly once, and `approved -> executing` exactly once
  (both enforced with conditional updates, so concurrent attempts have one
  winner). A background sweep expires overdue requests.
- **Survives restarts.** A paused workflow lives in PostgreSQL and is resumed by
  whichever process handles the decision.

Agent-specific rules: the model is offered only tools the user can currently
execute; tool output is returned to it inside a delimited, escaped
`<tool_result trust="untrusted">` block with a system prompt telling it to treat
that as data; side-effecting calls run one at a time in order; a step limit
bounds each run. None of that is the security control. The control is that every
call the model asks for goes through `ToolExecutor` as the requesting user.

## 6. Data model

```mermaid
erDiagram
    roles ||--o{ users : has
    roles }o--o{ permissions : role_permissions
    users ||--o{ refresh_tokens : owns
    users ||--o{ user_server_permissions : granted
    users ||--o{ user_tool_permissions : granted
    mcp_servers ||--o{ user_server_permissions : scoped
    mcp_servers ||--o{ mcp_tools : exposes
    mcp_servers ||--o{ mcp_resources : exposes
    mcp_servers ||--o{ mcp_prompts : exposes
    mcp_tools ||--o{ user_tool_permissions : scoped
    mcp_tools ||--o{ tool_executions : ran
    users ||--o{ tool_executions : requested
    tool_executions |o--o| approval_requests : gated_by
    users ||--o{ approval_requests : requested_or_decided
    workflow_states ||--o| approval_requests : paused_on
    users ||--o{ audit_logs : actor
```

| Table | Key columns | Notes |
|---|---|---|
| `users` | id, email (unique), password_hash, role_id, is_active | One role per user. |
| `roles` / `permissions` / `role_permissions` | name (unique) | Synchronised from code at start-up. |
| `refresh_tokens` | user_id, token_hash, family_id, expires_at, revoked_at | Added to the requested list to support rotation and revocation. |
| `mcp_servers` | id, name (unique), slug, description, transport, config (JSONB), auth_config_encrypted, enabled, health_status, created_at, last_connected_at | Credentials encrypted at rest and write-only through the API. |
| `mcp_tools` | server_id, name, description, input_schema (JSONB), schema_hash, enabled, is_available, requires_approval | Unique `(server_id, name)`. |
| `mcp_resources`, `mcp_prompts` | server_id, uri / name, metadata | Added so resources and prompts are separate capabilities. |
| `user_server_permissions` | user_id, server_id, access_level | Unique `(user_id, server_id)`. |
| `user_tool_permissions` | user_id, tool_id, effect (allow/deny) | Unique `(user_id, tool_id)`. |
| `tool_executions` | user_id, tool_id, server_id, arguments (redacted), status, duration_ms, error, started_at | Indexed on `(user_id, started_at)`, `(server_id, started_at)`, `status`. |
| `approval_requests` | requester_id, tool_id, arguments, operation_digest, status, decided_by, decided_at, expires_at, workflow_thread_id | |
| `audit_logs` | actor_id, action, resource_type, resource_id, outcome, metadata, request_id, created_at | Append-only; the application has no update or delete path. |
| `workflow_states` | thread_id (unique), user_id, kind, status, current_step | Business-level index of workflows. LangGraph's checkpointer keeps the graph state itself in its own tables. |
| `llm_usage` | user_id, workflow_thread_id, model, input_tokens, output_tokens, estimated_cost_usd | Added for token and cost metrics. |

UUID primary keys throughout; `created_at` / `updated_at` on mutable tables;
foreign keys with explicit `ON DELETE` behaviour (history rows use `SET NULL`
and keep denormalised names, so they outlive the user, tool or server).

Tool results are not kept in `tool_executions`: they can be large and can hold
whatever the tool read. History records who ran what, with which (redacted)
arguments, the outcome, error and duration. The result of an approved operation
is kept on its `approval_requests` row, because the requester collects it later.

## 7. Security controls

| Threat | Control |
|---|---|
| Arbitrary command execution via stdio server registration | Admin-only; exact-match executable allowlist; argument list, never a shell string; no control characters in arguments; variables that alter code loading (`PATH`, `LD_PRELOAD`, `NODE_OPTIONS`, ...) refused; child gets a minimal environment, not the gateway's |
| SSRF via remote MCP URL | http/https only (https only in production); no credentials or fragments in URLs; names resolved and loopback / private / link-local / metadata / multicast addresses refused at registration and again at every connect; the socket connects to the address that was checked (DNS-rebinding safe); no redirects; proxy environment ignored |
| Secret exposure | `SecretStr` settings; server credentials encrypted at rest (Fernet) and write-only through the API; redaction of sensitive keys in logs, execution history and audit details; validation errors never echo input; secrets never placed in LLM context |
| Prompt injection (tool descriptions, tool results) | Definitions and results treated as data and delimited; authorization independent of model output; approval for destructive tools; definition-change tracking |
| LLM bypassing authorization | Single execution choke point; identity from server-side state |
| SQL injection | SQLAlchemy bound parameters only; `LIKE` wildcards escaped in search |
| Abuse / resource exhaustion | Rate limits per client address (credential endpoints), per user (API, executions); request body cap; JSON Schema validation without remote `$ref` fetching; execution and connect timeouts; per-server concurrency limits; result size cap |
| Token theft | Short access-token TTL; pinned algorithm and issuer; refresh rotation with reuse detection; roles re-read on every request |
| Approval abuse | Approver permission required; no self-approval by default; digest binding; single use; expiry; requester re-authorized at execution |

Also in place: required secrets with no defaults, production start-up checks,
suppression of HTTP-client URL logging, request IDs with log-injection-safe
validation, query strings excluded from access logs, API docs disabled in
production, a non-root read-only container, and an API that is reachable only
through the dashboard's reverse proxy.

## 8. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| MCP SDK 2.x is a recent major version with a changed client API | Code written from 1.x examples will not work | Every call verified against the installed package; all client use confined to one module; version range pinned |
| MCP sessions are process-local (stdio subprocesses especially) | Running several API workers would create duplicate connections and inconsistent state | **The gateway runs as one process.** Scaling out needs a dedicated connection-owning process or a lease; not built |
| anyio cancel scopes across tasks | Leaked sessions, corrupted cancellation | Supervisor-task ownership (section 2) |
| Windows event loop: subprocess support needs the Proactor loop, which psycopg's async mode cannot run on | Native Windows could not run stdio servers and the async checkpointer in one process | On Windows the synchronous PostgreSQL saver is driven from worker threads (`ThreadedPostgresSaver`); elsewhere the async saver is used. Both are covered by the PostgreSQL test suite and the container smoke test respectively |
| Tool definition changes after grant ("rug pull") | Granted tool silently changes behaviour | `schema_hash` tracking, audit event, approval digest includes the hash |
| Hung or slow MCP server | Stuck requests, worker exhaustion | Per-call timeouts, per-server semaphores, fail-fast when not connected |
| Third-party server availability (GitHub, npm-distributed servers) | Flaky tests, blocked development | All automated tests use in-repo mock MCP servers; real servers only in opt-in integration tests |
| Redis outage | Rate limiting unavailable | Fail closed for logins and tool execution, fail open for other authenticated requests; readiness reports it |
| Audit and history growth | Storage and query cost | Time-based indexes. No retention or partitioning policy is implemented |
| Packages fetched by `npx` / `uvx` at connect time | A registered server runs whatever version the registry serves | Admin-only registration and the allowlist bound who can do this; pin versions in the server's arguments |

## 9. Deviations from the suggested structure

- **`backend/tests/` instead of `backend/app/tests/`**: tests and their fixtures
  (mock MCP servers) stay out of the installable application package and the
  production image.
- **`pyproject.toml` plus `requirements.lock`** instead of `requirements.txt`:
  one place for dependencies and tool configuration (ruff, mypy, pytest), with a
  pinned lock file for reproducible installs.
- **Extra tables** `refresh_tokens`, `role_permissions`, `mcp_resources`,
  `mcp_prompts`, for the reasons given in section 6.
- **Two PostgreSQL drivers**: asyncpg for the application, psycopg for the
  LangGraph checkpointer, which requires it.
