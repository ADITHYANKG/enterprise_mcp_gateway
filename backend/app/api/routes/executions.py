import uuid
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import func, select

from app.api.deps import PaginationDep, SessionDep, require
from app.core.errors import NotFound
from app.core.rbac import Permission
from app.models import ToolExecution, User
from app.schemas.activity import ExecutionOut
from app.schemas.common import Page

router = APIRouter(prefix="/executions", tags=["executions"])

Reader = Annotated[User, Depends(require(Permission.EXECUTIONS_READ))]


@router.get("", response_model=Page[ExecutionOut])
async def list_executions(
    user: Reader,
    session: SessionDep,
    page: PaginationDep,
    status: str | None = None,
    server_id: uuid.UUID | None = None,
    tool_id: uuid.UUID | None = None,
) -> Page[ExecutionOut]:
    """Execution history. Users see their own; ``executions:read_all`` sees everyone's."""
    stmt = select(ToolExecution)
    if not user.has_permission(Permission.EXECUTIONS_READ_ALL):
        stmt = stmt.where(ToolExecution.user_id == user.id)
    if status:
        stmt = stmt.where(ToolExecution.status == status)
    if server_id:
        stmt = stmt.where(ToolExecution.server_id == server_id)
    if tool_id:
        stmt = stmt.where(ToolExecution.tool_id == tool_id)
    total = await session.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = await session.execute(
        stmt.order_by(ToolExecution.started_at.desc()).limit(page.limit).offset(page.offset)
    )
    return Page(
        items=[ExecutionOut.model_validate(e) for e in rows.scalars()],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{execution_id}", response_model=ExecutionOut)
async def get_execution(execution_id: uuid.UUID, user: Reader, session: SessionDep) -> ExecutionOut:
    execution = await session.get(ToolExecution, execution_id)
    visible = execution is not None and (
        execution.user_id == user.id or user.has_permission(Permission.EXECUTIONS_READ_ALL)
    )
    if execution is None or not visible:
        raise NotFound("Execution not found")
    return ExecutionOut.model_validate(execution)
