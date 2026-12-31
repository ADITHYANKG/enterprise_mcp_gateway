"""The client manager against real transports and misbehaving servers."""

import asyncio
import os
import socket
import subprocess
import sys
import textwrap
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import API, Harness, make_settings, tool_named
from mcp.server.mcpserver import Context, MCPServer

from app.core.errors import UpstreamError, UpstreamTimeout
from app.models import HealthStatus
from app.services.mcp_client_manager import ConnectionSpec, ConnectionState, McpClientManager

MOCK_SERVER = str(Path(__file__).parent / "mock_servers.py")


class Events:
    def __init__(self) -> None:
        self.statuses: list[HealthStatus] = []
        self.connected = 0
        self.changed = 0

    async def on_state_change(self, server_id: uuid.UUID, state: ConnectionState) -> None:
        if not self.statuses or self.statuses[-1] != state.status:
            self.statuses.append(state.status)

    async def on_connected(self, server_id: uuid.UUID) -> None:
        self.connected += 1

    async def on_capabilities_changed(self, server_id: uuid.UUID) -> None:
        self.changed += 1


@pytest.fixture
async def manager() -> AsyncIterator[McpClientManager]:
    settings = make_settings("sqlite+aiosqlite:///:memory:")
    m = McpClientManager(settings, events=Events())
    yield m
    await m.shutdown()


def stdio_spec(name: str, *args: str, env: dict[str, str] | None = None) -> ConnectionSpec:
    return ConnectionSpec(
        server_id=uuid.uuid4(),
        name=name,
        transport="stdio",
        command=sys.executable,
        args=args,
        env=env or {},
    )


async def wait_for(predicate: Any, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.02)


async def test_real_stdio_server_round_trip(manager: McpClientManager) -> None:
    spec = stdio_spec("stdio-mock", MOCK_SERVER)
    await manager.start(spec)
    state = await manager.wait_until_settled(spec.server_id, 20)
    assert state.status == HealthStatus.CONNECTED, state.last_error
    assert state.supports_tools and state.supports_resources and state.supports_prompts
    assert state.server_name == "mock"

    tools = await manager.list_tools(spec.server_id, timeout=10)
    assert {t.name for t in tools} == {"echo", "add", "slow", "fail", "delete_record"}
    result = await manager.call_tool(spec.server_id, "add", {"a": 20, "b": 22}, timeout=10)
    assert result.content[0].text == "42"  # type: ignore[union-attr]
    await manager.ping(spec.server_id)

    with pytest.raises(UpstreamTimeout):
        await manager.call_tool(spec.server_id, "slow", {"seconds": 5}, timeout=0.3)
    # A timed-out call does not poison the connection.
    again = await manager.call_tool(spec.server_id, "echo", {"message": "still here"}, timeout=10)
    assert again.content[0].text == "still here"  # type: ignore[union-attr]


async def test_shutdown_leaves_no_tasks_or_processes(manager: McpClientManager) -> None:
    before = asyncio.all_tasks()
    specs = [stdio_spec(f"s{i}", MOCK_SERVER) for i in range(3)]
    for spec in specs:
        await manager.start(spec)
    for spec in specs:
        assert (
            await manager.wait_until_settled(spec.server_id, 20)
        ).status == HealthStatus.CONNECTED
    assert manager.active_connection_count() == 3

    await manager.stop(specs[0].server_id)
    assert manager.active_connection_count() == 2
    assert manager.state(specs[0].server_id).status == HealthStatus.DISCONNECTED
    with pytest.raises(Exception, match="not connected"):
        await manager.call_tool(specs[0].server_id, "echo", {"message": "x"}, timeout=5)

    await manager.shutdown()
    assert manager.active_connection_count() == 0
    await asyncio.sleep(0.1)
    leaked = [t for t in asyncio.all_tasks() - before if not t.done()]
    assert leaked == [], [t.get_name() for t in leaked]


async def test_child_process_does_not_inherit_gateway_secrets(
    manager: McpClientManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "env_server.py"
    script.write_text(
        textwrap.dedent(
            """
            import os
            from mcp.server.mcpserver import MCPServer

            server = MCPServer("env", log_level="ERROR")

            @server.tool()
            def env_names() -> list[str]:
                return sorted(os.environ)

            @server.tool()
            def env_value(name: str) -> str:
                return os.environ.get(name, "")

            server.run("stdio")
            """
        )
    )
    monkeypatch.setenv("GATEWAY_JWT_SECRET_KEY", "gateway-secret-that-must-not-leak")
    monkeypatch.setenv("GATEWAY_DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "also-not-for-children")
    spec = stdio_spec("env", str(script), env={"SERVER_TOKEN": "for-this-server-only"})
    await manager.start(spec)
    assert (await manager.wait_until_settled(spec.server_id, 20)).status == HealthStatus.CONNECTED

    result = await manager.call_tool(spec.server_id, "env_names", {}, timeout=10)
    names = set(result.structured_content["result"])  # type: ignore[index]
    assert "SERVER_TOKEN" in names
    assert not {"GATEWAY_JWT_SECRET_KEY", "GATEWAY_DATABASE_URL", "AWS_SECRET_ACCESS_KEY"} & names
    value = await manager.call_tool(
        spec.server_id, "env_value", {"name": "SERVER_TOKEN"}, timeout=10
    )
    assert value.content[0].text == "for-this-server-only"  # type: ignore[union-attr]
    # ConnectionSpec never prints its secrets.
    assert "for-this-server-only" not in repr(spec)


async def test_crashing_process_backs_off_then_fails_without_affecting_others(
    manager: McpClientManager,
) -> None:
    good = stdio_spec("good", MOCK_SERVER)
    bad = stdio_spec("bad", "-c", "import sys; sys.exit(3)")
    await manager.start(good)
    await manager.start(bad)
    assert (await manager.wait_until_settled(good.server_id, 20)).status == HealthStatus.CONNECTED

    await wait_for(lambda: manager.state(bad.server_id).status == HealthStatus.FAILED, 30)
    state = manager.state(bad.server_id)
    assert state.last_error and state.attempts == 3  # 1 try + mcp_reconnect_max_attempts retries
    events: Events = manager._events  # type: ignore[assignment]
    assert HealthStatus.BACKOFF in events.statuses

    with pytest.raises(UpstreamError, match="not connected"):
        await manager.call_tool(bad.server_id, "echo", {"message": "x"}, timeout=5)
    ok = await manager.call_tool(good.server_id, "echo", {"message": "fine"}, timeout=10)
    assert ok.content[0].text == "fine"  # type: ignore[union-attr]


async def test_missing_executable_fails_permanently_without_retrying(
    manager: McpClientManager,
) -> None:
    spec = ConnectionSpec(
        server_id=uuid.uuid4(),
        name="ghost",
        transport="stdio",
        command="definitely-not-a-real-program-xyz",
    )
    await manager.start(spec)
    state = await manager.wait_until_settled(spec.server_id, 20)
    assert state.status == HealthStatus.FAILED and state.attempts == 1


async def test_killed_process_is_detected_and_reconnected(
    manager: McpClientManager, tmp_path: Path
) -> None:
    """The server process dies mid-session; the supervisor notices and reconnects."""
    marker = tmp_path / "pid"
    script = tmp_path / "pid_server.py"
    script.write_text(
        textwrap.dedent(
            """
            import os
            from mcp.server.mcpserver import MCPServer

            server = MCPServer("pid", log_level="ERROR")

            @server.tool()
            def pid() -> int:
                return os.getpid()

            @server.tool()
            def die() -> str:
                os._exit(1)

            server.run("stdio")
            """
        )
    )
    del marker
    spec = stdio_spec("pid", str(script))
    await manager.start(spec)
    assert (await manager.wait_until_settled(spec.server_id, 20)).status == HealthStatus.CONNECTED
    first = (await manager.call_tool(spec.server_id, "pid", {}, timeout=10)).structured_content

    with pytest.raises((UpstreamError, UpstreamTimeout)):
        await manager.call_tool(spec.server_id, "die", {}, timeout=5)

    async def reconnected() -> bool:
        if manager.state(spec.server_id).status != HealthStatus.CONNECTED:
            return False
        try:
            second = await manager.call_tool(spec.server_id, "pid", {}, timeout=5)
        except (UpstreamError, UpstreamTimeout):
            return False
        return second.structured_content != first

    async with asyncio.timeout(30):
        while not await reconnected():
            await asyncio.sleep(0.1)
    events: Events = manager._events  # type: ignore[assignment]
    assert events.connected >= 2


# --- Streamable HTTP, against a real local server ---


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def http_server() -> Iterator[str]:
    port = _free_port()
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]);"
        "from mock_servers import build_mock_server;"
        "build_mock_server().run('streamable-http', host='127.0.0.1', port=int(sys.argv[2]))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(Path(__file__).parent), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    try:
        for _ in range(200):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                if process.poll() is not None:
                    raise RuntimeError("mock HTTP MCP server exited") from None
                import time

                time.sleep(0.1)
        else:
            raise RuntimeError("mock HTTP MCP server did not start")
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        process.terminate()
        process.wait(timeout=10)


async def test_streamable_http_round_trip(http_server: str) -> None:
    settings = make_settings("sqlite+aiosqlite:///:memory:", mcp_allow_private_network_targets=True)
    manager = McpClientManager(settings)
    spec = ConnectionSpec(
        server_id=uuid.uuid4(), name="http-mock", transport="streamable_http", url=http_server
    )
    try:
        await manager.start(spec)
        state = await manager.wait_until_settled(spec.server_id, 20)
        assert state.status == HealthStatus.CONNECTED, state.last_error
        tools = await manager.list_tools(spec.server_id, timeout=10)
        assert "delete_record" in {t.name for t in tools}
        result = await manager.call_tool(spec.server_id, "add", {"a": 1, "b": 2}, timeout=10)
        assert result.content[0].text == "3"  # type: ignore[union-attr]
        await manager.ping(spec.server_id)
    finally:
        await manager.shutdown()


async def test_private_address_is_refused_at_connect_time(http_server: str) -> None:
    """Default policy: the same reachable loopback server cannot be connected to."""
    manager = McpClientManager(make_settings("sqlite+aiosqlite:///:memory:"))
    spec = ConnectionSpec(
        server_id=uuid.uuid4(), name="internal", transport="streamable_http", url=http_server
    )
    try:
        await manager.start(spec)
        state = await manager.wait_until_settled(spec.server_id, 20)
        assert state.status == HealthStatus.FAILED
        assert state.attempts == 1  # a policy refusal is not retried
        assert "non-public address" in (state.last_error or "")
    finally:
        await manager.shutdown()


# --- change notifications, through the whole gateway ---


async def test_server_announced_tool_changes_update_the_registry(
    client: httpx.AsyncClient, admin: dict[str, str], harness: Harness
) -> None:
    server = MCPServer("dynamic", log_level="ERROR")

    @server.tool(description="Add a new tool at runtime and announce it.")
    async def grow(ctx: Context) -> str:  # type: ignore[type-arg]
        def fresh() -> str:
            return "new"

        server.add_tool(fresh, description="Added at runtime.")
        await ctx.notify_tools_changed()
        return "grown"

    harness.servers["dynamic"] = server
    created = await client.post(
        f"{API}/servers",
        json={"name": "dynamic", "transport": "stdio", "config": {"command": "python"}},
        headers=admin,
    )
    server_id = created.json()["id"]
    connected = await client.post(f"{API}/servers/{server_id}/connect", headers=admin)
    assert connected.json()["health_status"] == "connected"
    grow_tool = await tool_named(client, admin, "grow")

    async def names() -> set[str]:
        listing = await client.get(f"{API}/tools", params={"server_id": server_id}, headers=admin)
        return {t["name"] for t in listing.json()["items"]}

    assert await names() == {"grow"}
    executed = await client.post(
        f"{API}/tools/{grow_tool['id']}/execute", json={"arguments": {}}, headers=admin
    )
    assert executed.status_code == 200, executed.text
    # No refresh call: the registry follows the server's announcement.
    async with asyncio.timeout(10):
        while await names() != {"grow", "fresh"}:
            await asyncio.sleep(0.05)
