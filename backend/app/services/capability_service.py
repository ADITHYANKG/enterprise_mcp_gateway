"""Reading MCP resources and fetching MCP prompts (capabilities other than tools)."""

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import Forbidden, NotFound, ValidationFailed
from app.models import McpServer, User
from app.repositories.mcp import McpRepository
from app.services.audit_service import AuditService
from app.services.authorization import AuthorizationService
from app.services.mcp_client_manager import McpClientManager


class CapabilityService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Settings,
        manager: McpClientManager,
        audit: AuditService,
    ) -> None:
        self._s = session
        self._settings = settings
        self._manager = manager
        self._audit = audit
        self._repo = McpRepository(session)

    async def _authorize(self, user: User, server: McpServer, action: str, target: str) -> None:
        decision = await AuthorizationService(self._s).authorize_server_read(user, server)
        if not decision.allowed:
            await self._audit.record(
                action,
                actor=user,
                resource_type="server",
                resource_id=server.id,
                outcome="denied",
                details={"target": target, "reason": decision.reason},
                session=self._s,
            )
            await self._s.commit()
            raise Forbidden(decision.reason)

    async def read_resource(
        self, user: User, resource_id: uuid.UUID, uri: str | None
    ) -> dict[str, Any]:
        resource = await self._repo.get_resource(resource_id)
        if resource is None or not resource.is_available:
            raise NotFound("Resource not found")
        if resource.is_template:
            if not uri:
                raise ValidationFailed("A concrete URI is required to read a resource template")
            # The caller-supplied URI must stay inside the template's scheme and
            # authority; it is not a way to read arbitrary URIs via this server.
            prefix = resource.uri.split("{", 1)[0]
            if not uri.startswith(prefix):
                raise ValidationFailed("URI does not match the resource template")
            target = uri
        else:
            target = resource.uri
        await self._authorize(user, resource.server, "resource.read", target)
        await self._s.commit()
        result = await self._manager.read_resource(
            resource.server_id, target, timeout=self._settings.tool_execution_timeout_seconds
        )
        await self._audit.record(
            "resource.read",
            actor=user,
            resource_type="server",
            resource_id=resource.server_id,
            details={"uri": target},
        )
        dumped = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        return {"contents": dumped.get("contents", [])}

    async def get_prompt(
        self, user: User, prompt_id: uuid.UUID, arguments: dict[str, str]
    ) -> dict[str, Any]:
        prompt = await self._repo.get_prompt(prompt_id)
        if prompt is None or not prompt.is_available:
            raise NotFound("Prompt not found")
        await self._authorize(user, prompt.server, "prompt.get", prompt.name)
        missing = [
            a["name"] for a in prompt.arguments if a.get("required") and a["name"] not in arguments
        ]
        if missing:
            raise ValidationFailed(f"Missing required prompt arguments: {', '.join(missing)}")
        await self._s.commit()
        result = await self._manager.get_prompt(
            prompt.server_id,
            prompt.name,
            arguments,
            timeout=self._settings.tool_execution_timeout_seconds,
        )
        await self._audit.record(
            "prompt.get",
            actor=user,
            resource_type="server",
            resource_id=prompt.server_id,
            details={"prompt": prompt.name},
        )
        dumped = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        return {"description": dumped.get("description"), "messages": dumped.get("messages", [])}
