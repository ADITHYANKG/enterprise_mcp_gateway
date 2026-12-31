"""Nodes of the agent graph."""

import asyncio
import uuid
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langgraph.graph.message import add_messages
from langgraph.types import interrupt

from app.agents.approval import approval_status, execute_approved
from app.agents.llm import (
    SYSTEM_PROMPT,
    LlmFactory,
    llm_callbacks,
    to_llm_tool,
    tool_alias,
    wrap_tool_output,
)
from app.core.config import Settings
from app.core.errors import AppError
from app.core.logging import get_logger
from app.core.telemetry import Telemetry
from app.database.session import Database
from app.models import ApprovalStatus, LlmUsage, McpTool, User
from app.repositories.mcp import McpRepository
from app.services.approval_service import ApprovalService
from app.services.audit_service import AuditService
from app.services.authorization import AuthorizationService
from app.services.tool_executor import ApprovalRequired, ToolExecutor

logger = get_logger(__name__)


class AgentState(TypedDict, total=False):
    messages: Annotated[list[AnyMessage], add_messages]
    # Set once by the workflow service from the authenticated request. Nothing
    # the model outputs can change who the agent acts as.
    user_id: str
    thread_id: str
    steps: int
    # Tool calls waiting on a human decision, in order.
    awaiting: list[dict[str, Any]]


@dataclass
class AgentDeps:
    settings: Settings
    db: Database
    executor: ToolExecutor
    audit: AuditService
    telemetry: Telemetry
    llm_factory: LlmFactory


class AgentNodes:
    def __init__(self, deps: AgentDeps) -> None:
        self._d = deps

    async def _executable_tools(self, user_id: uuid.UUID) -> dict[str, McpTool]:
        """The user's currently executable tools, keyed by LLM alias.

        Filtering what the model is offered keeps it from planning with tools
        it cannot use. It is a usability measure; the executor is the control.
        """
        async with self._d.db.session() as session:
            user = await session.get(User, user_id)
            if user is None:
                return {}
            tools, _ = await McpRepository(session).search_tools(enabled=True, available=True)
            decisions = await AuthorizationService(session).authorize_tools(user, tools)
            return {tool_alias(t): t for t in tools if decisions[t.id].allowed}

    async def agent(self, state: AgentState) -> dict[str, Any]:
        steps = state.get("steps", 0)
        if steps >= self._d.settings.agent_max_steps:
            return {
                "messages": [
                    AIMessage(content="Stopped: the step limit for one request was reached.")
                ]
            }
        user_id = uuid.UUID(state["user_id"])
        tools = await self._executable_tools(user_id)
        llm = self._d.llm_factory(self._d.settings)
        runnable = (
            llm.bind_tools([to_llm_tool(alias, tool) for alias, tool in tools.items()])
            if tools
            else llm
        )
        response = await runnable.ainvoke(
            [SystemMessage(SYSTEM_PROMPT), *state["messages"]],
            config={"callbacks": llm_callbacks()},
        )
        await self._record_usage(user_id, state.get("thread_id"), response)
        return {"messages": [response], "steps": steps + 1}

    async def _record_usage(self, user_id: uuid.UUID, thread_id: str | None, response: Any) -> None:
        usage = getattr(response, "usage_metadata", None) or {}
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        if not (input_tokens or output_tokens):
            return
        settings = self._d.settings
        cost = (
            input_tokens * settings.llm_input_cost_per_mtok
            + output_tokens * settings.llm_output_cost_per_mtok
        ) / 1_000_000
        async with self._d.db.session() as session:
            session.add(
                LlmUsage(
                    user_id=user_id,
                    workflow_thread_id=thread_id,
                    model=settings.llm_model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    estimated_cost_usd=cost,
                )
            )
            await session.commit()
        attributes = {"llm.model": settings.llm_model}
        self._d.telemetry.llm_tokens.add(input_tokens, {**attributes, "direction": "input"})
        self._d.telemetry.llm_tokens.add(output_tokens, {**attributes, "direction": "output"})
        if cost:
            self._d.telemetry.llm_cost.add(cost, attributes)

    async def dispatch(self, state: AgentState) -> dict[str, Any]:
        """Run the tool calls the model asked for, through the gateway."""
        last = state["messages"][-1]
        calls = list(getattr(last, "tool_calls", []) or [])
        user_id = uuid.UUID(state["user_id"])
        tools = await self._executable_tools(user_id)

        results: dict[str, ToolMessage] = {}
        awaiting: list[dict[str, Any]] = []

        async def run(call: dict[str, Any]) -> None:
            call_id, alias = call["id"], call["name"]
            arguments = call.get("args")
            tool = tools.get(alias)
            if tool is None:
                # Unknown or not permitted: indistinguishable to the model.
                results[call_id] = _tool_message(
                    call_id, alias, {"error": "No such tool is available to you"}
                )
                return
            if not isinstance(arguments, dict):
                results[call_id] = _tool_message(
                    call_id, alias, {"error": "Tool arguments must be a JSON object"}
                )
                return
            try:
                result = await self._d.executor.execute(user_id, tool.id, arguments, source="agent")
                results[call_id] = _tool_message(call_id, alias, result.to_dict())
            except ApprovalRequired:
                approval_id = await self._request_approval(
                    user_id, tool, arguments, state["thread_id"]
                )
                awaiting.append(
                    {
                        "tool_call_id": call_id,
                        "alias": alias,
                        "tool_id": str(tool.id),
                        "arguments": arguments,
                        "approval_request_id": str(approval_id),
                    }
                )
            except AppError as exc:
                results[call_id] = _tool_message(call_id, alias, {"error": exc.message})

        # Calls the server marked read-only are independent of each other and
        # run concurrently. Anything else may have side effects, so it runs
        # alone and in the order the model asked for.
        def is_read_only(call: dict[str, Any]) -> bool:
            tool = tools.get(call["name"])
            return bool(tool and tool.annotations.get("read_only_hint") is True)

        await asyncio.gather(*(run(c) for c in calls if is_read_only(c)))
        for call in calls:
            if not is_read_only(call):
                await run(call)

        ordered = [results[c["id"]] for c in calls if c["id"] in results]
        return {"messages": ordered, "awaiting": awaiting}

    async def _request_approval(
        self, user_id: uuid.UUID, tool: McpTool, arguments: dict[str, Any], thread_id: str
    ) -> uuid.UUID:
        async with self._d.db.session() as session:
            user, fresh_tool = await self._d.executor.load(session, user_id, tool.id)
            approval = await ApprovalService(session, self._d.settings, self._d.audit).create(
                user, fresh_tool, arguments, source="agent", thread_id=thread_id
            )
            return approval.id

    async def approval_gate(self, state: AgentState) -> dict[str, Any]:
        """Pause for the first tool call that is waiting on a human decision."""
        awaiting = state.get("awaiting", [])
        item = awaiting[0]
        approval_id = uuid.UUID(item["approval_request_id"])
        interrupt({"approval_request_id": str(approval_id)})

        # Resumed. The decision is read from the database, not from the resume
        # payload, and the executor verifies it again before running anything.
        status = await approval_status(self._d.db, approval_id)
        if status == ApprovalStatus.APPROVED:
            payload = await execute_approved(
                self._d.executor,
                self._d.db,
                approval_id=approval_id,
                user_id=uuid.UUID(state["user_id"]),
                tool_id=uuid.UUID(item["tool_id"]),
                arguments=item["arguments"],
                source="agent",
            )
            payload = payload.get("result") or payload
        else:
            payload = {"error": f"The operation was not approved (status: {status})"}
        return {
            "messages": [_tool_message(item["tool_call_id"], item["alias"], payload)],
            "awaiting": awaiting[1:],
        }


def _tool_message(call_id: str, alias: str, payload: dict[str, Any]) -> ToolMessage:
    return ToolMessage(content=wrap_tool_output(alias, payload), tool_call_id=call_id, name=alias)
