"""Approval requests: creation, decision, and single-use consumption."""

import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import Conflict, Forbidden, NotFound
from app.core.rbac import Permission
from app.core.security import sha256_hex
from app.database.base import utcnow
from app.database.session import Database
from app.models import ApprovalRequest, ApprovalStatus, McpTool, User
from app.services.audit_service import AuditService


def compute_operation_digest(
    tool_id: uuid.UUID, schema_hash: str, arguments: dict[str, Any], requester_id: uuid.UUID
) -> str:
    """Binds an approval to one exact operation.

    Includes the tool's definition hash, so an approval given for one version of
    a tool cannot be spent on a tool whose description or schema changed since.
    """
    return sha256_hex(
        {
            "tool_id": str(tool_id),
            "schema_hash": schema_hash,
            "arguments": arguments,
            "requester_id": str(requester_id),
        }
    )


async def consume_approval(
    session: AsyncSession,
    approval_id: uuid.UUID,
    user: User,
    tool: McpTool,
    arguments: dict[str, Any],
) -> ApprovalRequest:
    """Verify an approval covers exactly this operation and spend it.

    Called by the executor, in the executor's transaction, immediately before
    the tool call. Raises ``Forbidden`` if anything does not match.
    """
    approval = await session.get(ApprovalRequest, approval_id)
    if approval is None:
        raise Forbidden("Approval request not found")
    if approval.requester_id != user.id or approval.tool_id != tool.id:
        raise Forbidden("Approval does not belong to this operation")
    expected = compute_operation_digest(tool.id, tool.schema_hash, arguments, user.id)
    if approval.operation_digest != expected:
        raise Forbidden(
            "The operation differs from what was approved (arguments or tool definition changed)"
        )
    # The conditional update is what makes an approval single-use: of two
    # concurrent executions presenting it, only one matches status=approved.
    result = await session.execute(
        update(ApprovalRequest)
        .where(ApprovalRequest.id == approval_id, ApprovalRequest.status == ApprovalStatus.APPROVED)
        .values(status=ApprovalStatus.EXECUTED)
    )
    if not result.rowcount:  # type: ignore[attr-defined]
        raise Forbidden(f"Approval is not usable (status: {approval.status})")
    return approval


async def record_approval_outcome(
    db: Database,
    approval_id: uuid.UUID,
    *,
    status: ApprovalStatus | None,
    execution_id: uuid.UUID | None,
    result: dict[str, Any] | None,
) -> None:
    values: dict[str, Any] = {"execution_id": execution_id, "result": result}
    if status is not None:
        values["status"] = status
    async with db.session() as session:
        await session.execute(
            update(ApprovalRequest).where(ApprovalRequest.id == approval_id).values(**values)
        )
        await session.commit()


class ApprovalService:
    def __init__(self, session: AsyncSession, settings: Settings, audit: AuditService) -> None:
        self._s = session
        self._settings = settings
        self._audit = audit

    async def create(
        self,
        requester: User,
        tool: McpTool,
        arguments: dict[str, Any],
        *,
        source: str,
        thread_id: str,
    ) -> ApprovalRequest:
        approval = ApprovalRequest(
            requester_id=requester.id,
            requester_email=requester.email,
            tool_id=tool.id,
            server_id=tool.server_id,
            tool_name=tool.name,
            server_name=tool.server.name,
            arguments=arguments,
            operation_digest=compute_operation_digest(
                tool.id, tool.schema_hash, arguments, requester.id
            ),
            source=source,
            expires_at=utcnow() + timedelta(minutes=self._settings.approval_ttl_minutes),
            workflow_thread_id=thread_id,
        )
        self._s.add(approval)
        await self._s.flush()
        await self._audit.record(
            "approval.requested",
            actor=requester,
            resource_type="approval",
            resource_id=approval.id,
            details={"tool": tool.name, "server": tool.server.name, "source": source},
            session=self._s,
        )
        await self._s.commit()
        return approval

    @staticmethod
    def _sees_all(viewer: User) -> bool:
        return viewer.has_permission(Permission.APPROVALS_DECIDE)

    async def get(self, viewer: User, approval_id: uuid.UUID) -> ApprovalRequest:
        approval = await self._s.get(ApprovalRequest, approval_id)
        # Same answer for "does not exist" and "not yours": no existence oracle.
        if approval is None or not (self._sees_all(viewer) or approval.requester_id == viewer.id):
            raise NotFound("Approval request not found")
        return approval

    async def list_requests(
        self, viewer: User, *, status: str | None, limit: int, offset: int
    ) -> tuple[Sequence[ApprovalRequest], int]:
        await self.expire_overdue()
        stmt = select(ApprovalRequest)
        if not self._sees_all(viewer):
            stmt = stmt.where(ApprovalRequest.requester_id == viewer.id)
        if status:
            stmt = stmt.where(ApprovalRequest.status == status)
        total = await self._s.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        result = await self._s.execute(
            stmt.order_by(ApprovalRequest.created_at.desc()).limit(limit).offset(offset)
        )
        return result.scalars().all(), total

    async def expire_overdue(self) -> None:
        """Mark pending requests past their deadline as expired."""
        await self._s.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.status == ApprovalStatus.PENDING,
                ApprovalRequest.expires_at <= utcnow(),
            )
            .values(status=ApprovalStatus.EXPIRED)
        )
        await self._s.commit()

    async def decide(
        self, approver: User, approval_id: uuid.UUID, *, approve: bool, comment: str | None
    ) -> ApprovalRequest:
        if not approver.has_permission(Permission.APPROVALS_DECIDE):
            raise Forbidden("Missing permission: approvals:decide")
        approval = await self._s.get(ApprovalRequest, approval_id)
        if approval is None:
            raise NotFound("Approval request not found")

        if approval.requester_id == approver.id and not self._settings.allow_self_approval:
            await self._audit.record(
                "approval.decided",
                actor=approver,
                resource_type="approval",
                resource_id=approval.id,
                outcome="denied",
                details={"reason": "self-approval"},
                session=self._s,
            )
            await self._s.commit()
            raise Forbidden("You cannot decide your own approval request")

        now = utcnow()
        if approval.status == ApprovalStatus.PENDING and approval.expires_at <= now:
            await self.expire_overdue()
            raise Conflict("Approval request has expired")
        if approval.status != ApprovalStatus.PENDING:
            raise Conflict(f"Approval request is already {approval.status}")

        new_status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
        result = await self._s.execute(
            update(ApprovalRequest)
            .where(
                ApprovalRequest.id == approval_id,
                ApprovalRequest.status == ApprovalStatus.PENDING,
            )
            .values(
                status=new_status,
                decided_by=approver.id,
                decided_by_email=approver.email,
                decided_at=now,
                decision_comment=comment,
            )
        )
        if not result.rowcount:  # type: ignore[attr-defined]
            await self._s.rollback()
            raise Conflict("Approval request was decided by someone else")
        await self._audit.record(
            "approval.decided",
            actor=approver,
            resource_type="approval",
            resource_id=approval.id,
            details={"decision": new_status, "tool": approval.tool_name},
            session=self._s,
        )
        await self._s.commit()
        await self._s.refresh(approval)
        return approval
