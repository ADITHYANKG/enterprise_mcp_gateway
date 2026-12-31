import asyncio
import uuid
from typing import Any

import httpx
import pytest
from conftest import API, Harness, UserFactory, grant, tool_named
from sqlalchemy import select

from app.container import Container
from app.models import AuditLog, ToolExecution
from app.services.rate_limiter import RateLimiterUnavailable
from app.services.tool_executor import validate_arguments


async def execute(
    client: httpx.AsyncClient, headers: dict[str, str], tool: dict[str, Any], **arguments: Any
) -> httpx.Response:
    return await client.post(
        f"{API}/tools/{tool['id']}/execute", json={"arguments": arguments}, headers=headers
    )


async def history(client: httpx.AsyncClient, headers: dict[str, str], **params: Any) -> list[Any]:
    response = await client.get(f"{API}/executions", params=params, headers=headers)
    assert response.status_code == 200
    return response.json()["items"]  # type: ignore[no-any-return]


async def test_successful_execution_is_routed_recorded_and_audited(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
    container: Container,
) -> None:
    add = await tool_named(client, admin, "add")
    response = await execute(client, admin, add, a=2, b=40)
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "executed"
    result = body["result"]
    assert result["status"] == "success" and result["is_error"] is False
    assert result["structured_content"] == {"result": 42}
    assert result["content"] == [{"type": "text", "text": "42"}]
    assert harness.mock_state.calls == [("add", {"a": 2, "b": 40})]

    rows = await history(client, admin)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == result["execution_id"]
    assert (row["tool_name"], row["server_name"], row["status"]) == ("add", "mock", "success")
    assert row["user_email"] == "admin@example.com" and row["source"] == "api"
    assert row["arguments"] == {"a": 2, "b": 40}
    assert row["duration_ms"] is not None and row["duration_ms"] >= 0
    assert row["finished_at"] is not None and row["error"] is None
    assert row["request_id"] == response.headers["x-request-id"]

    one = await client.get(f"{API}/executions/{row['id']}", headers=admin)
    assert one.json()["id"] == row["id"]
    async with container.db.session() as session:
        audit = (
            await session.execute(select(AuditLog).where(AuditLog.action == "tool.executed"))
        ).scalar_one()
    assert audit.outcome == "success" and audit.details["execution_id"] == row["id"]


@pytest.mark.parametrize(
    "arguments",
    [
        {"a": "two", "b": 1},
        {"a": 1},
        {},
        {"a": 1.5, "b": 2},
        {"a": None, "b": 2},
        {"a": [1], "b": {"x": 1}},
    ],
)
async def test_arguments_are_validated_against_the_mcp_schema(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
    arguments: dict[str, Any],
) -> None:
    add = await tool_named(client, admin, "add")
    response = await execute(client, admin, add, **arguments)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_failed" and error["details"]["errors"]
    # Invalid input never reaches the server, but the attempt is on record.
    assert harness.mock_state.calls == []
    assert [r["status"] for r in await history(client, admin)] == ["invalid"]


async def test_request_body_shape_is_enforced(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    add = await tool_named(client, admin, "add")
    url = f"{API}/tools/{add['id']}/execute"
    assert (await client.post(url, json={"arguments": [1, 2]}, headers=admin)).status_code == 422
    assert (await client.post(url, json={"args": {}}, headers=admin)).status_code == 422
    missing = await client.post(
        f"{API}/tools/{uuid.uuid4()}/execute", json={"arguments": {}}, headers=admin
    )
    assert missing.status_code == 404
    assert (
        await client.post(f"{API}/tools/nope/execute", json={}, headers=admin)
    ).status_code == 422


def test_schema_validation_never_fetches_remote_references(monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.request

    def no_network(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("schema validation attempted a network request")

    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    # A hostile server's schema pointing the gateway at an internal address.
    errors = validate_arguments({"$ref": "http://169.254.169.254/latest/meta-data"}, {"a": 1})
    assert errors and "could not be validated" in errors[0]
    assert validate_arguments({"type": "nonsense"}, {}) == [
        "The tool's input schema is invalid; refusing to execute"
    ]
    assert validate_arguments({"type": "object", "required": ["a"]}, {"a": 1}) == []
    many = validate_arguments({"type": "object", "required": [f"k{i}" for i in range(20)]}, {})
    assert len(many) == 5  # bounded error output


async def test_tool_error_is_reported_not_raised(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    fail = await tool_named(client, admin, "fail")
    response = await execute(client, admin, fail)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["status"] == "error" and result["is_error"] is True
    assert "Error executing tool fail" in result["error"]
    rows = await history(client, admin, status="error")
    assert len(rows) == 1 and rows[0]["error"]
    metrics = (await client.get(f"{API}/metrics/summary", headers=admin)).json()
    assert metrics["failed_executions"] == 1 and metrics["successful_executions"] == 0


@pytest.mark.parametrize("settings_overrides", [{"tool_execution_timeout_seconds": 0.3}])
async def test_execution_timeout(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    slow = await tool_named(client, admin, "slow")
    response = await execute(client, admin, slow, seconds=5)
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["status"] == "timeout"
    assert "did not respond within 0.3s" in result["error"]
    assert result["duration_ms"] < 2000
    # The gateway and the connection survive a timed-out call.
    add = await tool_named(client, admin, "add")
    assert (await execute(client, admin, add, a=1, b=1)).json()["result"]["status"] == "success"


async def test_disconnected_server_fails_fast(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    add = await tool_named(client, admin, "add")
    await client.post(f"{API}/servers/{mock_server['id']}/disconnect", headers=admin)
    response = await execute(client, admin, add, a=1, b=1)
    result = response.json()["result"]
    assert result["status"] == "error" and "not connected" in result["error"]
    assert result["duration_ms"] < 1000


async def test_disabled_tool_and_disabled_server_block_execution(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
) -> None:
    add = await tool_named(client, admin, "add")
    await client.patch(f"{API}/tools/{add['id']}", json={"enabled": False}, headers=admin)
    denied = await execute(client, admin, add, a=1, b=1)
    assert denied.status_code == 403 and "tool is disabled" in denied.json()["error"]["message"]

    await client.patch(f"{API}/tools/{add['id']}", json={"enabled": True}, headers=admin)
    await client.post(f"{API}/servers/{mock_server['id']}/disable", headers=admin)
    denied = await execute(client, admin, add, a=1, b=1)
    assert denied.status_code == 403 and "server is disabled" in denied.json()["error"]["message"]
    assert harness.mock_state.calls == []
    assert [r["status"] for r in await history(client, admin)] == ["denied", "denied"]


@pytest.mark.parametrize("settings_overrides", [{"tool_result_max_bytes": 1024}])
async def test_oversized_results_are_truncated(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    echo = await tool_named(client, admin, "echo")
    result = (await execute(client, admin, echo, message="x" * 50_000)).json()["result"]
    assert result["status"] == "success" and result["truncated"] is True
    assert len(result["content"][0]["text"]) <= 1024
    assert result["structured_content"] is None


async def test_sensitive_arguments_are_redacted_in_history_and_audit(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    container: Container,
) -> None:
    echo = await tool_named(client, admin, "echo")
    await execute(
        client,
        admin,
        echo,
        message="postgresql://app:hunter2@db/prod",
        api_key="sk-live-abc",
        nested={"password": "p@ss", "note": "fine"},
    )
    rows = await history(client, admin)
    stored = rows[0]["arguments"]
    assert stored["api_key"] == "***REDACTED***"
    assert stored["nested"] == {"password": "***REDACTED***", "note": "fine"}
    assert "hunter2" not in stored["message"]
    async with container.db.session() as session:
        raw = (await session.execute(select(ToolExecution))).scalars().all()
        audit = (await session.execute(select(AuditLog))).scalars().all()
    blob = str([r.arguments for r in raw]) + str([a.details for a in audit])
    for secret in ("sk-live-abc", "p@ss", "hunter2"):
        assert secret not in blob


async def test_concurrent_executions(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
) -> None:
    add = await tool_named(client, admin, "add")
    responses = await asyncio.gather(*(execute(client, admin, add, a=i, b=i) for i in range(20)))
    results = [r.json()["result"] for r in responses]
    assert [r["structured_content"]["result"] for r in results] == [2 * i for i in range(20)]
    assert len({r["execution_id"] for r in results}) == 20
    rows = await history(client, admin, limit=200)
    assert len(rows) == 20 and {r["status"] for r in rows} == {"success"}
    assert len(harness.mock_state.calls) == 20


@pytest.mark.parametrize("settings_overrides", [{"mcp_max_concurrent_calls_per_server": 2}])
async def test_per_server_concurrency_limit_is_enforced(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
) -> None:
    slow = await tool_named(client, admin, "slow")
    responses = await asyncio.gather(
        *(execute(client, admin, slow, seconds=0.15) for _ in range(6))
    )
    assert {r.json()["result"]["status"] for r in responses} == {"success"}
    assert harness.mock_state.max_in_flight == 2


async def test_slow_server_does_not_block_another_server(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    harness: Harness,
) -> None:
    from mock_servers import build_mock_server

    harness.servers["second"] = build_mock_server("second")
    second = (
        await client.post(
            f"{API}/servers",
            json={"name": "second", "transport": "stdio", "config": {"command": "python"}},
            headers=admin,
        )
    ).json()
    await client.post(f"{API}/servers/{second['id']}/connect", headers=admin)
    tools = (await client.get(f"{API}/tools", headers=admin)).json()["items"]
    slow = next(t for t in tools if t["alias"] == "mock__slow")
    fast = next(t for t in tools if t["alias"] == "second__add")

    blocked = asyncio.create_task(execute(client, admin, slow, seconds=1.5))
    await asyncio.sleep(0.1)
    started = asyncio.get_running_loop().time()
    quick = await execute(client, admin, fast, a=1, b=2)
    elapsed = asyncio.get_running_loop().time() - started
    assert quick.json()["result"]["status"] == "success"
    assert elapsed < 1.0
    assert (await blocked).json()["result"]["status"] == "success"


@pytest.mark.parametrize("settings_overrides", [{"rate_limit_executions_per_minute": 3}])
async def test_execution_rate_limit_is_per_user(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
    make_user: UserFactory,
    harness: Harness,
) -> None:
    add = await tool_named(client, admin, "add")
    codes = [(await execute(client, admin, add, a=1, b=1)).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    limited = await execute(client, admin, add, a=1, b=1)
    assert limited.json()["error"]["code"] == "rate_limited"
    assert int(limited.headers["retry-after"]) >= 1
    assert len(harness.mock_state.calls) == 3

    # Another user has their own budget.
    dev_headers, dev = await make_user("developer")
    await grant(client, admin, dev["id"], mock_server["id"], add["id"])
    assert (await execute(client, dev_headers, add, a=1, b=1)).status_code == 200


class BrokenLimiter:
    async def hit(self, key: str, limit: int, window_seconds: int) -> Any:
        raise RateLimiterUnavailable("redis is down")

    async def ping(self) -> None:
        raise RateLimiterUnavailable("redis is down")

    async def close(self) -> None:
        return None


@pytest.fixture
def broken_limiter(harness: Harness) -> None:
    harness.rate_limiter = BrokenLimiter()


async def test_limiter_outage_fails_closed_for_executions_and_logins(
    broken_limiter: None, client: httpx.AsyncClient, container: Container
) -> None:
    # Logins are refused: an attacker who can take the limiter down must not
    # get unlimited password guesses.
    login = await client.post(
        f"{API}/auth/login", json={"email": "admin@example.com", "password": "admin-password-123"}
    )
    assert login.status_code == 503

    # Authenticated reads fail open; executions fail closed.
    from app.core.security import create_access_token
    from app.repositories.users import UserRepository

    async with container.db.session() as session:
        admin_user = await UserRepository(session).get_by_email("admin@example.com")
    assert admin_user is not None
    token, _ = create_access_token(container.settings, admin_user.id)
    headers = {"Authorization": f"Bearer {token}"}
    assert (await client.get(f"{API}/servers", headers=headers)).status_code == 200

    created = await client.post(
        f"{API}/servers",
        json={"name": "mock", "transport": "stdio", "config": {"command": "python"}},
        headers=headers,
    )
    await client.post(f"{API}/servers/{created.json()['id']}/connect", headers=headers)
    add = await tool_named(client, headers, "add")
    refused = await execute(client, headers, add, a=1, b=1)
    assert refused.status_code == 503

    ready = await client.get("/health/ready")
    assert ready.status_code == 503
    assert ready.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "rate_limiter": "failed"},
    }
