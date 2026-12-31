"""Security primitives: password hashing, tokens, and encryption at rest."""

import hashlib
import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import Settings
from app.core.errors import ServiceUnavailable, Unauthorized

_JWT_ISSUER = "enterprise-mcp-gateway"
_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


@lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    """Verified against when the account does not exist, so that login takes the
    same time whether or not an email is registered."""
    return hash_password(secrets.token_urlsafe(16))


def create_access_token(settings: Settings, user_id: uuid.UUID) -> tuple[str, int]:
    """Returns ``(token, expires_in_seconds)``.

    The token identifies the user and nothing else. Role and permissions are
    loaded from the database on every request, so revoking access does not wait
    for token expiry.
    """
    now = datetime.now(UTC)
    ttl = timedelta(minutes=settings.access_token_ttl_minutes)
    claims = {
        "sub": str(user_id),
        "typ": "access",
        "iss": _JWT_ISSUER,
        "iat": now,
        "exp": now + ttl,
        "jti": uuid.uuid4().hex,
    }
    token = jwt.encode(
        claims, settings.jwt_secret_key.get_secret_value(), algorithm=settings.jwt_algorithm
    )
    return token, int(ttl.total_seconds())


def decode_access_token(settings: Settings, token: str) -> uuid.UUID:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret_key.get_secret_value(),
            # Pinned: the token's own "alg" header is never trusted.
            algorithms=[settings.jwt_algorithm],
            issuer=_JWT_ISSUER,
            options={"require": ["exp", "sub", "iat", "typ"]},
        )
        if claims["typ"] != "access":
            raise Unauthorized("Invalid token")
        return uuid.UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise Unauthorized("Invalid or expired token") from exc


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def new_refresh_token() -> tuple[str, str]:
    """Returns ``(raw, sha256)``. Only the hash is stored."""
    raw = secrets.token_urlsafe(48)
    return raw, hash_token(raw)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def sha256_hex(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


class SecretBox:
    """Encrypts MCP server credentials before they are stored."""

    def __init__(self, settings: Settings) -> None:
        key = settings.secrets_encryption_key
        try:
            self._fernet = Fernet(key.get_secret_value().encode()) if key else None
        except ValueError as exc:
            raise ValueError(
                "GATEWAY_SECRETS_ENCRYPTION_KEY must be a urlsafe-base64 32-byte Fernet key"
            ) from exc

    def _require(self) -> Fernet:
        if self._fernet is None:
            raise ServiceUnavailable(
                "Server credentials cannot be stored: GATEWAY_SECRETS_ENCRYPTION_KEY is not set"
            )
        return self._fernet

    def encrypt(self, data: dict[str, Any]) -> str:
        return self._require().encrypt(canonical_json(data).encode()).decode()

    def decrypt(self, token: str) -> dict[str, Any]:
        try:
            decoded: dict[str, Any] = json.loads(self._require().decrypt(token.encode()))
        except InvalidToken as exc:
            raise ServiceUnavailable(
                "Stored server credentials cannot be decrypted with the configured key"
            ) from exc
        return decoded
