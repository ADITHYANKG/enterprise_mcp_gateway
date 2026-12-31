from typing import Any

import httpx
from conftest import API, Harness, UserFactory, grant, tool_named
from sqlalchemy import select

from app.container import Container
from app.models import AuditLog


async def execute(
    client: httpx.AsyncClient, headers: dict[str, str], tool: dict[str, Any], **arguments: Any
) -> httpx.Response:
    return await client.post(
        f"{API}/tools/{tool['id']}/execute", json={"arguments": arguments}, headers=headers
    )


async def test_viewer_is_read_only(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
    harness: Harness,
) -> None:
    viewer_headers, viewer = await make_user("viewer")
    add = await tool_named(client, admin, "add")
    # Even with every grant an admin can hand out, the role itself cannot execute.
    await grant(client, admin, viewer["id"], mock_server["id"], add["id"])

    assert (await client.get(f"{API}/tools", headers=viewer_headers)).status_code == 200
    assert (await client.get(f"{API}/servers", headers=viewer_headers)).status_code == 200
    assert (await execute(client, viewer_headers, add, a=1, b=1)).status_code == 403
    assert (
        await client.post(f"{API}/agent/runs", json={"message": "hi"}, headers=viewer_headers)
    ).status_code == 403
    assert (await client.get(f"{API}/approvals", headers=viewer_headers)).status_code == 403
    assert (await client.get(f"{API}/audit-logs", headers=viewer_headers)).status_code == 403
    seen = await tool_named(client, viewer_headers, "add")
    assert seen["can_execute"] is False
    assert harness.mock_state.calls == []


async def test_developer_needs_both_server_and_tool_grants(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
    harness: Harness,
    container: Container,
) -> None:
    dev_headers, dev = await make_user("developer")
    add = await tool_named(client, admin, "add")
    echo = await tool_named(client, admin, "echo")

    # Default deny: a discovered tool is not executable until granted.
    denied = await execute(client, dev_headers, add, a=1, b=1)
    assert denied.status_code == 403
    assert "not been granted access to this server" in denied.json()["error"]["message"]

    await grant(client, admin, dev["id"], mock_server["id"])  # server only
    denied = await execute(client, dev_headers, add, a=1, b=1)
    assert denied.status_code == 403
    assert "not been granted this tool" in denied.json()["error"]["message"]

    await grant(client, admin, dev["id"], mock_server["id"], add["id"])
    assert (await execute(client, dev_headers, add, a=1, b=1)).status_code == 200
    # The grant is for one tool, not the server's whole catalogue.
    assert (await execute(client, dev_headers, echo, message="x")).status_code == 403
    assert harness.mock_state.calls == [("add", {"a": 1, "b": 1})]

    listing = (await client.get(f"{API}/tools", headers=dev_headers)).json()["items"]
    assert {t["name"] for t in listing if t["can_execute"]} == {"add"}
    reasons = {t["name"]: t["access_reason"] for t in listing}
    assert reasons["echo"] == "You have not been granted this tool"

    # Every refusal is recorded, as an execution row and as an audit event.
    rows = (await client.get(f"{API}/executions", headers=dev_headers)).json()["items"]
    assert sorted(r["status"] for r in rows) == ["denied", "denied", "denied", "success"]
    async with container.db.session() as session:
        denials = (
            (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "tool.executed", AuditLog.outcome == "denied"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(denials) == 3 and all(d.actor_email == dev["email"] for d in denials)


async def test_revoking_a_grant_takes_effect_immediately(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
) -> None:
    dev_headers, dev = await make_user("developer")
    add = await tool_named(client, admin, "add")
    await grant(client, admin, dev["id"], mock_server["id"], add["id"])
    assert (await execute(client, dev_headers, add, a=1, b=1)).status_code == 200

    await client.delete(f"{API}/users/{dev['id']}/servers/{mock_server['id']}", headers=admin)
    assert (await execute(client, dev_headers, add, a=1, b=1)).status_code == 403


async def test_explicit_deny_overrides_every_grant_including_admin(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
) -> None:
    add = await tool_named(client, admin, "add")
    me = (await client.get(f"{API}/auth/me", headers=admin)).json()
    assert (await execute(client, admin, add, a=1, b=1)).status_code == 200

    await client.put(
        f"{API}/users/{me['id']}/tools/{add['id']}", json={"effect": "deny"}, headers=admin
    )
    denied = await execute(client, admin, add, a=1, b=1)
    assert denied.status_code == 403
    assert "explicitly denied" in denied.json()["error"]["message"]

    dev_headers, dev = await make_user("developer")
    await grant(client, admin, dev["id"], mock_server["id"], add["id"])
    await client.put(
        f"{API}/users/{dev['id']}/tools/{add['id']}", json={"effect": "deny"}, headers=admin
    )
    assert (await execute(client, dev_headers, add, a=1, b=1)).status_code == 403


async def test_execution_history_is_scoped_to_the_caller(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
) -> None:
    add = await tool_named(client, admin, "add")
    alice_headers, alice = await make_user("developer")
    bob_headers, bob = await make_user("developer")
    for user in (alice, bob):
        await grant(client, admin, user["id"], mock_server["id"], add["id"])
    alice_run = (await execute(client, alice_headers, add, a=1, b=1)).json()["result"]
    await execute(client, bob_headers, add, a=2, b=2)
    await execute(client, admin, add, a=3, b=3)

    async def emails(headers: dict[str, str]) -> set[str]:
        rows = (await client.get(f"{API}/executions", headers=headers)).json()["items"]
        return {r["user_email"] for r in rows}

    assert await emails(alice_headers) == {alice["email"]}
    assert await emails(bob_headers) == {bob["email"]}
    assert await emails(admin) == {alice["email"], bob["email"], "admin@example.com"}

    # Not-yours and not-found are indistinguishable.
    url = f"{API}/executions/{alice_run['execution_id']}"
    assert (await client.get(url, headers=alice_headers)).status_code == 200
    assert (await client.get(url, headers=bob_headers)).status_code == 404
    assert (await client.get(url, headers=admin)).status_code == 200


async def test_deactivated_user_cannot_execute_through_the_executor(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
    container: Container,
    harness: Harness,
) -> None:
    """The executor re-reads the user, so even code that bypasses the HTTP
    layer (a resumed workflow, the agent) is bound by the current account state."""
    import uuid

    import pytest

    from app.core.errors import Forbidden

    _, dev = await make_user("developer")
    add = await tool_named(client, admin, "add")
    await grant(client, admin, dev["id"], mock_server["id"], add["id"])
    user_id, tool_id = uuid.UUID(dev["id"]), uuid.UUID(add["id"])
    result = await container.executor.execute(user_id, tool_id, {"a": 1, "b": 1})
    assert result.status == "success"

    await client.patch(f"{API}/users/{dev['id']}", json={"is_active": False}, headers=admin)
    with pytest.raises(Forbidden, match="Account is disabled"):
        await container.executor.execute(user_id, tool_id, {"a": 1, "b": 1})
    with pytest.raises(Forbidden, match="Unknown user"):
        await container.executor.execute(uuid.uuid4(), tool_id, {"a": 1, "b": 1})
    assert len(harness.mock_state.calls) == 1


async def test_unauthenticated_requests_reach_nothing(client: httpx.AsyncClient) -> None:
    for method, path in [
        ("GET", "/servers"),
        ("POST", "/servers"),
        ("GET", "/tools"),
        ("POST", "/tools/00000000-0000-0000-0000-000000000000/execute"),
        ("GET", "/executions"),
        ("GET", "/approvals"),
        ("POST", "/approvals/00000000-0000-0000-0000-000000000000/approve"),
        ("GET", "/users"),
        ("GET", "/audit-logs"),
        ("GET", "/metrics/summary"),
        ("POST", "/agent/runs"),
        ("GET", "/resources"),
        ("GET", "/prompts"),
    ]:
        response = await client.request(method, f"{API}{path}", json={})
        assert response.status_code == 401, f"{method} {path}"
