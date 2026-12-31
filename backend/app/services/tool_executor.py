"""Tool execution engine.

``ToolExecutor.execute`` is the only function in the gateway that invokes an
MCP tool. The REST API, the agent, and approval resumption all call it, and it
authorizes on every call, so no caller (and no LLM output) can reach a tool
without passing the same checks.
"""

import asyncio
import json
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any

import jsonschema
import mcp_types as types
import structlog
from jsonschema.validators import validator_for
from opentelemetry.trace import StatusCode
from referencing import Registry
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, Forbidden, NotFound, UpstreamTimeout, ValidationFailed
from app.core.logging import get_logger, redact
from app.core.telemetry import Telemetry
from app.database.base import utcnow
from app.database.session import Database
from app.models import ExecutionStatus, McpTool, ToolExecution, User
from app.services.approval_service import consume_approval
from app.services.audit_service import AuditService
from app.services.authorization import AuthorizationService, Decision
from app.services.mcp_client_manager import McpClientManager
from app.services.rate_limiter import RateLimiter, enforce_rate_limit

logger = get_logger(__name__)

_MAX_VALIDATION_ERRORS = 5


class ApprovalRequired(AppError):
    status_code = 409
    code = "approval_required"


@dataclass(frozen=True)
class ExecutionResult:
    execution_id: uuid.UUID
    status: str
    is_error: bool
    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None
    duration_ms: float
    error: str | None = None
    truncated: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["execution_id"] = str(self.execution_id)
        return data


def validate_arguments(schema: dict[str, Any], arguments: dict[str, Any]) -> list[str]:
    """Validate ``arguments`` against a server-provided JSON Schema.

    The schema comes from an untrusted server. It is validated with an empty
    reference registry so that a ``$ref`` to a URL is an error rather than an
    outbound request made by the gateway.
    """
    try:
        validator_class = validator_for(schema, default=jsonschema.Draft202012Validator)
        validator_class.check_schema(schema)
        validator = validator_class(schema, registry=Registry())
        errors = sorted(validator.iter_errors(arguments), key=lambda e: list(e.absolute_path))
    except jsonschema.SchemaError:
        return ["The tool's input schema is invalid; refusing to execute"]
    except Exception:
        return ["Arguments could not be validated against the tool's input schema"]
    messages = []
    for error in errors[:_MAX_VALIDATION_ERRORS]:
        location = "/".join(str(p) for p in error.absolute_path) or "(root)"
        messages.append(f"{location}: {error.message[:300]}")
    return messages


def process_result(
    result: types.CallToolResult, max_bytes: int
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, bool]:
    """Convert an MCP result to plain JSON and bound its size.

    Returns ``(content, structured_content, truncated)``.
    """
    budget = max_bytes
    truncated = False
    content: list[dict[str, Any]] = []
    for block in result.content:
        data = block.model_dump(mode="json", by_alias=True, exclude_none=True)
        if data.get("type") == "text":
            text = data.get("text", "")
            encoded = text.encode()
            if len(encoded) > budget:
                data["text"] = encoded[:budget].decode(errors="ignore")
                truncated = True
            budget -= len(data["text"].encode())
        else:
            size = len(json.dumps(data))
            if size > budget:
                data = {
                    "type": "text",
                    "text": f"[{data.get('type', 'content')} omitted: too large]",
                }
                truncated = True
            else:
                budget -= size
        content.append(data)
        if budget <= 0:
            truncated = truncated or len(content) < len(result.content)
            break

    structured = result.structured_content
    if structured is not None and len(json.dumps(structured, default=str)) > max_bytes:
        structured = None
        truncated = True
    return content, structured, truncated


def _first_text(content: list[dict[str, Any]]) -> str:
    for block in content:
        if block.get("type") == "text" and block.get("text"):
            return str(block["text"])[:1000]
    return "Tool reported an error"


class ToolExecutor:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        manager: McpClientManager,
        audit: AuditService,
        rate_limiter: RateLimiter,
        telemetry: Telemetry,
    ) -> None:
        self._settings = settings
        self._db = db
        self._manager = manager
        self._audit = audit
        self._rate_limiter = rate_limiter
        self._telemetry = telemetry

    async def load(
        self, session: AsyncSession, user_id: uuid.UUID, tool_id: uuid.UUID
    ) -> tuple[User, McpTool]:
        # Loaded fresh on every call: a workflow resumed hours later is judged
        # against the user's role and the tool's state as they are now.
        user = await session.get(User, user_id)
        if user is None:
            raise Forbidden("Unknown user")
        tool = await session.get(McpTool, tool_id)
        if tool is None:
            raise NotFound("Tool not found")
        return user, tool

    async def preflight(
        self,
        session: AsyncSession,
        user: User,
        tool: McpTool,
        arguments: dict[str, Any],
        *,
        source: str,
    ) -> Decision:
        """Authorize and validate. Refusals are recorded and raised."""
        decision = await AuthorizationService(session).authorize_tool(user, tool)
        if not decision.allowed:
            await self._refuse(
                session, user, tool, arguments, source, ExecutionStatus.DENIED, decision.reason
            )
            raise Forbidden(decision.reason)
        errors = validate_arguments(tool.input_schema, arguments)
        if errors:
            message = "Arguments do not match the tool's input schema"
            await self._refuse(
                session, user, tool, arguments, source, ExecutionStatus.INVALID, "; ".join(errors)
            )
            raise ValidationFailed(message, details={"errors": errors})
        return decision

    async def execute(
        self,
        user_id: uuid.UUID,
        tool_id: uuid.UUID,
        arguments: dict[str, Any],
        *,
        source: str = "api",
        approval_request_id: uuid.UUID | None = None,
    ) -> ExecutionResult:
        async with self._db.session() as session:
            user, tool = await self.load(session, user_id, tool_id)
            decision = await self.preflight(session, user, tool, arguments, source=source)
            # Before the approval is spent, so a throttled call does not burn it.
            # Fails closed: without the limiter there is no execution.
            await enforce_rate_limit(
                self._rate_limiter,
                f"exec:{user.id}",
                self._settings.rate_limit_executions_per_minute,
                fail_open=False,
            )
            if approval_request_id is not None:
                try:
                    await consume_approval(session, approval_request_id, user, tool, arguments)
                except Forbidden as exc:
                    # Nothing was changed (the conditional update matched no
                    # row), so the refusal is recorded in this same session.
                    await self._refuse(
                        session, user, tool, arguments, source, ExecutionStatus.DENIED, exc.message
                    )
                    raise
            elif decision.requires_approval:
                raise ApprovalRequired(
                    "This tool requires approval before it can be executed",
                    details={"tool_id": str(tool.id)},
                )

            execution = ToolExecution(
                user_id=user.id,
                tool_id=tool.id,
                server_id=tool.server_id,
                user_email=user.email,
                tool_name=tool.name,
                server_name=tool.server.name,
                source=source,
                arguments=redact(arguments),
                approval_request_id=approval_request_id,
                request_id=structlog.contextvars.get_contextvars().get("request_id"),
            )
            session.add(execution)
            # Committed before the call: the approval is spent and the attempt
            # is on record even if the gateway dies mid-call.
            await session.commit()
            execution_id, server_id = execution.id, tool.server_id
            tool_name, server_name = tool.name, tool.server.name

        # No database connection is held while the tool runs.
        attributes = {"mcp.server": server_name, "mcp.tool": tool_name, "gateway.source": source}
        status = ExecutionStatus.ERROR
        error: str | None = None
        content: list[dict[str, Any]] = []
        structured: dict[str, Any] | None = None
        truncated = False
        started = time.perf_counter()
        with self._telemetry.tracer.start_as_current_span(
            "tool.execute", attributes=attributes
        ) as span:
            try:
                raw = await self._manager.call_tool(
                    server_id,
                    tool_name,
                    arguments,
                    timeout=self._settings.tool_execution_timeout_seconds,
                )
                content, structured, truncated = process_result(
                    raw, self._settings.tool_result_max_bytes
                )
                if raw.is_error:
                    error = _first_text(content)
                else:
                    status = ExecutionStatus.SUCCESS
            except UpstreamTimeout as exc:
                status, error = ExecutionStatus.TIMEOUT, exc.message
            except AppError as exc:
                error = exc.message
            except asyncio.CancelledError:
                # Caller went away. Do not leave the row stuck in "running".
                duration = (time.perf_counter() - started) * 1000
                await asyncio.shield(
                    self._finish(execution_id, ExecutionStatus.ERROR, "Cancelled", duration)
                )
                raise
            except Exception:
                logger.exception("tool_execution_unexpected_error", tool=tool_name)
                error = "Unexpected error while executing the tool"
            duration = round((time.perf_counter() - started) * 1000, 2)
            span.set_attribute("gateway.execution.status", status)
            if status != ExecutionStatus.SUCCESS:
                span.set_status(StatusCode.ERROR, error)

        await self._finish(execution_id, status, error, duration)
        self._telemetry.tool_executions.add(1, {**attributes, "status": status})
        self._telemetry.tool_duration.record(duration, attributes)
        await self._audit.record(
            "tool.executed",
            actor=user,
            resource_type="tool",
            resource_id=tool_id,
            outcome="success" if status == ExecutionStatus.SUCCESS else "failure",
            details={
                "tool": tool_name,
                "server": server_name,
                "status": status,
                "duration_ms": duration,
                "execution_id": str(execution_id),
                "source": source,
            },
        )
        return ExecutionResult(
            execution_id=execution_id,
            status=status,
            is_error=status != ExecutionStatus.SUCCESS,
            content=content,
            structured_content=structured,
            duration_ms=duration,
            error=error,
            truncated=truncated,
        )

    async def _finish(
        self, execution_id: uuid.UUID, status: str, error: str | None, duration_ms: float
    ) -> None:
        async with self._db.session() as session:
            await session.execute(
                update(ToolExecution)
                .where(ToolExecution.id == execution_id)
                .values(
                    status=status,
                    error=error[:2000] if error else None,
                    duration_ms=round(duration_ms, 2),
                    finished_at=utcnow(),
                )
            )
            await session.commit()

    async def _refuse(
        self,
        session: AsyncSession,
        user: User,
        tool: McpTool,
        arguments: dict[str, Any],
        source: str,
        status: ExecutionStatus,
        reason: str,
    ) -> None:
        """Record an attempt that was refused before reaching the server.

        Written through the caller's session: opening a second one here would
        hold two pooled connections per refusal.
        """
        now = utcnow()
        session.add(
            ToolExecution(
                user_id=user.id,
                tool_id=tool.id,
                server_id=tool.server_id,
                user_email=user.email,
                tool_name=tool.name,
                server_name=tool.server.name,
                source=source,
                arguments=redact(arguments),
                status=status,
                error=reason[:2000],
                duration_ms=0.0,
                request_id=structlog.contextvars.get_contextvars().get("request_id"),
                started_at=now,
                finished_at=now,
            )
        )
        await self._audit.record(
            "tool.executed",
            actor=user,
            resource_type="tool",
            resource_id=tool.id,
            outcome="denied" if status == ExecutionStatus.DENIED else "failure",
            details={
                "tool": tool.name,
                "server": tool.server.name,
                "status": status,
                "reason": reason,
                "source": source,
            },
            session=session,
        )
        await session.commit()
        self._telemetry.tool_executions.add(
            1,
            {"mcp.server": tool.server.name, "mcp.tool": tool.name, "status": status},
        )

    async def fail_stale_running(self) -> None:
        """At start-up: anything still 'running' was interrupted by a restart."""
        async with self._db.session() as session:
            await session.execute(
                update(ToolExecution)
                .where(ToolExecution.status == ExecutionStatus.RUNNING)
                .values(
                    status=ExecutionStatus.ERROR,
                    error="Gateway restarted during execution",
                    finished_at=utcnow(),
                )
            )
            await session.commit()
