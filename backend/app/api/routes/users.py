import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status

from app.api.deps import ContainerDep, PaginationDep, SessionDep, require
from app.core.rbac import Permission
from app.models import User
from app.repositories.users import UserRepository
from app.schemas.auth import (
    RoleOut,
    ServerGrantIn,
    ServerGrantOut,
    ToolGrantIn,
    ToolGrantOut,
    UserCreate,
    UserGrantsOut,
    UserOut,
    UserUpdate,
)
from app.schemas.common import Page
from app.services.auth_service import AuthService
from app.services.user_service import UserService

router = APIRouter(tags=["users"])

Reader = Annotated[User, Depends(require(Permission.USERS_READ))]
Manager = Annotated[User, Depends(require(Permission.USERS_MANAGE))]


def get_user_service(session: SessionDep, container: ContainerDep) -> UserService:
    return UserService(session, container.audit)


UserServiceDep = Annotated[UserService, Depends(get_user_service)]


@router.get("/roles", response_model=list[RoleOut])
async def list_roles(_: Reader, session: SessionDep) -> list[RoleOut]:
    roles = await UserRepository(session).list_roles()
    return [
        RoleOut(
            name=r.name,
            description=r.description,
            permissions=sorted(p.name for p in r.permissions),
        )
        for r in roles
    ]


@router.get("/users", response_model=Page[UserOut])
async def list_users(_: Reader, service: UserServiceDep, page: PaginationDep) -> Page[UserOut]:
    users, total = await service.list_users(limit=page.limit, offset=page.offset)
    return Page(
        items=[UserOut.from_user(u) for u in users],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
async def create_user(
    body: UserCreate, actor: Manager, session: SessionDep, container: ContainerDep
) -> UserOut:
    service = AuthService(session, container.settings, container.audit)
    user = await service.create_user(
        body.email, body.password, body.full_name, body.role, actor=actor
    )
    return UserOut.from_user(user)


@router.get("/users/{user_id}", response_model=UserOut)
async def get_user(user_id: uuid.UUID, _: Reader, service: UserServiceDep) -> UserOut:
    return UserOut.from_user(await service.get(user_id))


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: uuid.UUID, body: UserUpdate, actor: Manager, service: UserServiceDep
) -> UserOut:
    user = await service.update(
        actor, user_id, role_name=body.role, is_active=body.is_active, full_name=body.full_name
    )
    return UserOut.from_user(user)


@router.get("/users/{user_id}/permissions", response_model=UserGrantsOut)
async def get_user_permissions(
    user_id: uuid.UUID, _: Reader, service: UserServiceDep
) -> UserGrantsOut:
    servers, tools = await service.list_grants(user_id)
    return UserGrantsOut(
        servers=[
            ServerGrantOut(server_id=s.id, server_name=s.name, access_level=g.access_level)
            for g, s in servers
        ],
        tools=[
            ToolGrantOut(
                tool_id=t.id,
                tool_name=t.name,
                server_id=t.server_id,
                server_name=t.server.name,
                effect=g.effect,
            )
            for g, t in tools
        ],
    )


@router.put("/users/{user_id}/servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def set_server_grant(
    user_id: uuid.UUID,
    server_id: uuid.UUID,
    body: ServerGrantIn,
    actor: Manager,
    service: UserServiceDep,
) -> None:
    await service.set_server_grant(actor, user_id, server_id, body.access_level)


@router.delete("/users/{user_id}/servers/{server_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_server_grant(
    user_id: uuid.UUID, server_id: uuid.UUID, actor: Manager, service: UserServiceDep
) -> None:
    await service.remove_server_grant(actor, user_id, server_id)


@router.put("/users/{user_id}/tools/{tool_id}", status_code=status.HTTP_204_NO_CONTENT)
async def set_tool_grant(
    user_id: uuid.UUID,
    tool_id: uuid.UUID,
    body: ToolGrantIn,
    actor: Manager,
    service: UserServiceDep,
) -> None:
    await service.set_tool_grant(actor, user_id, tool_id, body.effect)


@router.delete("/users/{user_id}/tools/{tool_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_tool_grant(
    user_id: uuid.UUID, tool_id: uuid.UUID, actor: Manager, service: UserServiceDep
) -> None:
    await service.remove_tool_grant(actor, user_id, tool_id)
