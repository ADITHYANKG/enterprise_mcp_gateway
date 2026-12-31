"""Runs and resumes LangGraph workflows (approval flows and agent runs)."""

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from sqlalchemy import select, update

from app.agents.approval import build_approval_graph
from app.agents.graph import build_agent_graph
from app.agents.llm import LlmFactory
from app.agents.nodes import AgentDeps
from app.core.config import Settings
from app.core.errors import Conflict, NotFound
from app.core.logging import get_logger
from app.core.rbac import Permission
from app.core.telemetry import Telemetry
from app.database.session import Database
from app.models import ApprovalRequest, ApprovalStatus, User, WorkflowState, WorkflowStatus
from app.services.approval_service import ApprovalService
from app.services.audit_service import AuditService
from app.services.tool_executor import ToolExecutor

logger = get_logger(__name__)

_DECIDED = (ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.EXPIRED)


@dataclass
class AgentRun:
    thread_id: str
    status: str
    output: str | None
    pending_approval_ids: list[str] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None


def _config(thread_id: str) -> RunnableConfig:
    return {"configurable": {"thread_id": thread_id}}


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content
        )
    return str(content)


class WorkflowService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        executor: ToolExecutor,
        audit: AuditService,
        telemetry: Telemetry,
        checkpointer: BaseCheckpointSaver[Any],
        llm_factory: LlmFactory,
    ) -> None:
        self._settings = settings
        self._db = db
        self._executor = executor
        self._audit = audit
        self._telemetry = telemetry
        self._graphs = {
            "approval": build_approval_graph(executor, db, checkpointer),
            "agent": build_agent_graph(
                AgentDeps(settings, db, executor, audit, telemetry, llm_factory), checkpointer
            ),
        }
        # One resume at a time per thread.
        self._locks: dict[str, asyncio.Lock] = {}

    # --- approval for a direct (API) tool call ---

    async def request_tool_approval(
        self, user_id: uuid.UUID, tool_id: uuid.UUID, arguments: dict[str, Any]
    ) -> ApprovalRequest:
        """Start an approval workflow for one tool call and pause it for a decision."""
        thread_id = uuid.uuid4().hex
        async with self._db.session() as session:
            user, tool = await self._executor.load(session, user_id, tool_id)
            # Authorization and validation come first: nobody is asked to
            # approve an operation the requester could not run anyway.
            decision = await self._executor.preflight(session, user, tool, arguments, source="api")
            if not decision.requires_approval:
                raise Conflict("This tool does not require approval")
            session.add(
                WorkflowState(
                    thread_id=thread_id,
                    user_id=user.id,
                    kind="approval",
                    status=WorkflowStatus.AWAITING_APPROVAL,
                    current_step="await_decision",
                )
            )
            approval = await ApprovalService(session, self._settings, self._audit).create(
                user, tool, arguments, source="api", thread_id=thread_id
            )
        self._telemetry.approvals.add(1, {"outcome": "requested"})
        await self._graphs["approval"].ainvoke(
            {
                "approval_request_id": str(approval.id),
                "user_id": str(user_id),
                "tool_id": str(tool_id),
                "arguments": arguments,
                "source": "api",
            },
            _config(thread_id),
        )
        return approval

    # --- resuming after a decision ---

    async def resume_after_decision(self, approval: ApprovalRequest) -> None:
        """Continue the workflow that an approval decision unblocks.

        Callable only after ``ApprovalService.decide`` has committed. The value
        passed to the graph is informational; nodes read the decision from the
        database.
        """
        thread_id = approval.workflow_thread_id
        lock = self._locks.setdefault(thread_id, asyncio.Lock())
        async with lock:
            async with self._db.session() as session:
                workflow = (
                    await session.execute(
                        select(WorkflowState).where(WorkflowState.thread_id == thread_id)
                    )
                ).scalar_one_or_none()
            if workflow is None:
                logger.error("workflow_missing_for_approval", approval_id=str(approval.id))
                return
            graph = self._graphs[workflow.kind]
            config = _config(thread_id)
            try:
                # A thread can wait on several approvals in turn. Resume while
                # the one it is currently paused on has been decided.
                while True:
                    waiting_on = await self._waiting_on(graph, config)
                    if waiting_on is None:
                        break
                    async with self._db.session() as session:
                        current = await session.get(ApprovalRequest, waiting_on)
                    if current is None or current.status not in _DECIDED:
                        break
                    self._telemetry.approvals.add(1, {"outcome": current.status})
                    await graph.ainvoke(
                        Command(resume={"approved": current.status == ApprovalStatus.APPROVED}),
                        config,
                    )
            except Exception as exc:
                logger.exception("workflow_resume_failed", thread_id=thread_id)
                await self._set_status(thread_id, WorkflowStatus.FAILED, error=str(exc)[:500])
                raise
            waiting_on = await self._waiting_on(graph, config)
            await self._set_status(
                thread_id,
                WorkflowStatus.AWAITING_APPROVAL if waiting_on else WorkflowStatus.COMPLETED,
            )

    async def sweep_expired(self) -> None:
        """Expire overdue approval requests and let their workflows finish.

        Run periodically, so a request nobody looks at still expires on time.
        """
        async with self._db.session() as session:
            await ApprovalService(session, self._settings, self._audit).expire_overdue()
        await self.resume_expired()

    async def fail_interrupted_runs(self) -> None:
        """At start-up: runs that were mid-flight when the gateway stopped.

        A run paused for approval resumes from its checkpoint; one that was
        actively running has no caller left to return to, so it is closed.
        (Assumes a single gateway process, as the MCP connections do.)
        """
        async with self._db.session() as session:
            await session.execute(
                update(WorkflowState)
                .where(WorkflowState.status == WorkflowStatus.RUNNING)
                .values(status=WorkflowStatus.FAILED, error="Interrupted by a gateway restart")
            )
            await session.commit()

    async def resume_expired(self) -> None:
        """Unblock workflows whose pending approval has expired."""
        async with self._db.session() as session:
            result = await session.execute(
                select(ApprovalRequest)
                .join(WorkflowState, WorkflowState.thread_id == ApprovalRequest.workflow_thread_id)
                .where(
                    ApprovalRequest.status == ApprovalStatus.EXPIRED,
                    WorkflowState.status == WorkflowStatus.AWAITING_APPROVAL,
                )
            )
            expired = result.scalars().all()
        for approval in expired:
            try:
                await self.resume_after_decision(approval)
            except Exception:  # noqa: S110 - logged in resume_after_decision
                pass

    @staticmethod
    async def _waiting_on(graph: Any, config: RunnableConfig) -> uuid.UUID | None:
        """The approval the thread is currently interrupted on, if any."""
        snapshot = await graph.aget_state(config)
        for task in snapshot.tasks:
            for pending in task.interrupts:
                value = pending.value
                if isinstance(value, dict) and "approval_request_id" in value:
                    return uuid.UUID(value["approval_request_id"])
        return None

    async def _set_status(self, thread_id: str, status: str, *, error: str | None = None) -> None:
        async with self._db.session() as session:
            await session.execute(
                update(WorkflowState)
                .where(WorkflowState.thread_id == thread_id)
                .values(status=status, error=error)
            )
            await session.commit()

    # --- agent runs ---

    async def run_agent(self, user: User, message: str) -> AgentRun:
        thread_id = uuid.uuid4().hex
        async with self._db.session() as session:
            session.add(
                WorkflowState(
                    thread_id=thread_id,
                    user_id=user.id,
                    kind="agent",
                    status=WorkflowStatus.RUNNING,
                )
            )
            await self._audit.record(
                "agent.run_started",
                actor=user,
                resource_type="workflow",
                resource_id=thread_id,
                session=session,
            )
            await session.commit()

        graph = self._graphs["agent"]
        config = _config(thread_id)
        try:
            await graph.ainvoke(
                {
                    "messages": [HumanMessage(content=message)],
                    "user_id": str(user.id),
                    "thread_id": thread_id,
                    "steps": 0,
                    "awaiting": [],
                },
                config,
            )
        except Exception as exc:
            logger.exception("agent_run_failed", thread_id=thread_id)
            # The model endpoint's error text is not shown to the caller.
            await self._set_status(thread_id, WorkflowStatus.FAILED, error=type(exc).__name__)
            return AgentRun(thread_id, WorkflowStatus.FAILED, None, error="The agent run failed")
        waiting_on = await self._waiting_on(graph, config)
        await self._set_status(
            thread_id,
            WorkflowStatus.AWAITING_APPROVAL if waiting_on else WorkflowStatus.COMPLETED,
        )
        return await self._describe_run(thread_id)

    async def get_agent_run(self, user: User, thread_id: str) -> AgentRun:
        async with self._db.session() as session:
            workflow = (
                await session.execute(
                    select(WorkflowState).where(
                        WorkflowState.thread_id == thread_id, WorkflowState.kind == "agent"
                    )
                )
            ).scalar_one_or_none()
        owns = workflow is not None and workflow.user_id == user.id
        if workflow is None or not (owns or user.has_permission(Permission.EXECUTIONS_READ_ALL)):
            raise NotFound("Agent run not found")
        return await self._describe_run(thread_id)

    async def _describe_run(self, thread_id: str) -> AgentRun:
        async with self._db.session() as session:
            workflow = (
                await session.execute(
                    select(WorkflowState).where(WorkflowState.thread_id == thread_id)
                )
            ).scalar_one()
        snapshot = await self._graphs["agent"].aget_state(_config(thread_id))
        values = snapshot.values or {}
        transcript: list[dict[str, Any]] = []
        output: str | None = None
        for message in values.get("messages", []):
            if isinstance(message, HumanMessage):
                transcript.append({"role": "user", "content": _text(message.content)})
            elif isinstance(message, AIMessage):
                entry: dict[str, Any] = {"role": "assistant", "content": _text(message.content)}
                if message.tool_calls:
                    entry["tool_calls"] = [
                        {"name": call["name"], "arguments": call["args"]}
                        for call in message.tool_calls
                    ]
                else:
                    output = entry["content"]
                transcript.append(entry)
            elif isinstance(message, ToolMessage):
                transcript.append(
                    {"role": "tool", "name": message.name, "content": _text(message.content)}
                )
        pending = [item["approval_request_id"] for item in values.get("awaiting", [])]
        completed = workflow.status == WorkflowStatus.COMPLETED
        return AgentRun(
            thread_id=thread_id,
            status=workflow.status,
            output=output if completed else None,
            pending_approval_ids=pending,
            messages=transcript,
            error="The agent run failed" if workflow.status == WorkflowStatus.FAILED else None,
        )
