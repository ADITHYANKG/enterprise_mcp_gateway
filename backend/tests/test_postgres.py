"""Tests that need real services. Skipped unless configured:

    GATEWAY_TEST_DATABASE_URL=postgresql+asyncpg://user:pw@127.0.0.1:5432/gateway_test
    GATEWAY_TEST_REDIS_URL=redis://127.0.0.1:6379/15      (optional)

The database is wiped (schema dropped and re-created) for every test: point
this at a throwaway database only.
"""

import asyncio
import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    API,
    PASSWORD,
    POSTGRES_URL,
    Harness,
    grant,
    login,
    make_settings,
    requires_postgres,
    tool_named,
)
from fastapi import FastAPI
from langchain_core.messages import AIMessage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import Settings
from app.core.errors import Forbidden
from app.main import create_app

pytestmark = requires_postgres
BACKEND = Path(__file__).parent.parent
REDIS_URL = os.environ.get("GATEWAY_TEST_REDIS_URL")


@pytest.fixture
async def pg_settings() -> Settings:
    assert POSTGRES_URL is not None
    if not POSTGRES_URL.rsplit("/", 1)[-1].split("?")[0].endswith("_test"):
        pytest.fail("refusing to wipe a database whose name does not end in _test")
    engine = create_async_engine(POSTGRES_URL)
    async with engine.begin() as connection:
        await connection.execute(text("DROP SCHEMA public CASCADE"))
        await connection.execute(text("CREATE SCHEMA public"))
    await engine.dispose()
    # The schema is built by the real migrations, not by create_all.
    migrated = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "-x", f"db_url={POSTGRES_URL}", "upgrade", "head"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
    )
    assert migrated.returncode == 0, migrated.stderr
    return make_settings(POSTGRES_URL, checkpointer_backend="postgres")


@asynccontextmanager
async def running(settings: Settings, harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    app: FastAPI = create_app(settings, harness.overrides())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            client.app = app  # type: ignore[attr-defined]
            yield client


async def setup_gateway(client: httpx.AsyncClient) -> dict[str, Any]:
    """Register the mock server and create a developer who may delete records."""
    admin = await login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    created = await client.post(
        f"{API}/servers",
        json={"name": "mock", "transport": "stdio", "config": {"command": "python"}},
        headers=admin,
    )
    assert created.status_code == 201, created.text
    server = (
        await client.post(f"{API}/servers/{created.json()['id']}/connect", headers=admin)
    ).json()
    assert server["health_status"] == "connected"
    email = f"dev-{uuid.uuid4().hex[:8]}@example.com"
    dev = (
        await client.post(
            f"{API}/users",
            json={"email": email, "password": PASSWORD, "role": "developer"},
            headers=admin,
        )
    ).json()
    delete = await tool_named(client, admin, "delete_record")
    add = await tool_named(client, admin, "add")
    await grant(client, admin, dev["id"], server["id"], delete["id"], add["id"])
    return {
        "admin": admin,
        "dev": dev,
        "dev_headers": await login(client, email, PASSWORD),
        "delete": delete,
        "add": add,
        "server": server,
    }


async def test_migrated_schema_has_no_drift_with_checkpointer_tables_present(
    pg_settings: Settings, harness: Harness
) -> None:
    async with running(pg_settings, harness):
        pass  # start-up creates the checkpointer's own tables
    check = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "-x", f"db_url={POSTGRES_URL}", "check"],
        cwd=BACKEND,
        capture_output=True,
        text=True,
    )
    assert check.returncode == 0, check.stdout + check.stderr


async def test_full_flow_on_postgres(pg_settings: Settings, harness: Harness) -> None:
    async with running(pg_settings, harness) as client:
        ctx = await setup_gateway(client)
        executed = await client.post(
            f"{API}/tools/{ctx['add']['id']}/execute",
            json={"arguments": {"a": 2, "b": 3}},
            headers=ctx["dev_headers"],
        )
        assert executed.status_code == 200 and executed.json()["result"]["status"] == "success"
        invalid = await client.post(
            f"{API}/tools/{ctx['add']['id']}/execute",
            json={"arguments": {"a": "x"}},
            headers=ctx["dev_headers"],
        )
        assert invalid.status_code == 422
        # Case-insensitive, wildcard-safe search behaves the same as on SQLite.
        found = await client.get(f"{API}/tools", params={"search": "DELETE"}, headers=ctx["admin"])
        assert [t["name"] for t in found.json()["items"]] == ["delete_record"]
        assert (
            await client.get(f"{API}/tools", params={"search": "%"}, headers=ctx["admin"])
        ).json()["total"] == 0
        metrics = (await client.get(f"{API}/metrics/summary", headers=ctx["admin"])).json()
        assert metrics["total_executions"] == 1 and metrics["denied_executions"] == 1
        rows = (await client.get(f"{API}/executions", headers=ctx["dev_headers"])).json()
        assert rows["total"] == 2
        assert (await client.get("/health/ready")).json()["status"] == "ready"


async def test_pending_approval_survives_a_restart(pg_settings: Settings, harness: Harness) -> None:
    """The paused workflow lives in PostgreSQL: a new process resumes it."""
    async with running(pg_settings, harness) as client:
        ctx = await setup_gateway(client)
        pending = await client.post(
            f"{API}/tools/{ctx['delete']['id']}/execute",
            json={"arguments": {"record_id": 1}},
            headers=ctx["dev_headers"],
        )
        assert pending.status_code == 202
        approval_id = pending.json()["approval_request_id"]
    assert harness.mock_state.calls == []

    # A brand new application instance (new pools, new graph objects).
    async with running(pg_settings, harness) as client:
        admin = await login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
        listed = (await client.get(f"{API}/approvals/{approval_id}", headers=admin)).json()
        assert listed["status"] == "pending" and listed["arguments"] == {"record_id": 1}
        approved = await client.post(
            f"{API}/approvals/{approval_id}/approve", json={}, headers=admin
        )
        assert approved.status_code == 200, approved.text
        body = approved.json()
        assert body["status"] == "executed" and body["result"]["status"] == "success"
    assert harness.mock_state.calls == [("delete_record", {"record_id": 1})]
    assert harness.mock_state.records == {2: "beta"}


async def test_paused_agent_run_survives_a_restart(pg_settings: Settings, harness: Harness) -> None:
    harness.llm.script = [
        AIMessage(
            content="",
            tool_calls=[{"name": "mock__delete_record", "args": {"record_id": 2}, "id": "c1"}],
        ),
        AIMessage(content="Record 2 is gone."),
    ]
    async with running(pg_settings, harness) as client:
        ctx = await setup_gateway(client)
        run = (
            await client.post(
                f"{API}/agent/runs", json={"message": "delete 2"}, headers=ctx["dev_headers"]
            )
        ).json()
        assert run["status"] == "awaiting_approval"
        approval_id, thread_id = run["pending_approval_ids"][0], run["thread_id"]
        email = ctx["dev"]["email"]

    async with running(pg_settings, harness) as client:
        admin = await login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
        approved = await client.post(
            f"{API}/approvals/{approval_id}/approve", json={}, headers=admin
        )
        assert approved.json()["status"] == "executed"
        dev_headers = await login(client, email, PASSWORD)
        final = (await client.get(f"{API}/agent/runs/{thread_id}", headers=dev_headers)).json()
        assert final["status"] == "completed" and final["output"] == "Record 2 is gone."
        assert [m["role"] for m in final["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert harness.mock_state.records == {1: "alpha"}


async def test_approval_is_single_use_under_real_concurrency(
    pg_settings: Settings, harness: Harness
) -> None:
    from sqlalchemy import select

    from app.models import User
    from app.services.approval_service import ApprovalService

    async with running(pg_settings, harness) as client:
        ctx = await setup_gateway(client)
        container = client.app.state.container  # type: ignore[attr-defined]
        pending = await client.post(
            f"{API}/tools/{ctx['delete']['id']}/execute",
            json={"arguments": {"record_id": 1}},
            headers=ctx["dev_headers"],
        )
        approval_id = uuid.UUID(pending.json()["approval_request_id"])
        async with container.db.session() as session:
            approver = (
                await session.execute(select(User).where(User.email == ADMIN_EMAIL))
            ).scalar_one()
            await ApprovalService(session, container.settings, container.audit).decide(
                approver, approval_id, approve=True, comment=None
            )
        outcomes = await asyncio.gather(
            *(
                container.executor.execute(
                    uuid.UUID(ctx["dev"]["id"]),
                    uuid.UUID(ctx["delete"]["id"]),
                    {"record_id": 1},
                    approval_request_id=approval_id,
                )
                for _ in range(8)
            ),
            return_exceptions=True,
        )
        assert sum(1 for o in outcomes if not isinstance(o, Exception)) == 1
        assert sum(1 for o in outcomes if isinstance(o, Forbidden)) == 7
    assert len(harness.mock_state.calls) == 1


async def test_concurrent_decisions_and_refreshes_have_one_winner(
    pg_settings: Settings, harness: Harness
) -> None:
    async with running(pg_settings, harness) as client:
        ctx = await setup_gateway(client)
        second = await client.post(
            f"{API}/users",
            json={"email": "second@example.com", "password": PASSWORD, "role": "admin"},
            headers=ctx["admin"],
        )
        assert second.status_code == 201
        second_admin = await login(client, "second@example.com", PASSWORD)
        pending = await client.post(
            f"{API}/tools/{ctx['delete']['id']}/execute",
            json={"arguments": {"record_id": 1}},
            headers=ctx["dev_headers"],
        )
        approval_id = pending.json()["approval_request_id"]
        responses = await asyncio.gather(
            client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=ctx["admin"]),
            client.post(f"{API}/approvals/{approval_id}/approve", json={}, headers=second_admin),
            client.post(f"{API}/approvals/{approval_id}/reject", json={}, headers=ctx["admin"]),
        )
        assert sorted(r.status_code for r in responses) == [200, 409, 409]
        assert len(harness.mock_state.calls) <= 1

        tokens = (
            await client.post(
                f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD}
            )
        ).json()
        refreshes = await asyncio.gather(
            *(
                client.post(f"{API}/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
                for _ in range(6)
            )
        )
        assert [r.status_code for r in refreshes].count(200) <= 1


async def test_many_concurrent_executions_do_not_exhaust_the_pool(
    pg_settings: Settings, harness: Harness
) -> None:
    async with running(pg_settings, harness) as client:
        ctx = await setup_gateway(client)
        responses = await asyncio.gather(
            *(
                client.post(
                    f"{API}/tools/{ctx['add']['id']}/execute",
                    json={"arguments": {"a": i, "b": i}},
                    headers=ctx["dev_headers"],
                )
                for i in range(40)
            )
        )
        assert [r.status_code for r in responses] == [200] * 40
        assert {r.json()["result"]["content"][0]["text"] for r in responses} == {
            str(2 * i) for i in range(40)
        }


@pytest.mark.skipif(not REDIS_URL, reason="set GATEWAY_TEST_REDIS_URL to run Redis tests")
async def test_redis_rate_limiter_against_a_real_server() -> None:
    from app.services.rate_limiter import RedisRateLimiter

    assert REDIS_URL is not None
    limiter = RedisRateLimiter.from_url(REDIS_URL)
    key = f"test:{uuid.uuid4().hex}"
    try:
        await limiter.ping()
        results = [await limiter.hit(key, 3, 30) for _ in range(5)]
        assert [r.allowed for r in results] == [True, True, True, False, False]
        assert 0 < results[-1].retry_after <= 30
        # Concurrent hits are counted exactly (atomic increment).
        burst_key = f"test:{uuid.uuid4().hex}"
        burst = await asyncio.gather(*(limiter.hit(burst_key, 10, 30) for _ in range(25)))
        assert sum(1 for r in burst if r.allowed) == 10
    finally:
        await limiter.close()


@pytest.mark.skipif(not REDIS_URL, reason="set GATEWAY_TEST_REDIS_URL to run Redis tests")
async def test_login_rate_limit_with_redis_backend(pg_settings: Settings, harness: Harness) -> None:
    from redis.asyncio import Redis

    assert REDIS_URL is not None
    redis = Redis.from_url(REDIS_URL)
    await redis.flushdb()
    await redis.aclose()
    settings = pg_settings.model_copy(
        update={
            "rate_limit_backend": "redis",
            "redis_url": type(pg_settings.redis_url)(REDIS_URL),
            "rate_limit_login_per_minute": 3,
        }
    )
    async with running(settings, harness) as client:
        statuses = [
            (
                await client.post(
                    f"{API}/auth/login", json={"email": ADMIN_EMAIL, "password": "wrong-password"}
                )
            ).status_code
            for _ in range(5)
        ]
        assert statuses == [401, 401, 401, 429, 429]
        assert (await client.get("/health/ready")).json()["checks"]["rate_limiter"] == "ok"
