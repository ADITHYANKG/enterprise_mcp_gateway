import uuid
from collections.abc import Sequence

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import McpPrompt, McpResource, McpServer, McpTool


def _like(term: str) -> str:
    # Escape LIKE wildcards so a search for "100%" is literal.
    escaped = term.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    return f"%{escaped.lower()}%"


class McpRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    # --- servers ---

    async def get_server(self, server_id: uuid.UUID) -> McpServer | None:
        return await self._s.get(McpServer, server_id)

    async def list_servers(self, *, enabled_only: bool = False) -> Sequence[McpServer]:
        stmt = select(McpServer).order_by(McpServer.name)
        if enabled_only:
            stmt = stmt.where(McpServer.enabled.is_(True))
        return (await self._s.execute(stmt)).scalars().all()

    async def server_name_or_slug_exists(
        self, *, name: str | None = None, slug: str | None = None, exclude: uuid.UUID | None = None
    ) -> bool:
        conditions = []
        if name is not None:
            conditions.append(func.lower(McpServer.name) == name.lower())
        if slug is not None:
            conditions.append(McpServer.slug == slug)
        stmt = select(func.count()).select_from(McpServer).where(or_(*conditions))
        if exclude is not None:
            stmt = stmt.where(McpServer.id != exclude)
        return bool(await self._s.scalar(stmt))

    # --- tools ---

    async def get_tool(self, tool_id: uuid.UUID) -> McpTool | None:
        return await self._s.get(McpTool, tool_id)

    async def tools_for_server(self, server_id: uuid.UUID) -> Sequence[McpTool]:
        result = await self._s.execute(select(McpTool).where(McpTool.server_id == server_id))
        return result.scalars().all()

    async def search_tools(
        self,
        *,
        server_id: uuid.UUID | None = None,
        search: str | None = None,
        enabled: bool | None = None,
        available: bool | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> tuple[Sequence[McpTool], int]:
        stmt = select(McpTool).join(McpServer, McpServer.id == McpTool.server_id)
        if server_id is not None:
            stmt = stmt.where(McpTool.server_id == server_id)
        if enabled is not None:
            stmt = stmt.where(McpTool.enabled.is_(enabled))
        if available is not None:
            stmt = stmt.where(McpTool.is_available.is_(available))
        if search:
            pattern = _like(search)
            stmt = stmt.where(
                or_(
                    func.lower(McpTool.name).like(pattern, escape="\\"),
                    func.lower(McpTool.description).like(pattern, escape="\\"),
                    func.lower(McpServer.name).like(pattern, escape="\\"),
                )
            )
        total = await self._s.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        stmt = stmt.order_by(McpServer.name, McpTool.name).offset(offset)
        if limit is not None:
            stmt = stmt.limit(limit)
        return (await self._s.execute(stmt)).scalars().unique().all(), total

    # --- resources / prompts ---

    async def get_resource(self, resource_id: uuid.UUID) -> McpResource | None:
        return await self._s.get(McpResource, resource_id)

    async def get_prompt(self, prompt_id: uuid.UUID) -> McpPrompt | None:
        return await self._s.get(McpPrompt, prompt_id)

    async def resources(self, server_id: uuid.UUID | None = None) -> Sequence[McpResource]:
        stmt = select(McpResource).order_by(McpResource.uri)
        if server_id is not None:
            stmt = stmt.where(McpResource.server_id == server_id)
        return (await self._s.execute(stmt)).scalars().unique().all()

    async def prompts(self, server_id: uuid.UUID | None = None) -> Sequence[McpPrompt]:
        stmt = select(McpPrompt).order_by(McpPrompt.name)
        if server_id is not None:
            stmt = stmt.where(McpPrompt.server_id == server_id)
        return (await self._s.execute(stmt)).scalars().unique().all()
