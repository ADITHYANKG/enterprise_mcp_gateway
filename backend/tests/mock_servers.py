"""Mock MCP servers for tests, built with the official SDK's server API.

Imported in-process by most tests; also runnable as a real stdio subprocess:

    python tests/mock_servers.py
"""

import asyncio
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations


class MockState:
    """Mutable state so tests can observe and steer a mock server."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.records: dict[int, str] = {1: "alpha", 2: "beta"}
        self.in_flight = 0
        self.max_in_flight = 0


def build_mock_server(name: str = "mock", state: MockState | None = None) -> MCPServer:
    state = state or MockState()
    server = MCPServer(name, version="1.0.0", log_level="ERROR")
    server.state = state  # type: ignore[attr-defined]

    @server.tool(
        description="Echo the message back.", annotations=ToolAnnotations(read_only_hint=True)
    )
    async def echo(message: str) -> str:
        state.calls.append(("echo", {"message": message}))
        return message

    @server.tool(description="Add two integers.", annotations=ToolAnnotations(read_only_hint=True))
    async def add(a: int, b: int) -> int:
        state.calls.append(("add", {"a": a, "b": b}))
        return a + b

    @server.tool(description="Sleep for a number of seconds, then return.")
    async def slow(seconds: float) -> str:
        state.in_flight += 1
        state.max_in_flight = max(state.max_in_flight, state.in_flight)
        try:
            await asyncio.sleep(seconds)
        finally:
            state.in_flight -= 1
        state.calls.append(("slow", {"seconds": seconds}))
        return "done"

    @server.tool(description="Always fails.")
    async def fail() -> str:
        raise RuntimeError("boom")

    @server.tool(
        description="Delete a record by id.",
        annotations=ToolAnnotations(destructive_hint=True),
    )
    async def delete_record(record_id: int) -> str:
        state.calls.append(("delete_record", {"record_id": record_id}))
        if state.records.pop(record_id, None) is None:
            raise ValueError(f"record {record_id} does not exist")
        return f"deleted {record_id}"

    @server.resource("mock://status", description="Server status.", mime_type="text/plain")
    async def status() -> str:
        return "ok"

    @server.resource("mock://records/{record_id}", description="One record.")
    async def record(record_id: int) -> str:
        return state.records[record_id]

    @server.prompt(description="Summarise a topic.")
    def summarise(topic: str) -> str:
        return f"Summarise {topic} in one paragraph."

    return server


if __name__ == "__main__":
    build_mock_server().run("stdio")
