import uuid
from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import ContainerDep, PaginationDep, SessionDep, require
from app.core.rbac import Permission
from app.models import ApprovalRequest, ApprovalStatus, User
from app.schemas.activity import ApprovalDecision, ApprovalOut
from app.schemas.common import Page
from app.services.approval_service import ApprovalService

router = APIRouter(prefix="/approvals", tags=["approvals"])

Reader = Annotated[User, Depends(require(Permission.APPROVALS_READ))]
Decider = Annotated[User, Depends(require(Permission.APPROVALS_DECIDE))]


def get_approvals(session: SessionDep, container: ContainerDep) -> ApprovalService:
    return ApprovalService(session, container.settings, container.audit)


ApprovalsDep = Annotated[ApprovalService, Depends(get_approvals)]


def _out(approval: ApprovalRequest, viewer: User, *, allow_self: bool) -> ApprovalOut:
    out = ApprovalOut.model_validate(approval)
    out.can_decide = (
        approval.status == ApprovalStatus.PENDING
        and viewer.has_permission(Permission.APPROVALS_DECIDE)
        and (allow_self or approval.requester_id != viewer.id)
    )
    return out


@router.get("", response_model=Page[ApprovalOut])
async def list_approvals(
    user: Reader,
    service: ApprovalsDep,
    container: ContainerDep,
    page: PaginationDep,
    status: str | None = None,
) -> Page[ApprovalOut]:
    """Approvers see every request; everyone else sees the ones they raised."""
    approvals, total = await service.list_requests(
        user, status=status, limit=page.limit, offset=page.offset
    )
    # Listing expires overdue requests; let their workflows finish as rejected.
    await container.workflows.resume_expired()
    allow_self = container.settings.allow_self_approval
    return Page(
        items=[_out(a, user, allow_self=allow_self) for a in approvals],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get("/{approval_id}", response_model=ApprovalOut)
async def get_approval(
    approval_id: uuid.UUID, user: Reader, service: ApprovalsDep, container: ContainerDep
) -> ApprovalOut:
    approval = await service.get(user, approval_id)
    return _out(approval, user, allow_self=container.settings.allow_self_approval)


async def _decide(
    approval_id: uuid.UUID,
    body: ApprovalDecision,
    approver: User,
    service: ApprovalService,
    session: SessionDep,
    container: ContainerDep,
    *,
    approve: bool,
) -> ApprovalOut:
    approval = await service.decide(approver, approval_id, approve=approve, comment=body.comment)
    # The decision is committed. Resuming the workflow executes the operation
    # (if approved) through the executor, which re-checks everything.
    await container.workflows.resume_after_decision(approval)
    await session.refresh(approval)
    return _out(approval, approver, allow_self=container.settings.allow_self_approval)


@router.post("/{approval_id}/approve", response_model=ApprovalOut)
async def approve(
    approval_id: uuid.UUID,
    body: ApprovalDecision,
    approver: Decider,
    service: ApprovalsDep,
    session: SessionDep,
    container: ContainerDep,
) -> ApprovalOut:
    """Approve and execute. The response carries the execution result."""
    return await _decide(approval_id, body, approver, service, session, container, approve=True)


@router.post("/{approval_id}/reject", response_model=ApprovalOut)
async def reject(
    approval_id: uuid.UUID,
    body: ApprovalDecision,
    approver: Decider,
    service: ApprovalsDep,
    session: SessionDep,
    container: ContainerDep,
) -> ApprovalOut:
    return await _decide(approval_id, body, approver, service, session, container, approve=False)
