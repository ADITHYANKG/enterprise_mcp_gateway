import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base, UTCDateTime, UUIDPrimaryKey, utcnow


class ServerAccess(StrEnum):
    USE = "use"  # may be granted tools on this server
    MANAGE = "manage"  # additionally may update / connect / refresh it


class PermissionEffect(StrEnum):
    ALLOW = "allow"
    DENY = "deny"  # overrides every grant, including the Admin role


class UserServerPermission(UUIDPrimaryKey, Base):
    __tablename__ = "user_server_permissions"
    __table_args__ = (UniqueConstraint("user_id", "server_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    server_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_servers.id", ondelete="CASCADE"), index=True
    )
    access_level: Mapped[str] = mapped_column(String(16), default=ServerAccess.USE)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class UserToolPermission(UUIDPrimaryKey, Base):
    __tablename__ = "user_tool_permissions"
    __table_args__ = (UniqueConstraint("user_id", "tool_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    tool_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("mcp_tools.id", ondelete="CASCADE"), index=True
    )
    effect: Mapped[str] = mapped_column(String(8), default=PermissionEffect.ALLOW)
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), default=None
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
