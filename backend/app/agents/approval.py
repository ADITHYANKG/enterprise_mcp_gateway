"""Human-in-the-loop approval for a single tool call.

    await_decision --(approved)--> execute --> END
          |
          +--(rejected / expired)--> END

The graph pauses in ``await_decision`` with ``interrupt()``; its state (the
exact proposed operation) is held by the database-backed checkpointer until an
approver decides and the workflow service resumes it with ``Command(resume=)``.

Security properties, none of which depend on the resume payload being honest:

* The decision is read from the database, where only
  ``ApprovalService.decide`` (permission-checked, atomic) can set it.
* Execution goes through ``ToolExecutor.execute``, which re-authorizes the
  *requester* and verifies the approval's digest against the arguments held in
  the checkpoint before spending it.
"""

import uuid
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from sqlalchemy import update

from app.core.errors import AppError
from app.database.session import Database
from app.models import ApprovalRequest, ApprovalStatus
from app.services.approval_service import record_approval_outcome
from app.services.tool_executor import ToolExecutor


class ApprovalState(TypedDict, total=False):
    approval_request_id: str
    user_id: str
    tool_id: str
    arguments: dict[str, Any]
    source: str
    approved: bool
    result: dict[str, Any]
    error: str


async def approval_status(db: Database, approval_id: uuid.UUID) -> str | None:
    async with db.session() as session:
        approval = await session.get(ApprovalRequest, approval_id)
        return approval.status if approval else None


async def execute_approved(
    executor: ToolExecutor,
    db: Database,
    *,
    approval_id: uuid.UUID,
    user_id: uuid.UUID,
    tool_id: uuid.UUID,
    arguments: dict[str, Any],
    source: str,
) -> dict[str, Any]:
    """Run an approved operation and record the outcome on the approval."""
    try:
        result = await executor.execute(
            user_id, tool_id, arguments, source=source, approval_request_id=approval_id
        )
    except AppError as exc:
        # Refused after approval (authorization revoked, tool changed, ...).
        async with db.session() as session:
            await session.execute(
                update(ApprovalRequest)
                .where(
                    ApprovalRequest.id == approval_id,
                    ApprovalRequest.status.in_([ApprovalStatus.APPROVED, ApprovalStatus.EXECUTED]),
                )
                .values(status=ApprovalStatus.FAILED, result={"error": exc.message})
            )
            await session.commit()
        return {"error": exc.message}
    payload = result.to_dict()
    await record_approval_outcome(
        db, approval_id, status=None, execution_id=result.execution_id, result=payload
    )
    return {"result": payload}


def build_approval_graph(
    executor: ToolExecutor, db: Database, checkpointer: BaseCheckpointSaver[Any]
) -> CompiledStateGraph[Any, Any, Any, Any]:
    async def await_decision(state: ApprovalState) -> ApprovalState:
        approval_id = uuid.UUID(state["approval_request_id"])
        # Pauses here. On resume the node re-runs from the top and interrupt()
        # returns; nothing above it has side effects.
        interrupt({"approval_request_id": str(approval_id)})
        status = await approval_status(db, approval_id)
        return {"approved": status == ApprovalStatus.APPROVED}

    def route(state: ApprovalState) -> str:
        return "execute" if state.get("approved") else END

    async def execute(state: ApprovalState) -> ApprovalState:
        outcome = await execute_approved(
            executor,
            db,
            approval_id=uuid.UUID(state["approval_request_id"]),
            user_id=uuid.UUID(state["user_id"]),
            tool_id=uuid.UUID(state["tool_id"]),
            arguments=state["arguments"],
            source="approval",
        )
        return outcome  # type: ignore[return-value]

    graph = StateGraph(ApprovalState)
    graph.add_node("await_decision", await_decision)
    graph.add_node("execute", execute)
    graph.add_edge(START, "await_decision")
    graph.add_conditional_edges("await_decision", route, ["execute", END])
    graph.add_edge("execute", END)
    return graph.compile(checkpointer=checkpointer)
