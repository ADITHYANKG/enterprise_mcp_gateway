import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Float, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, JSONType, Timestamps, UTCDateTime, UUIDPrimaryKey, utcnow


class ExecutionStatus(StrEnum):
    RUNNING = "running"
    SUCCESS = "success"
    ERROR = "error"  # the tool ran and reported an error, or the server failed
    TIMEOUT = "timeout"
    DENIED = "denied"
    INVALID = "invalid"  # arguments failed schema validation


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"  # decided, not yet executed
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTED = "executed"  # approval consumed; terminal
    FAILED = "failed"  # approved, but execution was refused or failed


class WorkflowStatus(StrEnum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"


class ToolExecution(UUIDPrimaryKey, Base):
    __tablename__ = "tool_executions"
    __table_args__ = (
        Index("ix_tool_executions_user_started", "user_id", "started_at"),
        Index("ix_tool_executions_server_started", "server_id", "started_at"),
        Index("ix_tool_executions_status", "status"),
        Index("ix_tool_executions_started_at", "started_at"),
    )

    # History outlives the things it refers to: SET NULL plus denormalised names.
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    tool_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mcp_tools.id", ondelete="SET NULL")
    )
    server_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="SET NULL")
    )
    user_email: Mapped[str] = mapped_column(String(320))
    tool_name: Mapped[str] = mapped_column(String(255))
    server_name: Mapped[str] = mapped_column(String(100))
    source: Mapped[str] = mapped_column(String(16), default="api")  # api | agent | approval
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)  # redacted
    status: Mapped[str] = mapped_column(String(16), default=ExecutionStatus.RUNNING)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    duration_ms: Mapped[float | None] = mapped_column(Float, default=None)
    approval_request_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("approval_requests.id", ondelete="SET NULL"), default=None
    )
    request_id: Mapped[str | None] = mapped_column(String(64), default=None)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)


class ApprovalRequest(UUIDPrimaryKey, Base):
    __tablename__ = "approval_requests"
    __table_args__ = (Index("ix_approval_requests_status_created", "status", "created_at"),)

    requester_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    tool_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mcp_tools.id", ondelete="SET NULL")
    )
    server_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="SET NULL")
    )
    requester_email: Mapped[str] = mapped_column(String(320))
    tool_name: Mapped[str] = mapped_column(String(255))
    server_name: Mapped[str] = mapped_column(String(100))
    # Exact arguments proposed. Shown to the approver, so stored unredacted;
    # readable only with approvals:* permissions or by the requester.
    arguments: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    # SHA-256 over (tool_id, schema_hash, arguments, requester_id).
    operation_digest: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16), default="api")
    status: Mapped[str] = mapped_column(String(16), default=ApprovalStatus.PENDING)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    decided_by_email: Mapped[str | None] = mapped_column(String(320), default=None)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    decision_comment: Mapped[str | None] = mapped_column(Text, default=None)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    workflow_thread_id: Mapped[str] = mapped_column(String(64), index=True)
    execution_id: Mapped[uuid.UUID | None] = mapped_column(default=None)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONType, default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class AuditLog(UUIDPrimaryKey, Base):
    """Append-only: the application has no code path that updates or deletes rows."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_created_at", "created_at"),
        Index("ix_audit_logs_actor_created", "actor_id", "created_at"),
        Index("ix_audit_logs_action", "action"),
    )

    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    actor_email: Mapped[str | None] = mapped_column(String(320), default=None)
    action: Mapped[str] = mapped_column(String(64))
    resource_type: Mapped[str | None] = mapped_column(String(32), default=None)
    resource_id: Mapped[str | None] = mapped_column(String(64), default=None)
    outcome: Mapped[str] = mapped_column(String(16), default="success")  # success|denied|failure
    details: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    request_id: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class WorkflowState(UUIDPrimaryKey, Timestamps, Base):
    """Business-level index of LangGraph threads.

    The graph state itself lives in the checkpointer's own tables; this row is
    what the API lists, filters and authorizes against.
    """

    __tablename__ = "workflow_states"

    thread_id: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))  # approval | agent
    status: Mapped[str] = mapped_column(String(24), default=WorkflowStatus.RUNNING)
    current_step: Mapped[str | None] = mapped_column(String(64), default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)


class LlmUsage(UUIDPrimaryKey, Base):
    __tablename__ = "llm_usage"
    __table_args__ = (Index("ix_llm_usage_created_at", "created_at"),)

    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    workflow_thread_id: Mapped[str | None] = mapped_column(String(64), default=None)
    model: Mapped[str] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
