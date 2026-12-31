import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.base import utcnow
from app.models import Permission, RefreshToken, Role, User


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, user_id: uuid.UUID) -> User | None:
        return await self._s.get(User, user_id)

    async def get_by_email(self, email: str) -> User | None:
        result = await self._s.execute(select(User).where(User.email == email.lower()))
        return result.scalar_one_or_none()

    async def list_users(self, *, limit: int, offset: int) -> tuple[Sequence[User], int]:
        total = await self._s.scalar(select(func.count()).select_from(User)) or 0
        result = await self._s.execute(
            select(User).order_by(User.created_at, User.id).limit(limit).offset(offset)
        )
        return result.scalars().unique().all(), total

    async def count(self) -> int:
        return await self._s.scalar(select(func.count()).select_from(User)) or 0

    async def count_active_with_role(self, role_id: uuid.UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(User)
            .where(User.role_id == role_id, User.is_active.is_(True))
        )
        return await self._s.scalar(stmt) or 0

    def add(self, user: User) -> None:
        self._s.add(user)

    # --- roles ---

    async def get_role(self, name: str) -> Role | None:
        result = await self._s.execute(select(Role).where(Role.name == name))
        return result.scalar_one_or_none()

    async def list_roles(self) -> Sequence[Role]:
        return (await self._s.execute(select(Role).order_by(Role.name))).scalars().all()

    async def list_permissions(self) -> Sequence[Permission]:
        return (await self._s.execute(select(Permission))).scalars().all()

    # --- refresh tokens ---

    def add_refresh_token(self, token: RefreshToken) -> None:
        self._s.add(token)

    async def get_refresh_token(self, token_hash: str) -> RefreshToken | None:
        result = await self._s.execute(
            select(RefreshToken).where(RefreshToken.token_hash == token_hash)
        )
        return result.scalar_one_or_none()

    async def revoke_refresh_token_if_active(self, token_id: uuid.UUID, now: datetime) -> bool:
        """Atomically revoke; false means another request already used this token."""
        result = await self._s.execute(
            update(RefreshToken)
            .where(RefreshToken.id == token_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        return bool(result.rowcount)  # type: ignore[attr-defined]

    async def revoke_family(self, family_id: uuid.UUID) -> None:
        await self._s.execute(
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )

    async def revoke_all_for_user(self, user_id: uuid.UUID) -> None:
        await self._s.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=utcnow())
        )
