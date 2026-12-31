import uuid
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy import func, select

from app.api.deps import ContainerDep, CurrentUser, SessionDep, require
from app.core.errors import Forbidden
from app.core.rbac import Permission
from app.models import McpServer, McpTool, User
from app.schemas.mcp import HealthOut, ServerCreate, ServerOut, ServerUpdate, SyncReportOut
from app.services.authorization import AuthorizationService
from app.services.mcp_registry import ServerRegistry

router = APIRouter(prefix="/servers", tags=["servers"])

Reader = Annotated[User, Depends(require(Permission.SERVERS_READ))]
Admin = Annotated[User, Depends(require(Permission.SERVERS_MANAGE))]


def get_registry(session: SessionDep, container: ContainerDep) -> ServerRegistry:
    return ServerRegistry(
        session,
        container.settings,
        container.secret_box,
        container.audit,
        container.runtime,
        container.manager,
    )


RegistryDep = Annotated[ServerRegistry, Depends(get_registry)]


async def operator(server_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> User:
    """Admins, or users holding a 'manage' grant on this particular server."""
    if not await AuthorizationService(session).can_operate_server(user, server_id):
        raise Forbidden("You are not permitted to operate this server")
    return user


Operator = Annotated[User, Depends(operator)]


def _out(
    server: McpServer, registry: ServerRegistry, *, can_operate: bool, tool_count: int = 0
) -> ServerOut:
    out = ServerOut.model_validate(server)
    out.tool_count = tool_count
    out.can_operate = can_operate
    # model_validate copies every matching attribute, `config` included, so the
    # restricted fields are set explicitly in both branches.
    out.config = server.config if can_operate else None
    out.auth_config_keys = registry.auth_keys(server) if can_operate else None
    return out


@router.get("", response_model=list[ServerOut])
async def list_servers(user: Reader, registry: RegistryDep, session: SessionDep) -> list[ServerOut]:
    servers = await registry.list_servers()
    operable = await AuthorizationService(session).operable_server_ids(user)
    counts = dict(
        (
            await session.execute(
                select(McpTool.server_id, func.count())
                .where(McpTool.is_available.is_(True))
                .group_by(McpTool.server_id)
            )
        ).all()
    )
    return [
        _out(
            s,
            registry,
            can_operate=operable is None or s.id in operable,
            tool_count=counts.get(s.id, 0),
        )
        for s in servers
    ]


@router.post("", response_model=ServerOut, status_code=status.HTTP_201_CREATED)
async def register_server(body: ServerCreate, actor: Admin, registry: RegistryDep) -> ServerOut:
    """Register a server. Admin only: a stdio server runs a program on the gateway host."""
    server = await registry.create(
        actor,
        name=body.name,
        description=body.description,
        transport=body.transport,
        config=body.config,
        auth_config=body.auth_config,
        enabled=body.enabled,
    )
    return _out(server, registry, can_operate=True)


@router.get("/{server_id}", response_model=ServerOut)
async def get_server(
    server_id: uuid.UUID, user: Reader, registry: RegistryDep, session: SessionDep
) -> ServerOut:
    server = await registry.get(server_id)
    can_operate = await AuthorizationService(session).can_operate_server(user, server_id)
    return _out(server, registry, can_operate=can_operate)


@router.patch("/{server_id}", response_model=ServerOut)
async def update_server(
    server_id: uuid.UUID, body: ServerUpdate, actor: Admin, registry: RegistryDep
) -> ServerOut:
    fields = body.model_fields_set
    server = await registry.update(
        actor,
        server_id,
        name=body.name,
        description=body.description,
        config=body.config if "config" in fields else None,
        auth_config=body.auth_config if "auth_config" in fields else None,
    )
    return _out(server, registry, can_operate=True)


@router.delete("/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_server(server_id: uuid.UUID, actor: Admin, registry: RegistryDep) -> None:
    await registry.delete(actor, server_id)


@router.post("/{server_id}/enable", response_model=ServerOut)
async def enable_server(server_id: uuid.UUID, actor: Operator, registry: RegistryDep) -> ServerOut:
    return _out(await registry.set_enabled(actor, server_id, True), registry, can_operate=True)


@router.post("/{server_id}/disable", response_model=ServerOut)
async def disable_server(server_id: uuid.UUID, actor: Operator, registry: RegistryDep) -> ServerOut:
    """Disable a server: disconnects it and blocks every tool it exposes."""
    return _out(await registry.set_enabled(actor, server_id, False), registry, can_operate=True)


@router.post("/{server_id}/connect", response_model=ServerOut)
async def connect_server(server_id: uuid.UUID, actor: Operator, registry: RegistryDep) -> ServerOut:
    """Connect and discover. Returns once the attempt has succeeded or failed;
    inspect ``health_status`` and ``last_error``."""
    server, _ = await registry.connect(actor, server_id)
    return _out(server, registry, can_operate=True)


@router.post("/{server_id}/disconnect", response_model=ServerOut)
async def disconnect_server(
    server_id: uuid.UUID, actor: Operator, registry: RegistryDep
) -> ServerOut:
    return _out(await registry.disconnect(actor, server_id), registry, can_operate=True)


@router.post("/{server_id}/refresh", response_model=SyncReportOut)
async def refresh_server(
    server_id: uuid.UUID, actor: Operator, registry: RegistryDep
) -> SyncReportOut:
    """Re-run discovery of tools, resources and prompts for a connected server."""
    return SyncReportOut(**asdict(await registry.refresh(actor, server_id)))


@router.get("/{server_id}/health", response_model=HealthOut)
async def server_health(server_id: uuid.UUID, _: Reader, registry: RegistryDep) -> HealthOut:
    return HealthOut(**asdict(await registry.health(server_id)))
