import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, ForeignKey, Index, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base, JSONType, Timestamps, UTCDateTime, UUIDPrimaryKey, utcnow


class Transport(StrEnum):
    STDIO = "stdio"
    STREAMABLE_HTTP = "streamable_http"


class HealthStatus(StrEnum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    BACKOFF = "backoff"  # lost the connection; a reconnect is scheduled
    FAILED = "failed"  # retry budget exhausted; waits for a manual connect


class McpServer(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "mcp_servers"

    name: Mapped[str] = mapped_column(String(100), unique=True)
    # Stable, LLM-safe identifier used to namespace tool names.
    slug: Mapped[str] = mapped_column(String(48), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    transport: Mapped[str] = mapped_column(String(32))
    config: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    # Fernet-encrypted JSON: {"env": {...}, "headers": {...}}. Never returned by the API.
    auth_config_encrypted: Mapped[str | None] = mapped_column(Text, default=None)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    health_status: Mapped[str] = mapped_column(String(32), default=HealthStatus.DISCONNECTED)
    last_error: Mapped[str | None] = mapped_column(Text, default=None)
    last_connected_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    last_health_check_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)


class McpTool(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "mcp_tools"
    __table_args__ = (
        UniqueConstraint("server_id", "name"),
        Index("ix_mcp_tools_name", "name"),
    )

    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    title: Mapped[str | None] = mapped_column(String(255), default=None)
    description: Mapped[str] = mapped_column(Text, default="")
    input_schema: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    annotations: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    # Hash of (description, input_schema): detects a definition changing under a grant.
    schema_hash: Mapped[str] = mapped_column(String(64))
    # Admin intent. Never modified by discovery.
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # What the server currently reports. Maintained by discovery.
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    definition_changed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, default=None)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    server: Mapped[McpServer] = relationship(lazy="joined")


class McpResource(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "mcp_resources"
    __table_args__ = (UniqueConstraint("server_id", "uri"),)

    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), index=True
    )
    # A concrete URI, or a URI template when is_template is true.
    uri: Mapped[str] = mapped_column(String(2048))
    name: Mapped[str] = mapped_column(String(255), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    mime_type: Mapped[str | None] = mapped_column(String(255), default=None)
    is_template: Mapped[bool] = mapped_column(Boolean, default=False)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)

    server: Mapped[McpServer] = relationship(lazy="joined")


class McpPrompt(UUIDPrimaryKey, Timestamps, Base):
    __tablename__ = "mcp_prompts"
    __table_args__ = (UniqueConstraint("server_id", "name"),)

    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    arguments: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)

    server: Mapped[McpServer] = relationship(lazy="joined")
