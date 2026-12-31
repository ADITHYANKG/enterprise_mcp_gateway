import asyncio
import uuid
from typing import Any

import httpx
import pytest
from conftest import API, Harness, UserFactory, grant
from mock_servers import build_mock_server
from sqlalchemy import select

from app.container import Container
from app.models import AuditLog, McpServer, McpTool

STDIO = {"name": "mock", "transport": "stdio", "config": {"command": "python", "args": ["-m", "x"]}}


async def create(client: httpx.AsyncClient, headers: dict[str, str], **body: Any) -> httpx.Response:
    return await client.post(f"{API}/servers", json=STDIO | body, headers=headers)


async def test_register_list_get(client: httpx.AsyncClient, admin: dict[str, str]) -> None:
    created = await create(client, admin, description="A mock server")
    assert created.status_code == 201
    server = created.json()
    assert server["slug"] == "mock"
    assert server["health_status"] == "disconnected"
    assert server["enabled"] is True
    assert server["last_connected_at"] is None
    assert server["config"] == {"command": "python", "args": ["-m", "x"]}

    listing = (await client.get(f"{API}/servers", headers=admin)).json()
    assert [s["id"] for s in listing] == [server["id"]]
    fetched = await client.get(f"{API}/servers/{server['id']}", headers=admin)
    assert fetched.json()["name"] == "mock"


async def test_only_admins_register_update_and_remove(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    server = (await create(client, admin)).json()
    for role in ("developer", "viewer"):
        headers, _ = await make_user(role)
        assert (await create(client, headers, name=f"by-{role}")).status_code == 403
        assert (
            await client.patch(
                f"{API}/servers/{server['id']}", json={"description": "x"}, headers=headers
            )
        ).status_code == 403
        assert (
            await client.delete(f"{API}/servers/{server['id']}", headers=headers)
        ).status_code == 403
        # Readers see the server but not how it is launched.
        seen = (await client.get(f"{API}/servers/{server['id']}", headers=headers)).json()
        assert seen["config"] is None and seen["auth_config_keys"] is None
        assert seen["can_operate"] is False


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"config": {"command": "bash", "args": ["-c", "id"]}}, "not in the allowed command list"),
        ({"config": {"command": "/usr/bin/python"}}, "not in the allowed command list"),
        ({"config": {"command": "python; rm -rf /"}}, "not in the allowed command list"),
        ({"config": {"command": "python", "args": ["a\nb"]}}, "control characters"),
        ({"config": {"command": "python", "shell": True}}, "Invalid server configuration"),
        ({"config": {}}, "Invalid server configuration"),
        ({"auth_config": {"env": {"LD_PRELOAD": "/tmp/x.so"}}}, "Invalid auth configuration"),
        ({"auth_config": {"env": {"PATH": "/tmp"}}}, "Invalid auth configuration"),
        ({"auth_config": {"headers": {"X": "y"}}}, "do not apply to a stdio server"),
        (
            {"transport": "streamable_http", "config": {"url": "ftp://example.com/mcp"}},
            "http or https",
        ),
        (
            {"transport": "streamable_http", "config": {"url": "https://u:p@93.184.216.34/mcp"}},
            "must not contain credentials",
        ),
        (
            {"transport": "streamable_http", "config": {"url": "http://127.0.0.1:8000/mcp"}},
            "non-public address",
        ),
        (
            {
                "transport": "streamable_http",
                "config": {"url": "http://169.254.169.254/latest/meta-data"},
            },
            "non-public address",
        ),
        (
            {"transport": "streamable_http", "config": {"url": "http://10.0.0.5/mcp"}},
            "non-public address",
        ),
        (
            {"transport": "streamable_http", "config": {"url": "http://[::1]/mcp"}},
            "non-public address",
        ),
        (
            {"transport": "streamable_http", "config": {"url": "http://[::ffff:10.0.0.1]/mcp"}},
            "non-public address",
        ),
        (
            {
                "transport": "streamable_http",
                "config": {"url": "https://93.184.216.34/mcp"},
                "auth_config": {"headers": {"X-Api-Key": "a\r\nHost: evil"}},
            },
            "Invalid auth configuration",
        ),
    ],
)
async def test_dangerous_configurations_are_rejected(
    client: httpx.AsyncClient, admin: dict[str, str], body: dict[str, Any], fragment: str
) -> None:
    response = await create(client, admin, **body)
    assert response.status_code == 422, response.text
    assert fragment in response.json()["error"]["message"]
    assert (await client.get(f"{API}/servers", headers=admin)).json() == []


async def test_validation_errors_never_echo_secret_values(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    response = await create(
        client, admin, auth_config={"env": {"API_KEY": "sk-live-123", "bad name": "sk-other-456"}}
    )
    assert response.status_code == 422
    assert "sk-live-123" not in response.text and "sk-other-456" not in response.text


async def test_remote_server_registration_with_public_address(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    response = await create(
        client,
        admin,
        name="remote",
        transport="streamable_http",
        config={"url": "https://93.184.216.34/mcp"},
        auth_config={"headers": {"Authorization": "Bearer ghp_secret"}},
    )
    assert response.status_code == 201, response.text
    assert response.json()["config"] == {"url": "https://93.184.216.34/mcp"}


async def test_credentials_are_encrypted_write_only_and_absent_from_audit(
    client: httpx.AsyncClient, admin: dict[str, str], container: Container
) -> None:
    secret = "ghp_supersecret_token_value"
    created = await create(client, admin, auth_config={"env": {"GITHUB_TOKEN": secret}})
    assert created.status_code == 201
    server = created.json()
    assert secret not in created.text
    assert server["auth_config_keys"] == {"env": ["GITHUB_TOKEN"], "headers": []}

    for path in ("/servers", f"/servers/{server['id']}"):
        assert secret not in (await client.get(f"{API}{path}", headers=admin)).text

    async with container.db.session() as session:
        row = await session.get(McpServer, uuid.UUID(server["id"]))
        audit = (await session.execute(select(AuditLog))).scalars().all()
    assert row is not None and row.auth_config_encrypted
    assert secret not in row.auth_config_encrypted
    assert container.secret_box.decrypt(row.auth_config_encrypted)["env"]["GITHUB_TOKEN"] == secret
    assert secret not in str([a.details for a in audit])

    # The decrypted secret reaches the connection spec (and so the child process).
    assert container.runtime.build_spec(row).env == {"GITHUB_TOKEN": secret}
    assert secret not in repr(container.runtime.build_spec(row))


async def test_update_keeps_or_clears_credentials_explicitly(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    server = (await create(client, admin, auth_config={"env": {"TOKEN": "abc"}})).json()
    url = f"{API}/servers/{server['id']}"

    renamed = await client.patch(url, json={"name": "renamed", "description": "d"}, headers=admin)
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "renamed"
    assert renamed.json()["slug"] == "mock"  # stable: tool aliases must not move
    assert renamed.json()["auth_config_keys"]["env"] == ["TOKEN"]  # untouched

    cleared = await client.patch(url, json={"auth_config": {}}, headers=admin)
    assert cleared.json()["auth_config_keys"] == {"env": [], "headers": []}

    bad = await client.patch(url, json={"config": {"command": "bash"}}, headers=admin)
    assert bad.status_code == 422
    assert (await client.patch(url, json={}, headers=admin)).status_code == 422
    assert (await create(client, admin, name="other")).status_code == 201
    assert (await client.patch(url, json={"name": "other"}, headers=admin)).status_code == 409


async def test_duplicate_names_conflict_and_slugs_stay_unique(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    assert (await create(client, admin, name="My Server")).json()["slug"] == "my_server"
    assert (await create(client, admin, name="my server")).status_code == 409
    assert (await create(client, admin, name="My-Server")).json()["slug"] == "my_server_2"


async def test_connect_discover_health_disconnect(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    assert mock_server["health_status"] == "connected"
    assert mock_server["last_connected_at"] is not None
    assert mock_server["last_error"] is None

    health = (await client.get(f"{API}/servers/{mock_server['id']}/health", headers=admin)).json()
    assert health["healthy"] is True and health["latency_ms"] is not None
    assert health["server_name"] == "mock" and health["server_version"] == "1.0.0"

    listed = (await client.get(f"{API}/servers", headers=admin)).json()[0]
    assert listed["tool_count"] == 5

    disconnected = await client.post(f"{API}/servers/{mock_server['id']}/disconnect", headers=admin)
    assert disconnected.json()["health_status"] == "disconnected"
    health = (await client.get(f"{API}/servers/{mock_server['id']}/health", headers=admin)).json()
    assert health["healthy"] is False and health["status"] == "disconnected"


async def test_disable_disconnects_and_blocks_connect(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    url = f"{API}/servers/{mock_server['id']}"
    disabled = await client.post(f"{url}/disable", headers=admin)
    assert disabled.json()["enabled"] is False
    assert disabled.json()["health_status"] == "disconnected"
    assert (await client.post(f"{url}/connect", headers=admin)).status_code == 409

    assert (await client.post(f"{url}/enable", headers=admin)).json()["enabled"] is True
    reconnected = await client.post(f"{url}/connect", headers=admin)
    assert reconnected.json()["health_status"] == "connected"


async def test_remove_disconnects_and_cascades(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    container: Container,
) -> None:
    assert (
        await client.delete(f"{API}/servers/{mock_server['id']}", headers=admin)
    ).status_code == 204
    assert (
        await client.get(f"{API}/servers/{mock_server['id']}", headers=admin)
    ).status_code == 404
    assert not container.manager.is_managed(uuid.UUID(mock_server["id"]))
    assert container.manager.active_connection_count() == 0
    async with container.db.session() as session:
        assert (await session.execute(select(McpTool))).scalars().all() == []


async def test_a_failing_server_does_not_affect_others(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
) -> None:
    broken = (await create(client, admin, name="broken")).json()  # no such mock: connect fails
    result = await client.post(f"{API}/servers/{broken['id']}/connect", headers=admin)
    assert result.status_code == 200
    assert result.json()["health_status"] in ("backoff", "failed")
    assert "no mock server named broken" in result.json()["last_error"]

    # The healthy server is untouched and still serves calls.
    healthy = (await client.get(f"{API}/servers/{mock_server['id']}/health", headers=admin)).json()
    assert healthy["healthy"] is True
    tools = (await client.get(f"{API}/tools", headers=admin)).json()["items"]
    add = next(t for t in tools if t["name"] == "add")
    run = await client.post(
        f"{API}/tools/{add['id']}/execute", json={"arguments": {"a": 1, "b": 2}}, headers=admin
    )
    assert run.json()["result"]["status"] == "success"


async def test_automatic_reconnect_after_transient_failure(
    client: httpx.AsyncClient, admin: dict[str, str], harness: Harness, container: Container
) -> None:
    harness.servers["flaky"] = build_mock_server("flaky")
    harness.connect_failures["flaky"] = 1
    server = (await create(client, admin, name="flaky")).json()
    first = await client.post(f"{API}/servers/{server['id']}/connect", headers=admin)
    assert first.json()["health_status"] == "backoff"

    for _ in range(100):
        if container.manager.state(uuid.UUID(server["id"])).status == "connected":
            break
        await asyncio.sleep(0.05)
    after = (await client.get(f"{API}/servers/{server['id']}", headers=admin)).json()
    assert after["health_status"] == "connected" and after["last_error"] is None


async def test_reconnect_gives_up_then_manual_connect_recovers(
    client: httpx.AsyncClient, admin: dict[str, str], harness: Harness, container: Container
) -> None:
    harness.servers["down"] = build_mock_server("down")
    harness.connect_failures["down"] = 1000
    server = (await create(client, admin, name="down")).json()
    await client.post(f"{API}/servers/{server['id']}/connect", headers=admin)
    for _ in range(200):
        if container.manager.state(uuid.UUID(server["id"])).status == "failed":
            break
        await asyncio.sleep(0.05)
    state = container.manager.state(uuid.UUID(server["id"]))
    assert state.status == "failed"  # retry budget (2 in tests) exhausted; no retry storm
    assert state.attempts == 3

    harness.connect_failures["down"] = 0
    recovered = await client.post(f"{API}/servers/{server['id']}/connect", headers=admin)
    assert recovered.json()["health_status"] == "connected"


async def test_enabled_servers_reconnect_when_the_gateway_restarts(
    settings: Any, harness: Harness
) -> None:
    from app.main import create_app

    app = create_app(settings, harness.overrides())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            from conftest import ADMIN_EMAIL, ADMIN_PASSWORD, login

            headers = await login(c, ADMIN_EMAIL, ADMIN_PASSWORD)
            server = (await create(c, headers)).json()
            await c.post(f"{API}/servers/{server['id']}/connect", headers=headers)
            await create(c, headers, name="off", enabled=False)

    restarted = create_app(settings, harness.overrides())
    async with restarted.router.lifespan_context(restarted):
        manager = restarted.state.container.manager
        state = await manager.wait_until_settled(uuid.UUID(server["id"]), 5)
        assert state.status == "connected"
        assert manager.active_connection_count() == 1  # the disabled one stays down
        async with restarted.state.container.db.session() as session:
            tools = (await session.execute(select(McpTool))).scalars().all()
        assert len(tools) == 5 and all(t.is_available for t in tools)
    # Shutdown closed every session.
    assert manager.active_connection_count() == 0


async def test_server_level_manage_grant_allows_operating_one_server_only(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
) -> None:
    other = (await create(client, admin, name="other")).json()
    dev_headers, dev = await make_user("developer")
    url = f"{API}/servers/{mock_server['id']}"
    assert (await client.post(f"{url}/refresh", headers=dev_headers)).status_code == 403

    await grant(client, admin, dev["id"], mock_server["id"], access_level="use")
    assert (await client.post(f"{url}/refresh", headers=dev_headers)).status_code == 403

    await grant(client, admin, dev["id"], mock_server["id"], access_level="manage")
    assert (await client.post(f"{url}/refresh", headers=dev_headers)).status_code == 200
    assert (await client.post(f"{url}/disconnect", headers=dev_headers)).status_code == 200
    assert (await client.post(f"{url}/connect", headers=dev_headers)).status_code == 200
    seen = (await client.get(url, headers=dev_headers)).json()
    assert seen["can_operate"] is True and seen["config"] is not None

    # Operating is not reconfiguring, and the grant is scoped to one server.
    assert (
        await client.patch(url, json={"description": "x"}, headers=dev_headers)
    ).status_code == 403
    assert (await client.delete(url, headers=dev_headers)).status_code == 403
    assert (
        await client.post(f"{API}/servers/{other['id']}/connect", headers=dev_headers)
    ).status_code == 403

    # A viewer cannot operate even with a manage grant: the role lacks the permission.
    viewer_headers, viewer = await make_user("viewer")
    await grant(client, admin, viewer["id"], mock_server["id"], access_level="manage")
    assert (await client.post(f"{url}/refresh", headers=viewer_headers)).status_code == 403
