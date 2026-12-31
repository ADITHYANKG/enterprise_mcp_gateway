"""Audit trail: who did what, to what, with which outcome."""

import uuid
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger, redact
from app.database.session import Database
from app.models import AuditLog, User

logger = get_logger("app.audit")


class AuditService:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def record(
        self,
        action: str,
        *,
        actor: User | None = None,
        resource_type: str | None = None,
        resource_id: uuid.UUID | str | None = None,
        outcome: str = "success",
        details: dict[str, Any] | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """Record an audit event.

        With ``session`` the event joins the caller's transaction and is
        committed (or rolled back) together with the change it describes.
        Without it the event is written immediately in its own transaction,
        which is what denial and failure paths need.
        """
        entry = AuditLog(
            actor_id=actor.id if actor else None,
            actor_email=actor.email if actor else None,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            outcome=outcome,
            # Audit rows are long-lived and widely readable: never store secrets.
            details=redact(details or {}),
            request_id=structlog.contextvars.get_contextvars().get("request_id"),
        )
        logger.info(
            "audit",
            action=action,
            actor_id=str(entry.actor_id) if entry.actor_id else None,
            resource_type=resource_type,
            resource_id=entry.resource_id,
            outcome=outcome,
        )
        if session is not None:
            session.add(entry)
            return
        async with self._db.session() as own:
            own.add(entry)
            await own.commit()
