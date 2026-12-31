import uuid
from collections.abc import Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import McpServer, McpTool, UserServerPermission, UserToolPermission


class PermissionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_server_grant(
        self, user_id: uuid.UUID, server_id: uuid.UUID
    ) -> UserServerPermission | None:
        result = await self._s.execute(
            select(UserServerPermission).where(
                UserServerPermission.user_id == user_id,
                UserServerPermission.server_id == server_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_tool_grant(
        self, user_id: uuid.UUID, tool_id: uuid.UUID
    ) -> UserToolPermission | None:
        result = await self._s.execute(
            select(UserToolPermission).where(
                UserToolPermission.user_id == user_id, UserToolPermission.tool_id == tool_id
            )
        )
        return result.scalar_one_or_none()

    async def server_grants_for(self, user_id: uuid.UUID) -> dict[uuid.UUID, str]:
        result = await self._s.execute(
            select(UserServerPermission.server_id, UserServerPermission.access_level).where(
                UserServerPermission.user_id == user_id
            )
        )
        return {row.server_id: row.access_level for row in result}

    async def tool_grants_for(self, user_id: uuid.UUID) -> dict[uuid.UUID, str]:
        result = await self._s.execute(
            select(UserToolPermission.tool_id, UserToolPermission.effect).where(
                UserToolPermission.user_id == user_id
            )
        )
        return {row.tool_id: row.effect for row in result}

    async def list_server_grants(
        self, user_id: uuid.UUID
    ) -> Sequence[tuple[UserServerPermission, McpServer]]:
        result = await self._s.execute(
            select(UserServerPermission, McpServer)
            .join(McpServer, McpServer.id == UserServerPermission.server_id)
            .where(UserServerPermission.user_id == user_id)
            .order_by(McpServer.name)
        )
        return [(row[0], row[1]) for row in result]

    async def list_tool_grants(
        self, user_id: uuid.UUID
    ) -> Sequence[tuple[UserToolPermission, McpTool]]:
        result = await self._s.execute(
            select(UserToolPermission, McpTool)
            .join(McpTool, McpTool.id == UserToolPermission.tool_id)
            .where(UserToolPermission.user_id == user_id)
            .order_by(McpTool.name)
        )
        return [(row[0], row[1]) for row in result]

    def add(self, grant: UserServerPermission | UserToolPermission) -> None:
        self._s.add(grant)

    async def delete_server_grant(self, user_id: uuid.UUID, server_id: uuid.UUID) -> bool:
        result = await self._s.execute(
            delete(UserServerPermission).where(
                UserServerPermission.user_id == user_id,
                UserServerPermission.server_id == server_id,
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def delete_tool_grant(self, user_id: uuid.UUID, tool_id: uuid.UUID) -> bool:
        result = await self._s.execute(
            delete(UserToolPermission).where(
                UserToolPermission.user_id == user_id, UserToolPermission.tool_id == tool_id
            )
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]
