"""Bridges the server registry (database) and the client manager (live connections).

The manager knows nothing about the database; the registry service knows
nothing about live sessions. This class turns a stored server into a
connection spec, and turns connection events back into stored state.
"""

import uuid

from sqlalchemy import update

from app.core.config import Settings
from app.core.errors import NotFound
from app.core.logging import get_logger
from app.core.security import SecretBox
from app.database.session import Database
from app.models import HealthStatus, McpServer, Transport
from app.repositories.mcp import McpRepository
from app.services.mcp_client_manager import ConnectionSpec, ConnectionState, McpClientManager
from app.services.server_config import validate_auth_config, validate_connection_config
from app.services.tool_discovery import DiscoveryService, SyncReport

logger = get_logger(__name__)


class ConnectionRuntime:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        manager: McpClientManager,
        discovery: DiscoveryService,
        secret_box: SecretBox,
    ) -> None:
        self._settings = settings
        self._db = db
        self._manager = manager
        self._discovery = discovery
        self._secret_box = secret_box
        manager.set_events(self)

    def build_spec(self, server: McpServer) -> ConnectionSpec:
        # Re-validated on every connect: the allowlist or network policy may
        # have been tightened since the server was registered.
        config = validate_connection_config(server.transport, server.config, self._settings)
        auth = validate_auth_config(
            server.transport,
            self._secret_box.decrypt(server.auth_config_encrypted)
            if server.auth_config_encrypted
            else {},
        )
        if server.transport == Transport.STDIO:
            return ConnectionSpec(
                server_id=server.id,
                name=server.name,
                transport=server.transport,
                command=config["command"],
                args=tuple(config.get("args", [])),
                cwd=config.get("cwd"),
                env=auth.env,
            )
        return ConnectionSpec(
            server_id=server.id,
            name=server.name,
            transport=server.transport,
            url=config["url"],
            headers=auth.headers,
        )

    async def connect(self, server_id: uuid.UUID, *, wait: bool = True) -> ConnectionState:
        async with self._db.session() as session:
            server = await McpRepository(session).get_server(server_id)
            if server is None:
                raise NotFound("Server not found")
            spec = self.build_spec(server)
        await self._manager.start(spec)
        if not wait:
            return self._manager.state(server_id)
        return await self._manager.wait_until_settled(
            server_id, self._settings.mcp_connect_timeout_seconds + 5
        )

    async def disconnect(self, server_id: uuid.UUID) -> None:
        await self._manager.stop(server_id)
        # stop() already reported DISCONNECTED if a supervisor existed; this
        # covers a server that was never started in this process.
        await self.on_state_change(server_id, ConnectionState())

    async def refresh(self, server_id: uuid.UUID) -> SyncReport:
        return await self._discovery.sync(server_id)

    async def start_enabled_servers(self) -> None:
        """Called at gateway start-up. Never raises: one bad server must not
        stop the gateway (or the other servers) from coming up."""
        async with self._db.session() as session:
            servers = await McpRepository(session).list_servers(enabled_only=True)
        for server in servers:
            try:
                await self._manager.start(self.build_spec(server))
            except Exception as exc:
                logger.error("mcp_autoconnect_failed", server=server.name, error=str(exc))
                await self.on_state_change(
                    server.id, ConnectionState(status=HealthStatus.FAILED, last_error=str(exc))
                )

    async def reset_stale_statuses(self) -> None:
        """At start-up no connection exists yet, whatever the last run recorded."""
        async with self._db.session() as session:
            await session.execute(
                update(McpServer)
                .where(McpServer.health_status != HealthStatus.DISCONNECTED)
                .values(health_status=HealthStatus.DISCONNECTED)
            )
            await session.commit()

    # --- ConnectionEvents ---

    async def on_state_change(self, server_id: uuid.UUID, state: ConnectionState) -> None:
        values: dict[str, object] = {
            "health_status": state.status,
            "last_error": state.last_error,
        }
        if state.status == HealthStatus.CONNECTED and state.connected_at is not None:
            values["last_connected_at"] = state.connected_at
        if state.last_health_check_at is not None:
            values["last_health_check_at"] = state.last_health_check_at
        async with self._db.session() as session:
            await session.execute(
                update(McpServer).where(McpServer.id == server_id).values(**values)
            )
            await session.commit()

    async def on_connected(self, server_id: uuid.UUID) -> None:
        await self._discovery.sync(server_id)

    async def on_capabilities_changed(self, server_id: uuid.UUID) -> None:
        await self._discovery.sync(server_id)
