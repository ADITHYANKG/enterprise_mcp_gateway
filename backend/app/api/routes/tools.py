import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status

from app.agents.llm import tool_alias
from app.api.deps import ContainerDep, PaginationDep, SessionDep, require
from app.core.errors import NotFound
from app.core.rbac import Permission
from app.models import McpPrompt, McpResource, McpTool, User
from app.repositories.mcp import McpRepository
from app.schemas.common import Page
from app.schemas.mcp import (
    ExecutionResultOut,
    PromptGetRequest,
    PromptOut,
    ResourceOut,
    ResourceReadRequest,
    ToolExecuteRequest,
    ToolExecuteResponse,
    ToolOut,
    ToolUpdate,
)
from app.services.authorization import AuthorizationService, Decision
from app.services.capability_service import CapabilityService
from app.services.tool_executor import ApprovalRequired

router = APIRouter(tags=["tools"])

Reader = Annotated[User, Depends(require(Permission.TOOLS_READ))]
Executor = Annotated[User, Depends(require(Permission.TOOLS_EXECUTE))]
ToolAdmin = Annotated[User, Depends(require(Permission.TOOLS_MANAGE))]


def _tool_out(tool: McpTool, decision: Decision) -> ToolOut:
    return ToolOut(
        id=tool.id,
        server_id=tool.server_id,
        server_name=tool.server.name,
        server_enabled=tool.server.enabled,
        name=tool.name,
        alias=tool_alias(tool),
        title=tool.title,
        description=tool.description,
        input_schema=tool.input_schema,
        annotations=tool.annotations,
        enabled=tool.enabled,
        is_available=tool.is_available,
        requires_approval=tool.requires_approval,
        definition_changed_at=tool.definition_changed_at,
        last_seen_at=tool.last_seen_at,
        can_execute=decision.allowed,
        access_reason=decision.reason,
    )


@router.get("/tools", response_model=Page[ToolOut])
async def list_tools(
    user: Reader,
    session: SessionDep,
    page: PaginationDep,
    server_id: uuid.UUID | None = None,
    search: Annotated[str | None, Query(max_length=200)] = None,
    enabled: bool | None = None,
    available: bool | None = None,
) -> Page[ToolOut]:
    """Search the tool registry. Every tool carries the caller's own access decision."""
    tools, total = await McpRepository(session).search_tools(
        server_id=server_id,
        search=search,
        enabled=enabled,
        available=available,
        limit=page.limit,
        offset=page.offset,
    )
    decisions = await AuthorizationService(session).authorize_tools(user, tools)
    return Page(
        items=[_tool_out(t, decisions[t.id]) for t in tools],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


async def _get_tool(session: SessionDep, tool_id: uuid.UUID) -> McpTool:
    tool = await McpRepository(session).get_tool(tool_id)
    if tool is None:
        raise NotFound("Tool not found")
    return tool


@router.get("/tools/{tool_id}", response_model=ToolOut)
async def get_tool(tool_id: uuid.UUID, user: Reader, session: SessionDep) -> ToolOut:
    tool = await _get_tool(session, tool_id)
    return _tool_out(tool, await AuthorizationService(session).authorize_tool(user, tool))


@router.patch("/tools/{tool_id}", response_model=ToolOut)
async def update_tool(
    tool_id: uuid.UUID,
    body: ToolUpdate,
    actor: ToolAdmin,
    session: SessionDep,
    container: ContainerDep,
) -> ToolOut:
    """Enable / disable a tool, or change whether it needs approval."""
    tool = await _get_tool(session, tool_id)
    changes: dict[str, Any] = {}
    if body.enabled is not None and body.enabled != tool.enabled:
        tool.enabled = changes["enabled"] = body.enabled
    if body.requires_approval is not None and body.requires_approval != tool.requires_approval:
        tool.requires_approval = changes["requires_approval"] = body.requires_approval
    if changes:
        await container.audit.record(
            "tool.updated",
            actor=actor,
            resource_type="tool",
            resource_id=tool.id,
            details={"tool": tool.name, **changes},
            session=session,
        )
    await session.commit()
    await session.refresh(tool)
    return _tool_out(tool, await AuthorizationService(session).authorize_tool(actor, tool))


@router.post("/tools/{tool_id}/execute", response_model=ToolExecuteResponse)
async def execute_tool(
    tool_id: uuid.UUID,
    body: ToolExecuteRequest,
    user: Executor,
    container: ContainerDep,
    response: Response,
) -> ToolExecuteResponse:
    """Execute a tool.

    Returns 200 with the result, or 202 with an approval request id when the
    tool requires human approval. A tool that ran and failed is still a 200:
    inspect ``result.status``.
    """
    try:
        result = await container.executor.execute(user.id, tool_id, body.arguments)
    except ApprovalRequired:
        approval = await container.workflows.request_tool_approval(user.id, tool_id, body.arguments)
        response.status_code = status.HTTP_202_ACCEPTED
        return ToolExecuteResponse(outcome="approval_required", approval_request_id=approval.id)
    return ToolExecuteResponse(outcome="executed", result=ExecutionResultOut.model_validate(result))


# --- resources and prompts: separate MCP capabilities, not tools ---


def get_capabilities(session: SessionDep, container: ContainerDep) -> CapabilityService:
    return CapabilityService(session, container.settings, container.manager, container.audit)


CapabilitiesDep = Annotated[CapabilityService, Depends(get_capabilities)]


def _resource_out(r: McpResource) -> ResourceOut:
    return ResourceOut(
        id=r.id,
        server_id=r.server_id,
        server_name=r.server.name,
        uri=r.uri,
        name=r.name,
        description=r.description,
        mime_type=r.mime_type,
        is_template=r.is_template,
        is_available=r.is_available,
    )


def _prompt_out(p: McpPrompt) -> PromptOut:
    return PromptOut(
        id=p.id,
        server_id=p.server_id,
        server_name=p.server.name,
        name=p.name,
        description=p.description,
        arguments=p.arguments,
        is_available=p.is_available,
    )


@router.get("/resources", response_model=list[ResourceOut], tags=["resources"])
async def list_resources(
    _: Reader, session: SessionDep, server_id: uuid.UUID | None = None
) -> list[ResourceOut]:
    return [_resource_out(r) for r in await McpRepository(session).resources(server_id)]


@router.post("/resources/{resource_id}/read", tags=["resources"])
async def read_resource(
    resource_id: uuid.UUID, body: ResourceReadRequest, user: Executor, service: CapabilitiesDep
) -> dict[str, Any]:
    return await service.read_resource(user, resource_id, body.uri)


@router.get("/prompts", response_model=list[PromptOut], tags=["prompts"])
async def list_prompts(
    _: Reader, session: SessionDep, server_id: uuid.UUID | None = None
) -> list[PromptOut]:
    return [_prompt_out(p) for p in await McpRepository(session).prompts(server_id)]


@router.post("/prompts/{prompt_id}/get", tags=["prompts"])
async def get_prompt(
    prompt_id: uuid.UUID, body: PromptGetRequest, user: Executor, service: CapabilitiesDep
) -> dict[str, Any]:
    return await service.get_prompt(user, prompt_id, body.arguments)
