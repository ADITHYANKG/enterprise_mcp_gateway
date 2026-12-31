import uuid
from datetime import datetime
from typing import Any

from pydantic import Field

from app.schemas.common import ApiModel, StrictModel


class ExecutionOut(ApiModel):
    id: uuid.UUID
    user_id: uuid.UUID | None
    user_email: str
    server_id: uuid.UUID | None
    server_name: str
    tool_id: uuid.UUID | None
    tool_name: str
    source: str
    arguments: dict[str, Any]
    status: str
    error: str | None
    duration_ms: float | None
    approval_request_id: uuid.UUID | None
    request_id: str | None
    started_at: datetime
    finished_at: datetime | None


class ApprovalOut(ApiModel):
    id: uuid.UUID
    requester_id: uuid.UUID
    requester_email: str
    tool_id: uuid.UUID | None
    server_id: uuid.UUID | None
    tool_name: str
    server_name: str
    arguments: dict[str, Any]
    source: str
    status: str
    decided_by_email: str | None
    decided_at: datetime | None
    decision_comment: str | None
    expires_at: datetime
    execution_id: uuid.UUID | None
    result: dict[str, Any] | None
    created_at: datetime
    # Whether the current user is allowed to decide this request.
    can_decide: bool = False


class ApprovalDecision(StrictModel):
    comment: str | None = Field(default=None, max_length=1000)


class AuditLogOut(ApiModel):
    id: uuid.UUID
    actor_id: uuid.UUID | None
    actor_email: str | None
    action: str
    resource_type: str | None
    resource_id: str | None
    outcome: str
    details: dict[str, Any]
    request_id: str | None
    created_at: datetime


class PerServerMetrics(ApiModel):
    server_name: str
    executions: int
    failed: int
    average_latency_ms: float | None
    max_latency_ms: float | None


class ActivityItem(ApiModel):
    id: str
    action: str
    actor_email: str | None
    resource_type: str | None
    resource_id: str | None
    outcome: str
    created_at: datetime


class MetricsOut(ApiModel):
    total_servers: int
    enabled_servers: int
    active_connections: int
    available_tools: int
    total_executions: int
    successful_executions: int
    failed_executions: int
    denied_executions: int
    average_latency_ms: float | None
    pending_approvals: int
    llm_input_tokens: int
    llm_output_tokens: int
    llm_estimated_cost_usd: float
    per_server: list[PerServerMetrics]
    recent_activity: list[ActivityItem]


class AgentRunRequest(StrictModel):
    message: str = Field(min_length=1, max_length=8000)


class AgentRunOut(ApiModel):
    thread_id: str
    status: str
    output: str | None
    pending_approval_ids: list[str]
    messages: list[dict[str, Any]]
    error: str | None
