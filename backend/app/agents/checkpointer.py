"""Database-backed LangGraph checkpointer."""

import asyncio
import sys
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_POOL_KWARGS = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}


class ThreadedPostgresSaver(PostgresSaver):
    """The synchronous PostgreSQL saver, driven from worker threads.

    Needed on Windows only. Stdio MCP servers require asyncio's Proactor event
    loop (the only one with subprocess support there), while psycopg's async
    mode cannot run on it. Running the sync saver in threads satisfies both.
    """

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        def collect() -> list[CheckpointTuple]:
            items: Iterator[CheckpointTuple] = self.list(
                config, filter=filter, before=before, limit=limit
            )
            return list(items)

        for item in await asyncio.to_thread(collect):
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await asyncio.to_thread(self.put, config, checkpoint, metadata, new_versions)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await asyncio.to_thread(self.put_writes, config, writes, task_id, task_path)

    async def adelete_thread(self, thread_id: str) -> None:
        await asyncio.to_thread(self.delete_thread, thread_id)


def resolve_backend(settings: Settings) -> str:
    if settings.checkpointer_backend != "auto":
        return settings.checkpointer_backend
    is_postgres = settings.database_url.get_secret_value().startswith("postgresql")
    return "postgres" if is_postgres else "memory"


def _conninfo(settings: Settings) -> str:
    url = settings.database_url.get_secret_value()
    # SQLAlchemy URL -> libpq URL (drop the "+driver" part).
    scheme, _, rest = url.partition("://")
    return f"{scheme.split('+')[0]}://{rest}"


@asynccontextmanager
async def open_checkpointer(settings: Settings) -> AsyncIterator[BaseCheckpointSaver[Any]]:
    if resolve_backend(settings) == "memory":
        logger.warning("checkpointer_in_memory", detail="workflow state is lost on restart")
        yield InMemorySaver()
        return

    conninfo = _conninfo(settings)
    proactor = sys.platform == "win32" and isinstance(
        asyncio.get_running_loop(),
        asyncio.ProactorEventLoop,  # type: ignore[attr-defined,unused-ignore]
    )
    if proactor:
        pool = ConnectionPool(conninfo, max_size=10, open=False, kwargs=_POOL_KWARGS)
        await asyncio.to_thread(pool.open, True)
        try:
            saver = ThreadedPostgresSaver(pool)  # type: ignore[arg-type]
            await asyncio.to_thread(saver.setup)
            yield saver
        finally:
            await asyncio.to_thread(pool.close)
        return

    async with AsyncConnectionPool(
        conninfo, max_size=10, open=False, kwargs=_POOL_KWARGS
    ) as async_pool:
        async_saver = AsyncPostgresSaver(async_pool)  # type: ignore[arg-type]
        await async_saver.setup()
        yield async_saver
