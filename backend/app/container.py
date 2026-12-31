"""Composition root: builds the long-lived services and wires them together."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass

from opentelemetry.sdk.metrics.export import MetricReader

from app.agents.checkpointer import open_checkpointer
from app.agents.llm import LlmFactory, default_llm_factory
from app.core.config import Settings
from app.core.logging import get_logger
from app.core.security import SecretBox
from app.core.telemetry import Telemetry
from app.database.session import Database
from app.services.audit_service import AuditService
from app.services.auth_service import bootstrap_admin, sync_rbac
from app.services.connection_runtime import ConnectionRuntime
from app.services.mcp_client_manager import ClientFactory, McpClientManager
from app.services.rate_limiter import MemoryRateLimiter, RateLimiter, RedisRateLimiter
from app.services.tool_discovery import DiscoveryService
from app.services.tool_executor import ToolExecutor
from app.services.workflow_service import WorkflowService

logger = get_logger(__name__)


@dataclass
class Overrides:
    """Seams for tests: substitute the pieces that reach outside the process."""

    client_factory: ClientFactory | None = None
    llm_factory: LlmFactory | None = None
    rate_limiter: RateLimiter | None = None
    metric_reader: MetricReader | None = None


@dataclass
class Container:
    settings: Settings
    db: Database
    secret_box: SecretBox
    telemetry: Telemetry
    rate_limiter: RateLimiter
    audit: AuditService
    manager: McpClientManager
    discovery: DiscoveryService
    runtime: ConnectionRuntime
    executor: ToolExecutor
    workflows: WorkflowService


async def _sweep_approvals(workflows: WorkflowService, interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await workflows.sweep_expired()
        except Exception:
            # Keep sweeping: one bad pass (say, a database blip) must not end it.
            logger.exception("approval_sweep_failed")


async def _cancel(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


@asynccontextmanager
async def build_container(
    settings: Settings, telemetry: Telemetry, overrides: Overrides | None = None
) -> AsyncIterator[Container]:
    overrides = overrides or Overrides()
    async with AsyncExitStack() as stack:
        db = Database(settings.database_url.get_secret_value())
        stack.push_async_callback(db.dispose)

        rate_limiter = overrides.rate_limiter or (
            RedisRateLimiter.from_url(settings.redis_url.get_secret_value())
            if settings.rate_limit_backend == "redis"
            else MemoryRateLimiter()
        )
        stack.push_async_callback(rate_limiter.close)

        audit = AuditService(db)
        manager = McpClientManager(settings, client_factory=overrides.client_factory)
        # Registered before anything can connect, and unwound before the
        # database is disposed: closing connections still writes status rows.
        stack.push_async_callback(manager.shutdown)
        discovery = DiscoveryService(
            db, manager, audit, timeout=settings.mcp_connect_timeout_seconds
        )
        secret_box = SecretBox(settings)
        runtime = ConnectionRuntime(settings, db, manager, discovery, secret_box)
        executor = ToolExecutor(settings, db, manager, audit, rate_limiter, telemetry)
        telemetry.observe_active_connections(manager.active_connection_count)

        checkpointer = await stack.enter_async_context(open_checkpointer(settings))
        workflows = WorkflowService(
            settings,
            db,
            executor,
            audit,
            telemetry,
            checkpointer,
            overrides.llm_factory or default_llm_factory,
        )

        async with db.session() as session:
            await sync_rbac(session)
            await bootstrap_admin(session, settings)
        await executor.fail_stale_running()
        await workflows.fail_interrupted_runs()
        await runtime.reset_stale_statuses()
        if settings.mcp_autoconnect_on_startup:
            await runtime.start_enabled_servers()

        sweeper = asyncio.create_task(
            _sweep_approvals(workflows, settings.approval_sweep_interval_seconds),
            name="approval-sweeper",
        )
        stack.push_async_callback(_cancel, sweeper)

        yield Container(
            settings=settings,
            db=db,
            secret_box=secret_box,
            telemetry=telemetry,
            rate_limiter=rate_limiter,
            audit=audit,
            manager=manager,
            discovery=discovery,
            runtime=runtime,
            executor=executor,
            workflows=workflows,
        )
        logger.info("gateway_stopping")
