"""Shared fixtures.

The default suite needs no external services: SQLite (a file per test), an
in-memory rate limiter and checkpointer, in-process mock MCP servers, and a
scripted chat model. Set GATEWAY_TEST_DATABASE_URL to run the PostgreSQL suite.
"""

import os
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from mcp import Client
from mcp.server.mcpserver import MCPServer
from sqlalchemy.ext.asyncio import create_async_engine

sys.path.insert(0, str(Path(__file__).parent))

from mock_servers import MockState, build_mock_server

from app.container import Container, Overrides
from app.core.config import Settings
from app.database.base import Base
from app.main import create_app
from app.services.mcp_client_manager import ConnectionSpec, MessageHandler

TEST_JWT_SECRET = "test-only-secret-key-not-used-anywhere-else-0123456789"
ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "admin-password-123"
PASSWORD = "correct-horse-battery"
API = "/api/v1"


def make_settings(database_url: str, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "environment": "test",
        "database_url": database_url,
        "jwt_secret_key": TEST_JWT_SECRET,
        "secrets_encryption_key": Fernet.generate_key().decode(),
        "cors_origins": ["http://localhost:5173"],
        "log_format": "json",
        "rate_limit_backend": "memory",
        "checkpointer_backend": "memory",
        "bootstrap_admin_email": ADMIN_EMAIL,
        "bootstrap_admin_password": ADMIN_PASSWORD,
        "mcp_stdio_allowed_commands": ["npx", "python", sys.executable],
        "mcp_health_check_interval_seconds": 0.2,
        "approval_sweep_interval_seconds": 0.2,
        "mcp_reconnect_base_delay_seconds": 0.05,
        "mcp_reconnect_max_delay_seconds": 0.2,
        "mcp_reconnect_max_attempts": 2,
        "mcp_connect_timeout_seconds": 10,
        "tool_execution_timeout_seconds": 5,
        "rate_limit_login_per_minute": 1000,
        "rate_limit_api_per_minute": 100_000,
        "rate_limit_executions_per_minute": 1000,
    }
    # _env_file=None: tests must never pick up a developer's real .env.
    return Settings(_env_file=None, **(values | overrides))


@pytest.fixture(autouse=True, scope="session")
def _fast_password_hashing() -> None:
    """Argon2 at production cost dominates test time; use minimal parameters."""
    from argon2 import PasswordHasher

    from app.core import security

    security._hasher = PasswordHasher(time_cost=1, memory_cost=64, parallelism=1)
    security.dummy_password_hash.cache_clear()


@pytest.fixture
async def database_url(tmp_path: Path) -> AsyncIterator[str]:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'gateway.db').as_posix()}"
    engine = create_async_engine(url)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()
    yield url


@pytest.fixture
def settings_overrides() -> dict[str, Any]:
    """Override per test with ``@pytest.mark.parametrize(..., indirect=True)``."""
    return {}


@pytest.fixture
def settings(database_url: str, settings_overrides: dict[str, Any]) -> Settings:
    return make_settings(database_url, **settings_overrides)


class ScriptedChatModel(BaseChatModel):
    """A chat model that replays a fixed list of responses and records its inputs."""

    script: list[AIMessage]
    seen: list[list[BaseMessage]]
    bound_tools: list[list[dict[str, Any]]]

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        self.bound_tools.append(list(tools))
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        self.seen.append(list(messages))
        if not self.script:
            raise RuntimeError("ScriptedChatModel ran out of responses")
        return ChatResult(generations=[ChatGeneration(message=self.script.pop(0))])


class Harness:
    """Everything a test needs to steer the gateway's external seams."""

    def __init__(self) -> None:
        self.mock_state = MockState()
        self.servers: dict[str, MCPServer] = {"mock": build_mock_server("mock", self.mock_state)}
        self.llm = ScriptedChatModel(script=[], seen=[], bound_tools=[])
        self.connect_failures: dict[str, int] = {}
        self.rate_limiter: Any = None  # None -> the app builds its own
        self.metric_reader: Any = None

    def client_factory(self, spec: ConnectionSpec, handler: MessageHandler) -> Client:
        # Servers are matched by registered name; unknown names fail to connect.
        if self.connect_failures.get(spec.name, 0) > 0:
            self.connect_failures[spec.name] -= 1
            raise ConnectionError(f"simulated connection failure for {spec.name}")
        server = self.servers.get(spec.name)
        if server is None:
            raise ConnectionError(f"no mock server named {spec.name}")
        return Client(server, message_handler=handler, cache=None)

    def overrides(self) -> Overrides:
        return Overrides(
            client_factory=self.client_factory,
            llm_factory=lambda _settings: self.llm,
            rate_limiter=self.rate_limiter,
            metric_reader=self.metric_reader,
        )


@pytest.fixture
def harness() -> Harness:
    return Harness()


@pytest.fixture
async def app(settings: Settings, harness: Harness) -> AsyncIterator[FastAPI]:
    application = create_app(settings, harness.overrides())
    # httpx's ASGITransport does not run lifespan events; do it explicitly so
    # start-up and (importantly) shutdown are exercised in every test.
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
def container(app: FastAPI) -> Container:
    c: Container = app.state.container
    return c


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


async def login(client: httpx.AsyncClient, email: str, password: str) -> dict[str, str]:
    response = await client.post(f"{API}/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.fixture
async def admin(client: httpx.AsyncClient) -> dict[str, str]:
    return await login(client, ADMIN_EMAIL, ADMIN_PASSWORD)


UserFactory = Callable[..., Any]


@pytest.fixture
def make_user(client: httpx.AsyncClient, admin: dict[str, str]) -> UserFactory:
    """Create a user with a role; returns ``(headers, user_json)``."""

    async def create(
        role: str = "developer", email: str | None = None
    ) -> tuple[dict[str, str], dict[str, Any]]:
        email = email or f"{role}-{uuid.uuid4().hex[:8]}@example.com"
        response = await client.post(
            f"{API}/users",
            json={"email": email, "password": PASSWORD, "role": role},
            headers=admin,
        )
        assert response.status_code == 201, response.text
        return await login(client, email, PASSWORD), response.json()

    return create


@pytest.fixture
async def mock_server(client: httpx.AsyncClient, admin: dict[str, str]) -> dict[str, Any]:
    """The mock MCP server, registered and connected. Returns the server JSON."""
    created = await client.post(
        f"{API}/servers",
        json={
            "name": "mock",
            "transport": "stdio",
            "config": {"command": "python", "args": ["-m", "mock"]},
        },
        headers=admin,
    )
    assert created.status_code == 201, created.text
    connected = await client.post(f"{API}/servers/{created.json()['id']}/connect", headers=admin)
    assert connected.status_code == 200, connected.text
    assert connected.json()["health_status"] == "connected", connected.text
    return connected.json()  # type: ignore[no-any-return]


async def tool_named(
    client: httpx.AsyncClient, headers: dict[str, str], name: str
) -> dict[str, Any]:
    response = await client.get(f"{API}/tools", params={"search": name}, headers=headers)
    assert response.status_code == 200, response.text
    matches = [t for t in response.json()["items"] if t["name"] == name]
    assert matches, f"tool {name} not found"
    return matches[0]  # type: ignore[no-any-return]


async def grant(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    user_id: str,
    server_id: str,
    *tool_ids: str,
    access_level: str = "use",
) -> None:
    response = await client.put(
        f"{API}/users/{user_id}/servers/{server_id}",
        json={"access_level": access_level},
        headers=admin,
    )
    assert response.status_code == 204, response.text
    for tool_id in tool_ids:
        response = await client.put(
            f"{API}/users/{user_id}/tools/{tool_id}", json={"effect": "allow"}, headers=admin
        )
        assert response.status_code == 204, response.text


POSTGRES_URL = os.environ.get("GATEWAY_TEST_DATABASE_URL")
requires_postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="set GATEWAY_TEST_DATABASE_URL to run PostgreSQL tests"
)
