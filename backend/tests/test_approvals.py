import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from conftest import API, Harness, UserFactory, grant, tool_named
from sqlalchemy import select, update

from app.container import Container
from app.core.errors import Forbidden
from app.database.base import utcnow
from app.models import ApprovalRequest, McpTool, ToolExecution, User, WorkflowState
from app.services.approval_service import ApprovalService

Ctx = dict[str, Any]


@pytest.fixture
async def ctx(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    make_user: UserFactory,
    mock_server: dict[str, Any],
) -> Ctx:
    """A developer who is allowed to call the approval-gated delete_record tool."""
    dev_headers, dev = await make_user("developer")
    delete = await tool_named(client, admin, "delete_record")
    assert delete["requires_approval"] is True  # discovered default for a destructive tool
    await grant(client, admin, dev["id"], mock_server["id"], delete["id"])
    return {"dev": dev, "dev_headers": dev_headers, "tool": delete, "server": mock_server}


async def request_delete(client: httpx.AsyncClient, ctx: Ctx, record_id: int = 1) -> str:
    response = await client.post(
        f"{API}/tools/{ctx['tool']['id']}/execute",
        json={"arguments": {"record_id": record_id}},
        headers=ctx["dev_headers"],
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["outcome"] == "approval_required" and body["result"] is None
    return body["approval_request_id"]  # type: ignore[no-any-return]


async def decide(
    client: httpx.AsyncClient, headers: dict[str, str], approval_id: str, action: str = "approve"
) -> httpx.Response:
    return await client.post(
        f"{API}/approvals/{approval_id}/{action}", json={"comment": "reviewed"}, headers=headers
    )


async def test_sensitive_tool_pauses_for_approval_and_does_not_run(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
) -> None:
    approval_id = await request_delete(client, ctx)
    assert harness.mock_state.calls == []
    assert harness.mock_state.records == {1: "alpha", 2: "beta"}

    pending = (
        await client.get(f"{API}/approvals", params={"status": "pending"}, headers=admin)
    ).json()
    assert pending["total"] == 1
    item = pending["items"][0]
    assert item["id"] == approval_id
    assert item["arguments"] == {"record_id": 1}  # the approver sees exactly what will run
    assert (item["tool_name"], item["server_name"]) == ("delete_record", "mock")
    assert item["requester_email"] == ctx["dev"]["email"]
    assert item["can_decide"] is True

    async with container.db.session() as session:
        workflow = (await session.execute(select(WorkflowState))).scalar_one()
    assert (workflow.kind, workflow.status) == ("approval", "awaiting_approval")
    metrics = (await client.get(f"{API}/metrics/summary", headers=admin)).json()
    assert metrics["pending_approvals"] == 1


async def test_approval_executes_the_operation_and_records_the_result(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
) -> None:
    approval_id = await request_delete(client, ctx)
    response = await decide(client, admin, approval_id)
    assert response.status_code == 200, response.text
    approval = response.json()
    assert approval["status"] == "executed"
    assert approval["decided_by_email"] == "admin@example.com"
    assert approval["decision_comment"] == "reviewed"
    assert approval["result"]["status"] == "success"
    assert approval["result"]["content"][0]["text"] == "deleted 1"
    assert harness.mock_state.calls == [("delete_record", {"record_id": 1})]
    assert harness.mock_state.records == {2: "beta"}

    async with container.db.session() as session:
        execution = (await session.execute(select(ToolExecution))).scalar_one()
        workflow = (await session.execute(select(WorkflowState))).scalar_one()
    # Executed as the requester (whose permissions were checked), not the approver.
    assert execution.user_email == ctx["dev"]["email"]
    assert execution.source == "approval" and execution.status == "success"
    assert str(execution.approval_request_id) == approval_id
    assert str(execution.id) == approval["execution_id"]
    assert workflow.status == "completed"

    # The requester can see the outcome of their own request.
    mine = await client.get(f"{API}/approvals/{approval_id}", headers=ctx["dev_headers"])
    assert mine.json()["result"]["status"] == "success"


async def test_rejection_never_executes(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
) -> None:
    approval_id = await request_delete(client, ctx)
    response = await decide(client, admin, approval_id, "reject")
    assert response.status_code == 200
    assert response.json()["status"] == "rejected" and response.json()["result"] is None
    assert harness.mock_state.calls == []
    async with container.db.session() as session:
        assert (await session.execute(select(ToolExecution))).scalars().all() == []
        assert (await session.execute(select(WorkflowState))).scalar_one().status == "completed"
    # A decision is final.
    assert (await decide(client, admin, approval_id)).status_code == 409
    assert harness.mock_state.calls == []


async def test_only_authorized_approvers_can_decide(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    make_user: UserFactory,
    harness: Harness,
) -> None:
    approval_id = await request_delete(client, ctx)
    other_dev_headers, _ = await make_user("developer")
    viewer_headers, _ = await make_user("viewer")
    for headers in (ctx["dev_headers"], other_dev_headers, viewer_headers):
        for action in ("approve", "reject"):
            assert (await decide(client, headers, approval_id, action)).status_code == 403
    assert (await decide(client, {}, approval_id)).status_code == 401
    assert harness.mock_state.calls == []

    # Requests are visible to their requester and to approvers, nobody else.
    assert (
        await client.get(f"{API}/approvals/{approval_id}", headers=ctx["dev_headers"])
    ).status_code == 200
    assert (
        await client.get(f"{API}/approvals/{approval_id}", headers=other_dev_headers)
    ).status_code == 404
    assert (await client.get(f"{API}/approvals", headers=other_dev_headers)).json()["total"] == 0
    mine = (await client.get(f"{API}/approvals", headers=ctx["dev_headers"])).json()
    assert mine["total"] == 1 and mine["items"][0]["can_decide"] is False


async def test_approver_cannot_approve_their_own_request(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    make_user: UserFactory,
    harness: Harness,
) -> None:
    response = await client.post(
        f"{API}/tools/{ctx['tool']['id']}/execute",
        json={"arguments": {"record_id": 2}},
        headers=admin,
    )
    assert response.status_code == 202  # admins are gated too
    approval_id = response.json()["approval_request_id"]
    listed = (await client.get(f"{API}/approvals/{approval_id}", headers=admin)).json()
    assert listed["can_decide"] is False
    assert (await decide(client, admin, approval_id)).status_code == 403
    assert harness.mock_state.calls == []

    second_admin, _ = await make_user("admin")
    assert (await decide(client, second_admin, approval_id)).json()["status"] == "executed"


@pytest.mark.parametrize("settings_overrides", [{"allow_self_approval": True}])
async def test_self_approval_can_be_enabled_by_configuration(
    client: httpx.AsyncClient, admin: dict[str, str], mock_server: dict[str, Any]
) -> None:
    delete = await tool_named(client, admin, "delete_record")
    response = await client.post(
        f"{API}/tools/{delete['id']}/execute", json={"arguments": {"record_id": 1}}, headers=admin
    )
    approved = await decide(client, admin, response.json()["approval_request_id"])
    assert approved.json()["status"] == "executed"


async def test_no_approval_is_created_for_an_operation_the_requester_cannot_run(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    make_user: UserFactory,
    container: Container,
) -> None:
    stranger_headers, _ = await make_user("developer")
    url = f"{API}/tools/{ctx['tool']['id']}/execute"
    unauthorized = await client.post(
        url, json={"arguments": {"record_id": 1}}, headers=stranger_headers
    )
    assert unauthorized.status_code == 403
    invalid = await client.post(
        url, json={"arguments": {"record_id": "one"}}, headers=ctx["dev_headers"]
    )
    assert invalid.status_code == 422
    async with container.db.session() as session:
        assert (await session.execute(select(ApprovalRequest))).scalars().all() == []


async def test_approval_does_not_bypass_authorization(
    client: httpx.AsyncClient, admin: dict[str, str], ctx: Ctx, harness: Harness
) -> None:
    """Permission is re-checked for the requester at execution time."""
    approval_id = await request_delete(client, ctx)
    await client.delete(f"{API}/users/{ctx['dev']['id']}/tools/{ctx['tool']['id']}", headers=admin)
    response = await decide(client, admin, approval_id)
    assert response.status_code == 200
    approval = response.json()
    assert approval["status"] == "failed"
    assert "not been granted this tool" in approval["result"]["error"]
    assert harness.mock_state.calls == []
    assert harness.mock_state.records == {1: "alpha", 2: "beta"}


async def test_approval_is_void_if_the_tool_definition_changed(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
) -> None:
    approval_id = await request_delete(client, ctx)
    async with container.db.session() as session:
        await session.execute(
            update(McpTool)
            .where(McpTool.id == uuid.UUID(ctx["tool"]["id"]))
            .values(schema_hash="0" * 64)
        )
        await session.commit()
    approval = (await decide(client, admin, approval_id)).json()
    assert approval["status"] == "failed"
    assert "differs from what was approved" in approval["result"]["error"]
    assert harness.mock_state.calls == []


async def approved_but_not_executed(
    client: httpx.AsyncClient, ctx: Ctx, container: Container
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Decide through the service only, leaving the approval unspent."""
    approval_id = uuid.UUID(await request_delete(client, ctx))
    async with container.db.session() as session:
        approver = (
            await session.execute(select(User).where(User.email == "admin@example.com"))
        ).scalar_one()
        service = ApprovalService(session, container.settings, container.audit)
        await service.decide(approver, approval_id, approve=True, comment=None)
    return approval_id, uuid.UUID(ctx["dev"]["id"]), uuid.UUID(ctx["tool"]["id"])


async def test_approval_is_bound_to_the_exact_arguments_and_requester(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
    make_user: UserFactory,
) -> None:
    approval_id, dev_id, tool_id = await approved_but_not_executed(client, ctx, container)
    executor = container.executor

    with pytest.raises(Forbidden, match="differs from what was approved"):
        await executor.execute(dev_id, tool_id, {"record_id": 2}, approval_request_id=approval_id)

    # Another user (even one with their own grant) cannot spend it.
    _, other = await make_user("developer")
    await grant(client, admin, other["id"], ctx["server"]["id"], ctx["tool"]["id"])
    with pytest.raises(Forbidden, match="does not belong to this operation"):
        await executor.execute(
            uuid.UUID(other["id"]), tool_id, {"record_id": 1}, approval_request_id=approval_id
        )
    # Nor can it be spent on a different tool.
    add = await tool_named(client, admin, "add")
    await grant(client, admin, ctx["dev"]["id"], ctx["server"]["id"], add["id"])
    with pytest.raises(Forbidden, match="does not belong to this operation"):
        await executor.execute(
            dev_id, uuid.UUID(add["id"]), {"a": 1, "b": 1}, approval_request_id=approval_id
        )
    with pytest.raises(Forbidden, match="not found"):
        await executor.execute(dev_id, tool_id, {"record_id": 1}, approval_request_id=uuid.uuid4())
    assert harness.mock_state.calls == []

    # The failed attempts did not consume it; the exact operation still works, once.
    result = await executor.execute(
        dev_id, tool_id, {"record_id": 1}, approval_request_id=approval_id
    )
    assert result.status == "success"
    with pytest.raises(Forbidden, match="not usable"):
        await executor.execute(dev_id, tool_id, {"record_id": 1}, approval_request_id=approval_id)
    assert harness.mock_state.calls == [("delete_record", {"record_id": 1})]


async def test_approval_is_single_use_under_concurrency(
    client: httpx.AsyncClient, ctx: Ctx, harness: Harness, container: Container
) -> None:
    approval_id, dev_id, tool_id = await approved_but_not_executed(client, ctx, container)
    outcomes = await asyncio.gather(
        *(
            container.executor.execute(
                dev_id, tool_id, {"record_id": 1}, approval_request_id=approval_id
            )
            for _ in range(5)
        ),
        return_exceptions=True,
    )
    assert sum(1 for o in outcomes if not isinstance(o, Exception)) == 1
    assert sum(1 for o in outcomes if isinstance(o, Forbidden)) == 4
    assert len(harness.mock_state.calls) == 1


async def test_pending_or_rejected_approval_cannot_be_spent(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
) -> None:
    dev_id, tool_id = uuid.UUID(ctx["dev"]["id"]), uuid.UUID(ctx["tool"]["id"])
    pending = uuid.UUID(await request_delete(client, ctx))
    with pytest.raises(Forbidden, match="status: pending"):
        await container.executor.execute(
            dev_id, tool_id, {"record_id": 1}, approval_request_id=pending
        )
    await decide(client, admin, str(pending), "reject")
    with pytest.raises(Forbidden, match="status: rejected"):
        await container.executor.execute(
            dev_id, tool_id, {"record_id": 1}, approval_request_id=pending
        )
    assert harness.mock_state.calls == []


async def test_concurrent_decisions_have_one_winner(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    make_user: UserFactory,
    harness: Harness,
) -> None:
    second_admin, _ = await make_user("admin")
    approval_id = await request_delete(client, ctx)
    responses = await asyncio.gather(
        decide(client, admin, approval_id),
        decide(client, second_admin, approval_id),
        decide(client, admin, approval_id, "reject"),
    )
    assert sorted(r.status_code for r in responses) == [200, 409, 409]
    assert len(harness.mock_state.calls) <= 1


async def test_expired_requests_cannot_be_approved(
    client: httpx.AsyncClient,
    admin: dict[str, str],
    ctx: Ctx,
    harness: Harness,
    container: Container,
) -> None:
    approval_id = await request_delete(client, ctx)
    async with container.db.session() as session:
        await session.execute(
            update(ApprovalRequest).values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await session.commit()
    response = await decide(client, admin, approval_id)
    assert response.status_code == 409 and "expired" in response.json()["error"]["message"]
    assert harness.mock_state.calls == []

    listed = (await client.get(f"{API}/approvals", headers=admin)).json()["items"][0]
    assert listed["status"] == "expired" and listed["can_decide"] is False
    async with container.db.session() as session:
        assert (await session.execute(select(WorkflowState))).scalar_one().status == "completed"


async def test_admin_can_remove_the_approval_requirement(
    client: httpx.AsyncClient, admin: dict[str, str], ctx: Ctx, harness: Harness
) -> None:
    await client.patch(
        f"{API}/tools/{ctx['tool']['id']}", json={"requires_approval": False}, headers=admin
    )
    response = await client.post(
        f"{API}/tools/{ctx['tool']['id']}/execute",
        json={"arguments": {"record_id": 1}},
        headers=ctx["dev_headers"],
    )
    assert response.status_code == 200 and response.json()["result"]["status"] == "success"
    # And a developer cannot change the policy themselves.
    denied = await client.patch(
        f"{API}/tools/{ctx['tool']['id']}",
        json={"requires_approval": False},
        headers=ctx["dev_headers"],
    )
    assert denied.status_code == 403


async def test_decisions_are_audited(
    client: httpx.AsyncClient, admin: dict[str, str], ctx: Ctx
) -> None:
    approval_id = await request_delete(client, ctx)
    await decide(client, admin, approval_id)
    logs = (await client.get(f"{API}/audit-logs", params={"limit": 200}, headers=admin)).json()[
        "items"
    ]
    by_action = {entry["action"]: entry for entry in logs}
    assert by_action["approval.requested"]["actor_email"] == ctx["dev"]["email"]
    assert by_action["approval.decided"]["actor_email"] == "admin@example.com"
    assert by_action["approval.decided"]["details"]["decision"] == "approved"
    assert by_action["approval.decided"]["resource_id"] == approval_id


async def test_overdue_requests_expire_without_anyone_looking(
    client: httpx.AsyncClient, ctx: Ctx, harness: Harness, container: Container
) -> None:
    """The background sweep expires the request and closes its workflow."""
    await request_delete(client, ctx)
    async with container.db.session() as session:
        await session.execute(
            update(ApprovalRequest).values(expires_at=utcnow() - timedelta(seconds=1))
        )
        await session.commit()

    async def state() -> tuple[str, str]:
        async with container.db.session() as session:
            approval = (await session.execute(select(ApprovalRequest))).scalar_one()
            workflow = (await session.execute(select(WorkflowState))).scalar_one()
            return approval.status, workflow.status

    async with asyncio.timeout(10):
        while await state() != ("expired", "completed"):
            await asyncio.sleep(0.05)
    assert harness.mock_state.calls == []


async def test_pending_approval_survives_a_gateway_restart_on_durable_storage(
    settings: Any, harness: Harness, tmp_path: Any
) -> None:
    """With the in-memory checkpointer (tests) the paused graph is lost on
    restart; what must hold is that nothing executes and the request can no
    longer be turned into an execution. The durable path is covered against
    PostgreSQL in test_postgres.py."""
    from conftest import ADMIN_EMAIL, ADMIN_PASSWORD, login

    from app.main import create_app

    async def session_for(app: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        )

    first = create_app(settings, harness.overrides())
    async with first.router.lifespan_context(first):
        async with await session_for(first) as c:
            admin = await login(c, ADMIN_EMAIL, ADMIN_PASSWORD)
            created = await c.post(
                f"{API}/servers",
                json={"name": "mock", "transport": "stdio", "config": {"command": "python"}},
                headers=admin,
            )
            await c.post(f"{API}/servers/{created.json()['id']}/connect", headers=admin)
            delete = await tool_named(c, admin, "delete_record")
            second_admin = await c.post(
                f"{API}/users",
                json={
                    "email": "second@example.com",
                    "password": "another-password-1",
                    "role": "admin",
                },
                headers=admin,
            )
            assert second_admin.status_code == 201
            pending = await c.post(
                f"{API}/tools/{delete['id']}/execute",
                json={"arguments": {"record_id": 1}},
                headers=admin,
            )
            approval_id = pending.json()["approval_request_id"]

    second = create_app(settings, harness.overrides())
    async with second.router.lifespan_context(second):
        async with await session_for(second) as c:
            approver = await login(c, "second@example.com", "another-password-1")
            response = await c.post(
                f"{API}/approvals/{approval_id}/approve", json={}, headers=approver
            )
            assert response.status_code == 200
            # Approved on record, but the in-memory graph is gone: not executed.
            assert response.json()["status"] in ("approved", "failed")
    assert harness.mock_state.calls == []
    assert harness.mock_state.records == {1: "alpha", 2: "beta"}
