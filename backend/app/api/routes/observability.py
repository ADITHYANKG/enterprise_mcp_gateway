from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select

from app.api.deps import ContainerDep, PaginationDep, SessionDep, require
from app.core.rbac import Permission
from app.models import AuditLog, User
from app.schemas.activity import AgentRunOut, AgentRunRequest, AuditLogOut, MetricsOut
from app.schemas.common import Page
from app.services.metrics_service import MetricsService

router = APIRouter()


@router.get("/metrics/summary", response_model=MetricsOut, tags=["observability"])
async def metrics_summary(
    _: Annotated[User, Depends(require(Permission.METRICS_READ))],
    session: SessionDep,
    container: ContainerDep,
) -> MetricsOut:
    summary = await MetricsService(session, container.manager).summary()
    return MetricsOut.model_validate(asdict(summary))


@router.get("/audit-logs", response_model=Page[AuditLogOut], tags=["observability"])
async def list_audit_logs(
    _: Annotated[User, Depends(require(Permission.AUDIT_READ))],
    session: SessionDep,
    page: PaginationDep,
    action: Annotated[str | None, Query(max_length=64)] = None,
    outcome: Annotated[str | None, Query(max_length=16)] = None,
) -> Page[AuditLogOut]:
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if outcome:
        stmt = stmt.where(AuditLog.outcome == outcome)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = await session.execute(
        stmt.order_by(AuditLog.created_at.desc()).limit(page.limit).offset(page.offset)
    )
    return Page(
        items=[AuditLogOut.model_validate(r) for r in rows.scalars()],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


AgentUser = Annotated[User, Depends(require(Permission.AGENT_RUN))]


@router.post("/agent/runs", response_model=AgentRunOut, tags=["agent"])
async def run_agent(body: AgentRunRequest, user: AgentUser, container: ContainerDep) -> AgentRunOut:
    """Ask the agent to carry out a request using the tools the caller may use.

    Returns when the agent finishes, or pauses with ``awaiting_approval``.
    """
    return AgentRunOut.model_validate(
        asdict(await container.workflows.run_agent(user, body.message))
    )


@router.get("/agent/runs/{thread_id}", response_model=AgentRunOut, tags=["agent"])
async def get_agent_run(thread_id: str, user: AgentUser, container: ContainerDep) -> AgentRunOut:
    return AgentRunOut.model_validate(
        asdict(await container.workflows.get_agent_run(user, thread_id))
    )
