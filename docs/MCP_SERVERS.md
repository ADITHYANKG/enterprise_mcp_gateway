# Registering MCP servers

Servers are data, not code: an Admin registers one through the dashboard
(**MCP Servers → Register**) or `POST /api/v1/servers`, and the gateway
discovers whatever tools, resources and prompts it offers.

Every request body below has the same shape:

| Field | Meaning |
|---|---|
| `name` | Unique display name. |
| `transport` | `stdio` (the gateway starts a local process) or `streamable_http` (the gateway calls a URL). |
| `config` | Non-secret settings: `command` / `args` / `cwd`, or `url`. Visible to operators. |
| `auth_config` | Secrets: `env` for stdio, `headers` for HTTP. Encrypted at rest and never returned by the API. Needs `GATEWAY_SECRETS_ENCRYPTION_KEY`. |

**Put credentials in `auth_config`, never in `args` or the URL.** `config` is
stored in clear text and shown to anyone who can operate the server.

After registering, **Connect**. New tools are usable by Admins straight away;
everyone else needs a server grant and a tool grant (User Management).

Stdio commands must be on `GATEWAY_MCP_STDIO_ALLOWED_COMMANDS` (default
`npx`, `uvx`, `python`, `node`). The first connect of an `npx` / `uvx` server
downloads its package, so it can take a minute; pin a version in `args` for
anything you depend on.

## Weather (bundled, custom)

Source: [backend/mcp_servers/weather/server.py](../backend/mcp_servers/weather/server.py).
Uses Open-Meteo; needs outbound internet and no API key.

```json
{
  "name": "weather",
  "transport": "stdio",
  "config": { "command": "python", "args": ["-m", "mcp_servers.weather"] }
}
```

Tools: `find_location`, `get_current_weather`, `get_forecast`. Resource:
`weather://codes`. Prompt: `weather_briefing`.

When the gateway runs on the host rather than in Docker, start it from
`backend/` (or add `"cwd": "<path to backend>"`) so the module can be found.

## Filesystem

The reference server from the Model Context Protocol project.

```json
{
  "name": "filesystem",
  "transport": "stdio",
  "config": {
    "command": "npx",
    "args": ["-y", "@modelcontextprotocol/server-filesystem", "/data"]
  }
}
```

The last argument is the only directory the server will touch. In the Docker
stack `/data` is a dedicated volume. `write_file`, `edit_file` and `move_file`
are discovered as destructive and require approval by default.

## PostgreSQL

[Postgres MCP](https://github.com/crystaldba/postgres-mcp), which reads its
connection string from the environment, so the password stays in `auth_config`.

```json
{
  "name": "postgres",
  "transport": "stdio",
  "config": { "command": "uvx", "args": ["postgres-mcp", "--access-mode=restricted"] },
  "auth_config": {
    "env": { "DATABASE_URI": "postgresql://readonly_user:PASSWORD@db-host:5432/dbname" }
  }
}
```

- Connect it with a **least-privilege database role**, ideally read-only. The
  gateway controls who may call the tool, not what the SQL does.
- `--access-mode=restricted` makes the server itself refuse writes.
- If you run it unrestricted, turn on **Requires approval** for `execute_sql`
  in the Tool Explorer: its name gives the gateway no reason to default to it.

## GitHub

GitHub's hosted MCP server, over Streamable HTTP, authenticated with a personal
access token.

```json
{
  "name": "github",
  "transport": "streamable_http",
  "config": { "url": "https://api.githubcopilot.com/mcp/" },
  "auth_config": { "headers": { "Authorization": "Bearer <your token>" } }
}
```

Give the token the narrowest scopes that cover what you need, and review which
discovered tools should require approval (creating, merging, deleting).

This configuration has not been exercised against GitHub in this project's
verification, which had no GitHub credentials. The Streamable HTTP transport
itself is covered by the test suite against a local server.

## Any other server

- **Remote URLs** must be `https` in production and must resolve to public
  addresses. To reach a server on a private network in development, set
  `GATEWAY_MCP_ALLOW_PRIVATE_NETWORK_TARGETS=true` (refused in production).
- **Docker networking**: from inside the stack, the host machine is
  `host.docker.internal`, which is a private address and so needs the setting
  above.
- A server that fails to start shows its last error on the server card. Output
  the process writes to stderr goes to the gateway's log.
