"""Authorization decisions. The single place where "may this user do this?" is answered."""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import Permission, RoleName
from app.models import McpServer, McpTool, PermissionEffect, ServerAccess, User
from app.repositories.permissions import PermissionRepository


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    requires_approval: bool = False


def _deny(reason: str) -> Decision:
    return Decision(False, reason)


class AuthorizationService:
    def __init__(self, session: AsyncSession) -> None:
        self._grants = PermissionRepository(session)

    @staticmethod
    def _evaluate_tool(
        user: User, tool: McpTool, server_grant: str | None, tool_grant: str | None
    ) -> Decision:
        # Order matters: cheapest and most general checks first, and an
        # explicit deny is evaluated before any path that could allow.
        if not user.is_active:
            return _deny("Account is disabled")
        if not user.has_permission(Permission.TOOLS_EXECUTE):
            return _deny("Your role does not permit executing tools")
        if not tool.server.enabled:
            return _deny("The server is disabled")
        if not tool.enabled:
            return _deny("The tool is disabled")
        if not tool.is_available:
            return _deny("The tool is no longer offered by its server")
        if tool_grant == PermissionEffect.DENY:
            return _deny("You have been explicitly denied this tool")
        if user.role.name != RoleName.ADMIN:
            if server_grant is None:
                return _deny("You have not been granted access to this server")
            if tool_grant != PermissionEffect.ALLOW:
                return _deny("You have not been granted this tool")
        return Decision(True, "allowed", requires_approval=tool.requires_approval)

    async def authorize_tool(self, user: User, tool: McpTool) -> Decision:
        server_grant = await self._grants.get_server_grant(user.id, tool.server_id)
        tool_grant = await self._grants.get_tool_grant(user.id, tool.id)
        return self._evaluate_tool(
            user,
            tool,
            server_grant.access_level if server_grant else None,
            tool_grant.effect if tool_grant else None,
        )

    async def authorize_tools(
        self, user: User, tools: Iterable[McpTool]
    ) -> dict[uuid.UUID, Decision]:
        """Same decision as ``authorize_tool`` for many tools, in two queries."""
        server_grants = await self._grants.server_grants_for(user.id)
        tool_grants = await self._grants.tool_grants_for(user.id)
        return {
            tool.id: self._evaluate_tool(
                user, tool, server_grants.get(tool.server_id), tool_grants.get(tool.id)
            )
            for tool in tools
        }

    async def authorize_server_read(self, user: User, server: McpServer) -> Decision:
        """Reading a server's resources or prompts: server-level access suffices."""
        if not user.is_active:
            return _deny("Account is disabled")
        if not server.enabled:
            return _deny("The server is disabled")
        if user.role.name == RoleName.ADMIN:
            return Decision(True, "allowed")
        if not user.has_permission(Permission.TOOLS_EXECUTE):
            return _deny("Your role does not permit using server capabilities")
        if await self._grants.get_server_grant(user.id, server.id) is None:
            return _deny("You have not been granted access to this server")
        return Decision(True, "allowed")

    async def can_operate_server(self, user: User, server_id: uuid.UUID) -> bool:
        """Connect / disconnect / refresh / enable / disable a server."""
        if user.has_permission(Permission.SERVERS_MANAGE):
            return True
        if not user.has_permission(Permission.SERVERS_OPERATE):
            return False
        grant = await self._grants.get_server_grant(user.id, server_id)
        return grant is not None and grant.access_level == ServerAccess.MANAGE

    async def operable_server_ids(self, user: User) -> set[uuid.UUID] | None:
        """Servers the user may operate. ``None`` means all of them."""
        if user.has_permission(Permission.SERVERS_MANAGE):
            return None
        if not user.has_permission(Permission.SERVERS_OPERATE):
            return set()
        grants = await self._grants.server_grants_for(user.id)
        return {sid for sid, level in grants.items() if level == ServerAccess.MANAGE}
