"""FastAPI dependencies: container access, DB session, authentication, permissions."""

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Annotated

import structlog
from fastapi import Depends, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import Forbidden, Unauthorized
from app.core.rbac import Permission
from app.core.security import decode_access_token
from app.models import User
from app.repositories.users import UserRepository
from app.services.rate_limiter import enforce_rate_limit

if TYPE_CHECKING:
    from app.container import Container

_bearer = HTTPBearer(auto_error=False, description="Access token from /auth/login")


def get_container(request: Request) -> "Container":
    container: Container = request.app.state.container
    return container


ContainerDep = Annotated["Container", Depends(get_container)]


def get_app_settings(container: ContainerDep) -> Settings:
    return container.settings


SettingsDep = Annotated[Settings, Depends(get_app_settings)]


async def get_session(container: ContainerDep) -> AsyncIterator[AsyncSession]:
    async with container.db.session() as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: SessionDep,
    container: ContainerDep,
) -> User:
    if credentials is None:
        raise Unauthorized("Authentication required")
    user_id = decode_access_token(container.settings, credentials.credentials)
    # Loaded on every request: deactivation and role changes apply immediately.
    user = await UserRepository(session).get(user_id)
    if user is None or not user.is_active:
        raise Unauthorized("Account is disabled or no longer exists")
    structlog.contextvars.bind_contextvars(user_id=str(user.id))
    # End the read transaction so the connection goes back to the pool. A
    # request that then runs a long tool call (which uses its own short
    # sessions) must not sit on a pooled connection the whole time; under load
    # that starves the pool.
    await session.commit()
    await enforce_rate_limit(
        container.rate_limiter,
        f"api:{user.id}",
        container.settings.rate_limit_api_per_minute,
        fail_open=True,
    )
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require(*permissions: Permission) -> Callable[[User], Awaitable[User]]:
    """Dependency factory: the caller must hold every listed permission."""

    async def dependency(user: CurrentUser) -> User:
        missing = [p for p in permissions if not user.has_permission(p)]
        if missing:
            raise Forbidden(f"Missing permission: {', '.join(missing)}")
        return user

    return dependency


class Pagination:
    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> None:
        self.limit = limit
        self.offset = offset


PaginationDep = Annotated[Pagination, Depends()]
