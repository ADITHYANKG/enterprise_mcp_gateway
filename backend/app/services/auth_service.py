"""Registration, login, and refresh-token rotation."""

import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.config import Settings
from app.core.errors import Conflict, Forbidden, Unauthorized
from app.core.logging import get_logger
from app.core.rbac import ROLE_DESCRIPTIONS, ROLE_PERMISSIONS, RoleName
from app.database.base import utcnow
from app.models import Permission, RefreshToken, Role, User
from app.repositories.users import UserRepository
from app.services.audit_service import AuditService

logger = get_logger(__name__)


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int


async def sync_rbac(session: AsyncSession) -> None:
    """Make roles, permissions and their mapping match ``app.core.rbac``. Idempotent."""
    existing_permissions = {
        p.name: p for p in (await session.execute(select(Permission))).scalars()
    }
    for name in {p.value for perms in ROLE_PERMISSIONS.values() for p in perms}:
        if name not in existing_permissions:
            existing_permissions[name] = Permission(name=name)
            session.add(existing_permissions[name])
    existing_roles = {r.name: r for r in (await session.execute(select(Role))).scalars()}
    for role_name, permissions in ROLE_PERMISSIONS.items():
        role = existing_roles.get(role_name)
        if role is None:
            role = Role(name=role_name.value, permissions=[])
            session.add(role)
        role.description = ROLE_DESCRIPTIONS[role_name]
        role.permissions = [existing_permissions[p.value] for p in sorted(permissions)]
    await session.commit()


async def bootstrap_admin(session: AsyncSession, settings: Settings) -> None:
    """Create the first Admin from configuration if there are no users at all."""
    # An unset or empty password creates no account.
    if not settings.bootstrap_admin_email or not settings.bootstrap_admin_password:
        return
    users = UserRepository(session)
    if await users.count() > 0:
        return
    role = await users.get_role(RoleName.ADMIN)
    assert role is not None, "sync_rbac must run before bootstrap_admin"  # noqa: S101
    users.add(
        User(
            email=settings.bootstrap_admin_email.lower(),
            full_name="Administrator",
            password_hash=security.hash_password(
                settings.bootstrap_admin_password.get_secret_value()
            ),
            role_id=role.id,
        )
    )
    await session.commit()
    logger.warning("bootstrap_admin_created", email=settings.bootstrap_admin_email)


class AuthService:
    def __init__(self, session: AsyncSession, settings: Settings, audit: AuditService) -> None:
        self._s = session
        self._settings = settings
        self._audit = audit
        self._users = UserRepository(session)

    async def register(self, email: str, password: str, full_name: str) -> User:
        if not self._settings.allow_self_registration:
            raise Forbidden("Self-registration is disabled")
        return await self.create_user(email, password, full_name, RoleName.VIEWER, actor=None)

    async def create_user(
        self, email: str, password: str, full_name: str, role_name: str, *, actor: User | None
    ) -> User:
        role = await self._users.get_role(role_name)
        if role is None:
            raise Conflict(f"Unknown role: {role_name}")
        user = User(
            email=email.lower(),
            full_name=full_name,
            password_hash=security.hash_password(password),
            role_id=role.id,
        )
        self._users.add(user)
        try:
            await self._s.flush()
        except IntegrityError as exc:
            await self._s.rollback()
            raise Conflict("An account with this email already exists") from exc
        await self._audit.record(
            "user.created" if actor else "user.registered",
            actor=actor or user,
            resource_type="user",
            resource_id=user.id,
            details={"email": user.email, "role": role.name},
            session=self._s,
        )
        await self._s.commit()
        await self._s.refresh(user)
        return user

    async def login(self, email: str, password: str) -> TokenPair:
        user = await self._users.get_by_email(email)
        # Always verify a hash, so response time does not reveal whether the
        # account exists.
        password_ok = security.verify_password(
            user.password_hash if user else security.dummy_password_hash(), password
        )
        if user is None or not password_ok or not user.is_active:
            await self._audit.record(
                "auth.login",
                actor=user,
                outcome="failure",
                details={"email": email.lower()},
                session=self._s,
            )
            await self._s.commit()
            raise Unauthorized("Invalid email or password")

        pair = self._issue_tokens(user.id, family_id=uuid.uuid4())
        await self._audit.record("auth.login", actor=user, session=self._s)
        await self._s.commit()
        return pair

    async def refresh(self, raw_refresh_token: str) -> TokenPair:
        stored = await self._users.get_refresh_token(security.hash_token(raw_refresh_token))
        if stored is None:
            raise Unauthorized("Invalid refresh token")

        now = utcnow()
        user = await self._users.get(stored.user_id)
        # The conditional update is the rotation's atomic step: of two concurrent
        # requests presenting the same token, exactly one wins.
        won = stored.revoked_at is None and await self._users.revoke_refresh_token_if_active(
            stored.id, now
        )
        if not won:
            # A rotated token came back: either it was stolen or the client
            # replayed it. Either way the whole family is no longer trustworthy.
            await self._users.revoke_family(stored.family_id)
            await self._audit.record(
                "auth.refresh_reuse_detected",
                actor=user,
                outcome="denied",
                details={"family_id": str(stored.family_id)},
                session=self._s,
            )
            await self._s.commit()
            raise Unauthorized("Refresh token has already been used")

        if stored.expires_at <= now or user is None or not user.is_active:
            await self._s.commit()  # keep the revocation
            raise Unauthorized("Refresh token expired")

        pair = self._issue_tokens(user.id, family_id=stored.family_id)
        await self._s.commit()
        return pair

    async def logout(self, raw_refresh_token: str) -> None:
        stored = await self._users.get_refresh_token(security.hash_token(raw_refresh_token))
        if stored is not None:
            await self._users.revoke_family(stored.family_id)
            await self._s.commit()

    def _issue_tokens(self, user_id: uuid.UUID, *, family_id: uuid.UUID) -> TokenPair:
        access, expires_in = security.create_access_token(self._settings, user_id)
        raw, token_hash = security.new_refresh_token()
        self._users.add_refresh_token(
            RefreshToken(
                user_id=user_id,
                token_hash=token_hash,
                family_id=family_id,
                expires_at=utcnow() + timedelta(days=self._settings.refresh_token_ttl_days),
            )
        )
        return TokenPair(access, raw, expires_in)
