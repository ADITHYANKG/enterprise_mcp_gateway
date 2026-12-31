"""MCP server registry: the stored definition and desired state of each server."""

import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, Conflict, NotFound
from app.core.security import SecretBox
from app.database.base import utcnow
from app.models import HealthStatus, McpServer, Transport, User
from app.repositories.mcp import McpRepository
from app.services.audit_service import AuditService
from app.services.connection_runtime import ConnectionRuntime
from app.services.mcp_client_manager import ConnectionState, McpClientManager
from app.services.server_config import validate_auth_config, validate_connection_config
from app.services.ssrf import resolve_public_addresses
from app.services.tool_discovery import SyncReport

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    slug = _SLUG_STRIP.sub("_", name.lower()).strip("_")[:40]
    return slug or "server"


@dataclass(frozen=True)
class HealthReport:
    status: str
    healthy: bool
    latency_ms: float | None
    last_error: str | None
    checked_at: datetime
    attempts: int
    server_name: str | None
    server_version: str | None


class ServerRegistry:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        secret_box: SecretBox,
        audit: AuditService,
        runtime: ConnectionRuntime,
        manager: McpClientManager,
    ) -> None:
        self._s = session
        self._settings = settings
        self._secret_box = secret_box
        self._audit = audit
        self._runtime = runtime
        self._manager = manager
        self._repo = McpRepository(session)

    async def get(self, server_id: uuid.UUID) -> McpServer:
        server = await self._repo.get_server(server_id)
        if server is None:
            raise NotFound("Server not found")
        return server

    async def list_servers(self) -> Sequence[McpServer]:
        return await self._repo.list_servers()

    def auth_keys(self, server: McpServer) -> dict[str, list[str]]:
        """Names (never values) of the configured secrets, for display."""
        if not server.auth_config_encrypted:
            return {"env": [], "headers": []}
        auth = self._secret_box.decrypt(server.auth_config_encrypted)
        return {
            "env": sorted(auth.get("env", {})),
            "headers": sorted(auth.get("headers", {})),
        }

    async def _validate_config(self, transport: str, config: dict[str, Any]) -> dict[str, Any]:
        normalised = validate_connection_config(transport, config, self._settings)
        if transport == Transport.STREAMABLE_HTTP:
            # Resolve now so the administrator gets an immediate answer. The
            # binding check is the one made at connect time, on the socket.
            parts = urlsplit(normalised["url"])
            assert parts.hostname is not None  # noqa: S101 - validated above
            await resolve_public_addresses(
                parts.hostname,
                parts.port or (443 if parts.scheme == "https" else 80),
                allow_private=self._settings.mcp_allow_private_network_targets,
            )
        return normalised

    async def create(
        self,
        actor: User,
        *,
        name: str,
        description: str,
        transport: str,
        config: dict[str, Any],
        auth_config: dict[str, Any] | None,
        enabled: bool,
    ) -> McpServer:
        if await self._repo.server_name_or_slug_exists(name=name):
            raise Conflict("A server with this name already exists")
        normalised = await self._validate_config(transport, config)
        auth = validate_auth_config(transport, auth_config or {})

        slug = base = slugify(name)
        suffix = 2
        while await self._repo.server_name_or_slug_exists(slug=slug):
            slug = f"{base}_{suffix}"
            suffix += 1

        server = McpServer(
            name=name,
            slug=slug,
            description=description,
            transport=transport,
            config=normalised,
            auth_config_encrypted=(
                None if auth.is_empty() else self._secret_box.encrypt(auth.model_dump())
            ),
            enabled=enabled,
        )
        self._s.add(server)
        await self._s.flush()
        await self._audit.record(
            "server.registered",
            actor=actor,
            resource_type="server",
            resource_id=server.id,
            # Configuration is recorded; credentials never are.
            details={"name": name, "transport": transport, "config": normalised},
            session=self._s,
        )
        await self._s.commit()
        return server

    async def update(
        self,
        actor: User,
        server_id: uuid.UUID,
        *,
        name: str | None = None,
        description: str | None = None,
        config: dict[str, Any] | None = None,
        auth_config: dict[str, Any] | None = None,
    ) -> McpServer:
        """``auth_config=None`` keeps the stored secrets; ``{}`` clears them."""
        server = await self.get(server_id)
        changed: list[str] = []
        reconnect = False

        if name is not None and name != server.name:
            if await self._repo.server_name_or_slug_exists(name=name, exclude=server.id):
                raise Conflict("A server with this name already exists")
            server.name = name  # the slug is stable: tool aliases must not change
            changed.append("name")
        if description is not None and description != server.description:
            server.description = description
            changed.append("description")
        if config is not None:
            normalised = await self._validate_config(server.transport, config)
            if normalised != server.config:
                server.config = normalised
                changed.append("config")
                reconnect = True
        if auth_config is not None:
            auth = validate_auth_config(server.transport, auth_config)
            server.auth_config_encrypted = (
                None if auth.is_empty() else self._secret_box.encrypt(auth.model_dump())
            )
            changed.append("auth_config")
            reconnect = True

        if changed:
            await self._audit.record(
                "server.updated",
                actor=actor,
                resource_type="server",
                resource_id=server.id,
                details={"changed": changed},
                session=self._s,
            )
        await self._s.commit()
        if reconnect and self._manager.is_managed(server.id):
            # A live connection must not keep running on superseded settings.
            await self._runtime.connect(server.id, wait=False)
        await self._s.refresh(server)
        return server

    async def delete(self, actor: User, server_id: uuid.UUID) -> None:
        server = await self.get(server_id)
        await self._manager.stop(server.id)
        await self._audit.record(
            "server.removed",
            actor=actor,
            resource_type="server",
            resource_id=server.id,
            details={"name": server.name},
            session=self._s,
        )
        await self._s.delete(server)
        await self._s.commit()

    async def set_enabled(self, actor: User, server_id: uuid.UUID, enabled: bool) -> McpServer:
        server = await self.get(server_id)
        if server.enabled != enabled:
            server.enabled = enabled
            await self._audit.record(
                "server.enabled" if enabled else "server.disabled",
                actor=actor,
                resource_type="server",
                resource_id=server.id,
                session=self._s,
            )
            await self._s.commit()
            if not enabled:
                await self._runtime.disconnect(server.id)
        await self._s.refresh(server)
        return server

    async def connect(self, actor: User, server_id: uuid.UUID) -> tuple[McpServer, ConnectionState]:
        server = await self.get(server_id)
        if not server.enabled:
            raise Conflict("Server is disabled; enable it before connecting")
        await self._s.commit()  # release the read before the runtime writes status
        try:
            state = await self._runtime.connect(server.id)
        except AppError as exc:
            await self._audit.record(
                "server.connect",
                actor=actor,
                resource_type="server",
                resource_id=server.id,
                outcome="failure",
                details={"error": exc.message},
            )
            raise
        await self._audit.record(
            "server.connect",
            actor=actor,
            resource_type="server",
            resource_id=server.id,
            outcome="success" if state.status == HealthStatus.CONNECTED else "failure",
            details={"status": state.status, "error": state.last_error},
        )
        await self._s.refresh(server)
        return server, state

    async def disconnect(self, actor: User, server_id: uuid.UUID) -> McpServer:
        server = await self.get(server_id)
        await self._s.commit()
        await self._runtime.disconnect(server.id)
        await self._audit.record(
            "server.disconnect", actor=actor, resource_type="server", resource_id=server.id
        )
        await self._s.refresh(server)
        return server

    async def refresh(self, actor: User, server_id: uuid.UUID) -> SyncReport:
        server = await self.get(server_id)
        await self._s.commit()
        report = await self._runtime.refresh(server.id)
        await self._audit.record(
            "server.refresh", actor=actor, resource_type="server", resource_id=server.id
        )
        return report

    async def health(self, server_id: uuid.UUID) -> HealthReport:
        """Live probe of the connection, not just the last recorded status."""
        await self.get(server_id)
        state = self._manager.state(server_id)
        latency: float | None = None
        error = state.last_error
        healthy = False
        if state.status == HealthStatus.CONNECTED:
            started = time.perf_counter()
            try:
                await self._manager.ping(server_id)
                latency = round((time.perf_counter() - started) * 1000, 2)
                healthy = True
            except AppError as exc:
                error = exc.message
        return HealthReport(
            status=state.status,
            healthy=healthy,
            latency_ms=latency,
            last_error=error,
            checked_at=utcnow(),
            attempts=state.attempts,
            server_name=state.server_name,
            server_version=state.server_version,
        )
