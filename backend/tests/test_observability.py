from typing import Any

import httpx
import pytest
from conftest import API, Harness, UserFactory, tool_named
from opentelemetry.sdk.metrics.export import InMemoryMetricReader


async def execute(
    client: httpx.AsyncClient, headers: dict[str, str], tool: dict[str, Any], **arguments: Any
) -> httpx.Response:
    return await client.post(
        f"{API}/tools/{tool['id']}/execute", json={"arguments": arguments}, headers=headers
    )


async def test_metrics_summary_reflects_activity(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
) -> None:
    empty = (await client.get(f"{API}/metrics/summary", headers=admin)).json()
    assert empty["total_executions"] == 0 and empty["average_latency_ms"] is None
    assert (empty["total_servers"], empty["enabled_servers"], empty["active_connections"]) == (
        1,
        1,
        1,
    )
    assert empty["available_tools"] == 5

    add = await tool_named(client, admin, "add")
    fail = await tool_named(client, admin, "fail")
    delete = await tool_named(client, admin, "delete_record")
    dev_headers, _ = await make_user("developer")
    for i in range(3):
        assert (await execute(client, admin, add, a=i, b=1)).status_code == 200
    await execute(client, admin, fail)
    await execute(client, admin, add, a="x", b=1)  # invalid
    await execute(client, dev_headers, add, a=1, b=1)  # denied
    await execute(client, admin, delete, record_id=1)  # pending approval

    m = (await client.get(f"{API}/metrics/summary", headers=admin)).json()
    assert m["total_executions"] == 4  # refusals are counted apart
    assert (m["successful_executions"], m["failed_executions"], m["denied_executions"]) == (3, 1, 2)
    assert m["average_latency_ms"] > 0
    assert m["pending_approvals"] == 1
    assert m["per_server"] == [
        {
            "server_name": "mock",
            "executions": 4,
            "failed": 1,
            "average_latency_ms": m["per_server"][0]["average_latency_ms"],
            "max_latency_ms": m["per_server"][0]["max_latency_ms"],
        }
    ]
    assert m["per_server"][0]["max_latency_ms"] >= m["per_server"][0]["average_latency_ms"]
    assert m["recent_activity"] and m["recent_activity"][0]["action"]

    await client.post(f"{API}/servers/{mock_server['id']}/disconnect", headers=admin)
    after = (await client.get(f"{API}/metrics/summary", headers=admin)).json()
    assert after["active_connections"] == 0


async def test_metrics_and_audit_access(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    viewer, _ = await make_user("viewer")
    developer, _ = await make_user("developer")
    assert (await client.get(f"{API}/metrics/summary", headers=viewer)).status_code == 200
    for headers in (viewer, developer):
        assert (await client.get(f"{API}/audit-logs", headers=headers)).status_code == 403
    assert (await client.get(f"{API}/audit-logs", headers=admin)).status_code == 200


async def test_audit_log_filters_and_pagination(
    client: httpx.AsyncClient, admin: dict[str, str], make_user: UserFactory
) -> None:
    await make_user("viewer")
    await client.post(
        f"{API}/auth/login", json={"email": "admin@example.com", "password": "wrong-pw-1"}
    )

    created = (
        await client.get(f"{API}/audit-logs", params={"action": "user.created"}, headers=admin)
    ).json()
    assert created["total"] == 1 and created["items"][0]["actor_email"] == "admin@example.com"
    failures = (
        await client.get(f"{API}/audit-logs", params={"outcome": "failure"}, headers=admin)
    ).json()
    assert {e["action"] for e in failures["items"]} == {"auth.login"}

    everything = (await client.get(f"{API}/audit-logs", headers=admin)).json()
    page = (
        await client.get(f"{API}/audit-logs", params={"limit": 1, "offset": 1}, headers=admin)
    ).json()
    assert page["total"] == everything["total"] and len(page["items"]) == 1
    assert page["items"][0]["id"] == everything["items"][1]["id"]  # newest first, stable
    assert "wrong-pw-1" not in str(everything)


@pytest.fixture
def metric_reader(harness: Harness) -> InMemoryMetricReader:
    reader = InMemoryMetricReader()
    harness.metric_reader = reader
    return reader


def collect(reader: InMemoryMetricReader) -> dict[str, list[Any]]:
    data = reader.get_metrics_data()
    points: dict[str, list[Any]] = {}
    for resource_metrics in data.resource_metrics if data else []:
        assert resource_metrics.resource.attributes["service.name"] == "enterprise-mcp-gateway"
        for scope in resource_metrics.scope_metrics:
            for metric in scope.metrics:
                points.setdefault(metric.name, []).extend(metric.data.data_points)
    return points


async def test_opentelemetry_metrics_are_emitted(
    metric_reader: InMemoryMetricReader,
    client: httpx.AsyncClient,
    admin: dict[str, str],
    mock_server: dict[str, Any],
) -> None:
    add = await tool_named(client, admin, "add")
    fail = await tool_named(client, admin, "fail")
    delete = await tool_named(client, admin, "delete_record")
    await execute(client, admin, add, a=1, b=2)
    await execute(client, admin, add, a=3, b=4)
    await execute(client, admin, fail)
    await execute(client, admin, add, a="bad", b=1)
    await execute(client, admin, delete, record_id=1)

    points = collect(metric_reader)
    by_status = {
        (p.attributes["mcp.tool"], p.attributes["status"]): p.value
        for p in points["gateway.tool.executions"]
    }
    assert by_status[("add", "success")] == 2
    assert by_status[("fail", "error")] == 1
    assert by_status[("add", "invalid")] == 1
    assert all(p.attributes["mcp.server"] == "mock" for p in points["gateway.tool.executions"])

    durations = points["gateway.tool.duration"]
    assert sum(p.count for p in durations) == 3 and all(p.sum > 0 for p in durations)
    assert [p.value for p in points["gateway.mcp.active_connections"]] == [1]
    assert {p.attributes["outcome"]: p.value for p in points["gateway.approvals"]} == {
        "requested": 1
    }
    # Metric attributes are low-cardinality and carry no arguments or user data.
    for name, series in points.items():
        if not name.startswith("gateway."):
            continue  # the framework's own HTTP server metrics
        for point in series:
            assert set(point.attributes) <= {
                "mcp.server",
                "mcp.tool",
                "status",
                "gateway.source",
                "outcome",
            }


async def test_readiness_when_dependencies_are_up(client: httpx.AsyncClient) -> None:
    ready = await client.get("/health/ready")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready", "checks": {"database": "ok", "rate_limiter": "ok"}}


async def test_execution_records_carry_the_request_id(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    add = await tool_named(client, admin, "add")
    response = await client.post(
        f"{API}/tools/{add['id']}/execute",
        json={"arguments": {"a": 1, "b": 1}},
        headers={**admin, "X-Request-ID": "trace-me-123"},
    )
    assert response.headers["x-request-id"] == "trace-me-123"
    row = (await client.get(f"{API}/executions", headers=admin)).json()["items"][0]
    assert row["request_id"] == "trace-me-123"
    audit = (
        await client.get(f"{API}/audit-logs", params={"action": "tool.executed"}, headers=admin)
    ).json()["items"][0]
    assert audit["request_id"] == "trace-me-123"
