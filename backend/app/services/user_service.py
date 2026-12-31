"""User administration and per-user grants."""

import uuid
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import Conflict, NotFound
from app.core.rbac import RoleName
from app.models import (
    McpServer,
    McpTool,
    PermissionEffect,
    ServerAccess,
    User,
    UserServerPermission,
    UserToolPermission,
)
from app.repositories.permissions import PermissionRepository
from app.repositories.users import UserRepository
from app.services.audit_service import AuditService


class UserService:
    def __init__(self, session: AsyncSession, audit: AuditService) -> None:
        self._s = session
        self._audit = audit
        self._users = UserRepository(session)
        self._grants = PermissionRepository(session)

    async def get(self, user_id: uuid.UUID) -> User:
        user = await self._users.get(user_id)
        if user is None:
            raise NotFound("User not found")
        return user

    async def list_users(self, *, limit: int, offset: int) -> tuple[Sequence[User], int]:
        return await self._users.list_users(limit=limit, offset=offset)

    async def update(
        self,
        actor: User,
        user_id: uuid.UUID,
        *,
        role_name: str | None = None,
        is_active: bool | None = None,
        full_name: str | None = None,
    ) -> User:
        user = await self.get(user_id)
        changes: dict[str, object] = {}

        if role_name is not None and role_name != user.role.name:
            role = await self._users.get_role(role_name)
            if role is None:
                raise Conflict(f"Unknown role: {role_name}")
            if user.id == actor.id:
                raise Conflict("You cannot change your own role")
            await self._guard_last_admin(user)
            changes["role"] = {"from": user.role.name, "to": role.name}
            user.role = role
            user.role_id = role.id

        if is_active is not None and is_active != user.is_active:
            if not is_active:
                if user.id == actor.id:
                    raise Conflict("You cannot deactivate your own account")
                await self._guard_last_admin(user)
            changes["is_active"] = is_active
            user.is_active = is_active

        if full_name is not None and full_name != user.full_name:
            changes["full_name"] = full_name
            user.full_name = full_name

        if "role" in changes or changes.get("is_active") is False:
            # A privilege change takes effect now, not when tokens expire.
            await self._users.revoke_all_for_user(user.id)

        if changes:
            await self._audit.record(
                "user.updated",
                actor=actor,
                resource_type="user",
                resource_id=user.id,
                details=changes,
                session=self._s,
            )
        await self._s.commit()
        await self._s.refresh(user)
        return user

    async def _guard_last_admin(self, user: User) -> None:
        if user.role.name != RoleName.ADMIN or not user.is_active:
            return
        if await self._users.count_active_with_role(user.role_id) <= 1:
            raise Conflict("The last active administrator cannot be demoted or deactivated")

    # --- grants ---

    async def list_grants(
        self, user_id: uuid.UUID
    ) -> tuple[
        Sequence[tuple[UserServerPermission, McpServer]],
        Sequence[tuple[UserToolPermission, McpTool]],
    ]:
        await self.get(user_id)
        return (
            await self._grants.list_server_grants(user_id),
            await self._grants.list_tool_grants(user_id),
        )

    async def set_server_grant(
        self, actor: User, user_id: uuid.UUID, server_id: uuid.UUID, access_level: ServerAccess
    ) -> None:
        user = await self.get(user_id)
        if await self._s.get(McpServer, server_id) is None:
            raise NotFound("Server not found")
        grant = await self._grants.get_server_grant(user_id, server_id)
        if grant is None:
            grant = UserServerPermission(user_id=user_id, server_id=server_id)
            self._grants.add(grant)
        grant.access_level = access_level
        grant.granted_by = actor.id
        await self._audit.record(
            "permission.server.granted",
            actor=actor,
            resource_type="server",
            resource_id=server_id,
            details={"user": user.email, "access_level": access_level},
            session=self._s,
        )
        await self._s.commit()

    async def remove_server_grant(
        self, actor: User, user_id: uuid.UUID, server_id: uuid.UUID
    ) -> None:
        if not await self._grants.delete_server_grant(user_id, server_id):
            raise NotFound("Grant not found")
        await self._audit.record(
            "permission.server.revoked",
            actor=actor,
            resource_type="server",
            resource_id=server_id,
            details={"user_id": str(user_id)},
            session=self._s,
        )
        await self._s.commit()

    async def set_tool_grant(
        self, actor: User, user_id: uuid.UUID, tool_id: uuid.UUID, effect: PermissionEffect
    ) -> None:
        user = await self.get(user_id)
        tool = await self._s.get(McpTool, tool_id)
        if tool is None:
            raise NotFound("Tool not found")
        grant = await self._grants.get_tool_grant(user_id, tool_id)
        if grant is None:
            grant = UserToolPermission(user_id=user_id, tool_id=tool_id)
            self._grants.add(grant)
        grant.effect = effect
        grant.granted_by = actor.id
        await self._audit.record(
            "permission.tool.granted",
            actor=actor,
            resource_type="tool",
            resource_id=tool_id,
            details={"user": user.email, "tool": tool.name, "effect": effect},
            session=self._s,
        )
        await self._s.commit()

    async def remove_tool_grant(self, actor: User, user_id: uuid.UUID, tool_id: uuid.UUID) -> None:
        if not await self._grants.delete_tool_grant(user_id, tool_id):
            raise NotFound("Grant not found")
        await self._audit.record(
            "permission.tool.revoked",
            actor=actor,
            resource_type="tool",
            resource_id=tool_id,
            details={"user_id": str(user_id)},
            session=self._s,
        )
        await self._s.commit()
