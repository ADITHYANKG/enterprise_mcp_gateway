import uuid
from datetime import datetime
from typing import Any

from pydantic import Field, model_validator

from app.models import Transport
from app.schemas.common import ApiModel, StrictModel

Name = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")


class ServerCreate(StrictModel):
    name: str = Name
    description: str = Field(default="", max_length=2000)
    transport: Transport
    # stdio: {"command", "args", "cwd"}; streamable_http: {"url"}
    config: dict[str, Any]
    # {"env": {...}} for stdio, {"headers": {...}} for streamable_http. Write-only.
    auth_config: dict[str, Any] | None = None
    enabled: bool = True


class ServerUpdate(StrictModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    config: dict[str, Any] | None = None
    # Omit to keep the stored secrets; send {} to clear them.
    auth_config: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "ServerUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one field must be provided")
        return self


class ServerOut(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    description: str
    transport: str
    enabled: bool
    health_status: str
    last_error: str | None
    last_connected_at: datetime | None
    last_health_check_at: datetime | None
    created_at: datetime
    updated_at: datetime
    tool_count: int = 0
    # Whether the current user may operate (connect / refresh / toggle) it.
    can_operate: bool = False
    # Connection details are shown only to users who can operate the server.
    config: dict[str, Any] | None = None
    # Names of configured secrets. Values are never returned.
    auth_config_keys: dict[str, list[str]] | None = None


class HealthOut(ApiModel):
    status: str
    healthy: bool
    latency_ms: float | None
    last_error: str | None
    checked_at: datetime
    attempts: int
    server_name: str | None
    server_version: str | None


class SyncReportOut(ApiModel):
    tools_added: int
    tools_changed: int
    tools_removed: int
    tools_total: int
    resources_total: int
    prompts_total: int
    skipped: int


class ToolOut(ApiModel):
    id: uuid.UUID
    server_id: uuid.UUID
    server_name: str
    server_enabled: bool
    name: str
    alias: str
    title: str | None
    description: str
    input_schema: dict[str, Any]
    annotations: dict[str, Any]
    enabled: bool
    is_available: bool
    requires_approval: bool
    definition_changed_at: datetime | None
    last_seen_at: datetime
    # The authorization decision for the current user.
    can_execute: bool
    access_reason: str


class ToolUpdate(StrictModel):
    enabled: bool | None = None
    requires_approval: bool | None = None

    @model_validator(mode="after")
    def _at_least_one(self) -> "ToolUpdate":
        if self.enabled is None and self.requires_approval is None:
            raise ValueError("At least one field must be provided")
        return self


class ToolExecuteRequest(StrictModel):
    arguments: dict[str, Any] = Field(default_factory=dict, max_length=256)


class ExecutionResultOut(ApiModel):
    execution_id: uuid.UUID
    status: str
    is_error: bool
    content: list[dict[str, Any]]
    structured_content: dict[str, Any] | None
    duration_ms: float
    error: str | None
    truncated: bool


class ToolExecuteResponse(ApiModel):
    """Either the result, or the approval request that now gates the call."""

    outcome: str  # executed | approval_required
    result: ExecutionResultOut | None = None
    approval_request_id: uuid.UUID | None = None


class ResourceOut(ApiModel):
    id: uuid.UUID
    server_id: uuid.UUID
    server_name: str
    uri: str
    name: str
    description: str
    mime_type: str | None
    is_template: bool
    is_available: bool


class ResourceReadRequest(StrictModel):
    uri: str | None = Field(default=None, max_length=2048)


class PromptOut(ApiModel):
    id: uuid.UUID
    server_id: uuid.UUID
    server_name: str
    name: str
    description: str
    arguments: list[dict[str, Any]]
    is_available: bool


class PromptGetRequest(StrictModel):
    arguments: dict[str, str] = Field(default_factory=dict, max_length=64)
