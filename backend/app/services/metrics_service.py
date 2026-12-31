"""Operational metrics for the dashboard, computed from the gateway's own records."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    ApprovalRequest,
    ApprovalStatus,
    AuditLog,
    ExecutionStatus,
    LlmUsage,
    McpServer,
    McpTool,
    ToolExecution,
)
from app.services.mcp_client_manager import McpClientManager


@dataclass
class MetricsSummary:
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
    per_server: list[dict[str, Any]]
    recent_activity: list[dict[str, Any]]


# Attempts that reached a server. Refusals (denied / invalid) are counted apart:
# they are policy working, not the server failing.
_RAN = (ExecutionStatus.SUCCESS, ExecutionStatus.ERROR, ExecutionStatus.TIMEOUT)
_FAILED = (ExecutionStatus.ERROR, ExecutionStatus.TIMEOUT)


class MetricsService:
    def __init__(self, session: AsyncSession, manager: McpClientManager) -> None:
        self._s = session
        self._manager = manager

    async def summary(self) -> MetricsSummary:
        s = self._s
        total_servers = await s.scalar(select(func.count()).select_from(McpServer)) or 0
        enabled_servers = (
            await s.scalar(
                select(func.count()).select_from(McpServer).where(McpServer.enabled.is_(True))
            )
            or 0
        )
        available_tools = (
            await s.scalar(
                select(func.count())
                .select_from(McpTool)
                .where(McpTool.is_available.is_(True), McpTool.enabled.is_(True))
            )
            or 0
        )

        def count_where(*statuses: str) -> Any:
            return func.sum(case((ToolExecution.status.in_(statuses), 1), else_=0))

        totals = (
            await s.execute(
                select(
                    count_where(*_RAN),
                    count_where(ExecutionStatus.SUCCESS),
                    count_where(*_FAILED),
                    count_where(ExecutionStatus.DENIED, ExecutionStatus.INVALID),
                    func.avg(case((ToolExecution.status.in_(_RAN), ToolExecution.duration_ms))),
                )
            )
        ).one()

        per_server_rows = await s.execute(
            select(
                ToolExecution.server_name,
                func.count(),
                count_where(*_FAILED),
                func.avg(ToolExecution.duration_ms),
                func.max(ToolExecution.duration_ms),
            )
            .where(ToolExecution.status.in_(_RAN))
            .group_by(ToolExecution.server_name)
            .order_by(ToolExecution.server_name)
        )
        pending = (
            await s.scalar(
                select(func.count())
                .select_from(ApprovalRequest)
                .where(ApprovalRequest.status == ApprovalStatus.PENDING)
            )
            or 0
        )
        llm = (
            await s.execute(
                select(
                    func.coalesce(func.sum(LlmUsage.input_tokens), 0),
                    func.coalesce(func.sum(LlmUsage.output_tokens), 0),
                    func.coalesce(func.sum(LlmUsage.estimated_cost_usd), 0.0),
                )
            )
        ).one()
        recent = (
            await s.execute(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(15))
        ).scalars()

        return MetricsSummary(
            total_servers=total_servers,
            enabled_servers=enabled_servers,
            active_connections=self._manager.active_connection_count(),
            available_tools=available_tools,
            total_executions=int(totals[0] or 0),
            successful_executions=int(totals[1] or 0),
            failed_executions=int(totals[2] or 0),
            denied_executions=int(totals[3] or 0),
            average_latency_ms=round(float(totals[4]), 2) if totals[4] is not None else None,
            pending_approvals=pending,
            llm_input_tokens=int(llm[0]),
            llm_output_tokens=int(llm[1]),
            llm_estimated_cost_usd=round(float(llm[2]), 6),
            per_server=[
                {
                    "server_name": row[0],
                    "executions": int(row[1]),
                    "failed": int(row[2] or 0),
                    "average_latency_ms": round(float(row[3]), 2) if row[3] is not None else None,
                    "max_latency_ms": round(float(row[4]), 2) if row[4] is not None else None,
                }
                for row in per_server_rows
            ],
            recent_activity=[
                {
                    "id": str(entry.id),
                    "action": entry.action,
                    "actor_email": entry.actor_email,
                    "resource_type": entry.resource_type,
                    "resource_id": entry.resource_id,
                    "outcome": entry.outcome,
                    "created_at": entry.created_at,
                }
                for entry in recent
            ],
        )
