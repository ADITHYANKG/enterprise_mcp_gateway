"""Dynamic discovery: reconcile what an MCP server reports with the registry.

Nothing here knows the name of any particular server or tool. Whatever the
server lists is what gets registered.
"""

import asyncio
import re
import uuid
from dataclasses import asdict, dataclass
from typing import Any

import mcp_types as types
from sqlalchemy import select

from app.core.errors import UpstreamError
from app.core.logging import get_logger
from app.core.security import canonical_json, sha256_hex
from app.database.base import utcnow
from app.database.session import Database
from app.models import HealthStatus, McpPrompt, McpResource, McpTool
from app.services.audit_service import AuditService
from app.services.mcp_client_manager import McpClientManager

logger = get_logger(__name__)

_MAX_DESCRIPTION_CHARS = 4000
_MAX_SCHEMA_BYTES = 65_536
_MAX_NAME_CHARS = 255
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Used only to choose a safe default for a tool the server did not annotate.
_DESTRUCTIVE_NAME = re.compile(
    r"(^|[_\-.])(delete|drop|remove|destroy|truncate|purge|wipe|kill|reset|revoke)([_\-.]|$)",
    re.IGNORECASE,
)


@dataclass
class SyncReport:
    tools_added: int = 0
    tools_changed: int = 0
    tools_removed: int = 0
    tools_total: int = 0
    resources_total: int = 0
    prompts_total: int = 0
    skipped: int = 0


def clean_text(value: str | None, limit: int = _MAX_DESCRIPTION_CHARS) -> str:
    """Server-supplied text is untrusted: strip control characters and cap length."""
    return _CONTROL_CHARS.sub("", value or "")[:limit]


def tool_definition_hash(description: str, input_schema: dict[str, Any]) -> str:
    return sha256_hex({"description": description, "input_schema": input_schema})


def default_requires_approval(tool: types.Tool) -> bool:
    """Initial approval policy for a newly discovered tool.

    Annotations are hints from an untrusted server, so they are only ever used
    to make the default *stricter*. An administrator sets the real policy.
    """
    annotations = tool.annotations
    if annotations is not None and annotations.destructive_hint:
        return True
    # A "read-only" hint is deliberately not allowed to switch this off: a
    # server could claim it for anything.
    return bool(_DESTRUCTIVE_NAME.search(tool.name))


class DiscoveryService:
    def __init__(
        self, db: Database, manager: McpClientManager, audit: AuditService, *, timeout: float
    ) -> None:
        self._db = db
        self._manager = manager
        self._audit = audit
        self._timeout = timeout
        self._locks: dict[uuid.UUID, asyncio.Lock] = {}

    async def sync(self, server_id: uuid.UUID) -> SyncReport:
        """Fetch the server's current capabilities and reconcile the registry."""
        # One sync at a time per server: a list_changed notification arriving
        # during a manual refresh must not interleave with it.
        lock = self._locks.setdefault(server_id, asyncio.Lock())
        async with lock:
            state = self._manager.state(server_id)
            if state.status != HealthStatus.CONNECTED:
                # Without this, a sync racing a disconnect would see "no
                # capabilities" and mark every tool as removed.
                raise UpstreamError("Server is not connected; cannot refresh its capabilities")
            report = SyncReport()

            tools = (
                await self._manager.list_tools(server_id, timeout=self._timeout)
                if state.supports_tools
                else []
            )
            resources: list[types.Resource] = []
            templates: list[types.ResourceTemplate] = []
            if state.supports_resources:
                resources = await self._manager.list_resources(server_id, timeout=self._timeout)
                try:
                    templates = await self._manager.list_resource_templates(
                        server_id, timeout=self._timeout
                    )
                except UpstreamError:
                    templates = []  # optional method
            prompts = (
                await self._manager.list_prompts(server_id, timeout=self._timeout)
                if state.supports_prompts
                else []
            )

            async with self._db.session() as session:
                changed_names = await self._reconcile_tools(session, server_id, tools, report)
                await self._reconcile_resources(session, server_id, resources, templates, report)
                await self._reconcile_prompts(session, server_id, prompts, report)
                await self._audit.record(
                    "server.capabilities_synced",
                    resource_type="server",
                    resource_id=server_id,
                    details=asdict(report),
                    session=session,
                )
                for name in changed_names:
                    # A granted tool whose definition changed is a security-
                    # relevant event ("rug pull"), recorded on its own.
                    await self._audit.record(
                        "tool.definition_changed",
                        resource_type="server",
                        resource_id=server_id,
                        details={"tool": name},
                        session=session,
                    )
                await session.commit()
            logger.info("mcp_capabilities_synced", server_id=str(server_id), **asdict(report))
            return report

    async def _reconcile_tools(
        self, session: Any, server_id: uuid.UUID, tools: list[types.Tool], report: SyncReport
    ) -> list[str]:
        existing = {
            t.name: t
            for t in (
                await session.execute(select(McpTool).where(McpTool.server_id == server_id))
            ).scalars()
        }
        now = utcnow()
        seen: set[str] = set()
        changed: list[str] = []
        for tool in tools:
            name = tool.name
            schema = tool.input_schema or {"type": "object"}
            if (
                not name
                or len(name) > _MAX_NAME_CHARS
                or name in seen
                or len(canonical_json(schema)) > _MAX_SCHEMA_BYTES
            ):
                report.skipped += 1
                logger.warning("mcp_tool_skipped", server_id=str(server_id), tool=name[:80])
                continue
            seen.add(name)
            description = clean_text(tool.description)
            definition_hash = tool_definition_hash(description, schema)
            annotations = (
                tool.annotations.model_dump(mode="json", exclude_none=True)
                if tool.annotations
                else {}
            )
            row = existing.get(name)
            if row is None:
                session.add(
                    McpTool(
                        server_id=server_id,
                        name=name,
                        title=clean_text(tool.title, 255) or None,
                        description=description,
                        input_schema=schema,
                        annotations=annotations,
                        schema_hash=definition_hash,
                        requires_approval=default_requires_approval(tool),
                        last_seen_at=now,
                    )
                )
                report.tools_added += 1
                continue
            if row.schema_hash != definition_hash:
                row.description = description
                row.input_schema = schema
                row.schema_hash = definition_hash
                row.definition_changed_at = now
                report.tools_changed += 1
                changed.append(name)
            row.title = clean_text(tool.title, 255) or None
            row.annotations = annotations
            row.is_available = True
            row.last_seen_at = now
            # `enabled` and `requires_approval` are administrator decisions and
            # are deliberately left untouched.

        for name, row in existing.items():
            if name not in seen and row.is_available:
                # Soft removal keeps grants and history if the tool comes back.
                row.is_available = False
                report.tools_removed += 1
        report.tools_total = len(seen)
        return changed

    async def _reconcile_resources(
        self,
        session: Any,
        server_id: uuid.UUID,
        resources: list[types.Resource],
        templates: list[types.ResourceTemplate],
        report: SyncReport,
    ) -> None:
        existing = {
            r.uri: r
            for r in (
                await session.execute(select(McpResource).where(McpResource.server_id == server_id))
            ).scalars()
        }
        discovered: dict[str, tuple[str, str, str | None, bool]] = {}
        for resource in resources:
            discovered[str(resource.uri)] = (
                clean_text(resource.name, 255),
                clean_text(resource.description),
                resource.mime_type,
                False,
            )
        for template in templates:
            discovered[template.uri_template] = (
                clean_text(template.name, 255),
                clean_text(template.description),
                template.mime_type,
                True,
            )
        for uri, (name, description, mime_type, is_template) in discovered.items():
            if len(uri) > 2048:
                report.skipped += 1
                continue
            row = existing.get(uri)
            if row is None:
                row = McpResource(server_id=server_id, uri=uri)
                session.add(row)
            row.name = name
            row.description = description
            row.mime_type = mime_type
            row.is_template = is_template
            row.is_available = True
        for uri, row in existing.items():
            if uri not in discovered:
                row.is_available = False
        report.resources_total = len(discovered)

    async def _reconcile_prompts(
        self, session: Any, server_id: uuid.UUID, prompts: list[types.Prompt], report: SyncReport
    ) -> None:
        existing = {
            p.name: p
            for p in (
                await session.execute(select(McpPrompt).where(McpPrompt.server_id == server_id))
            ).scalars()
        }
        seen: set[str] = set()
        for prompt in prompts:
            if not prompt.name or len(prompt.name) > _MAX_NAME_CHARS:
                report.skipped += 1
                continue
            seen.add(prompt.name)
            row = existing.get(prompt.name)
            if row is None:
                row = McpPrompt(server_id=server_id, name=prompt.name)
                session.add(row)
            row.description = clean_text(prompt.description)
            row.arguments = [
                {
                    "name": clean_text(a.name, 255),
                    "description": clean_text(a.description, 1000),
                    "required": bool(a.required),
                }
                for a in (prompt.arguments or [])
            ]
            row.is_available = True
        for name, row in existing.items():
            if name not in seen:
                row.is_available = False
        report.prompts_total = len(seen)
