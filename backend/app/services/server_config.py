"""Validation of MCP server connection configuration.

Registering a stdio server means "run this program on the gateway host", and
registering a remote server means "make the gateway send requests to this URL".
Both are dangerous primitives, so both are validated against policy here, at
registration time and again every time a connection is opened.
"""

import re
from typing import Any

from pydantic import Field, ValidationError, field_validator

from app.core.config import Settings
from app.core.errors import ValidationFailed
from app.models import Transport
from app.schemas.common import StrictModel
from app.services.ssrf import validate_remote_url

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]{1,128}$")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")

# Variables that change which code a child process loads or runs.
_FORBIDDEN_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "COMSPEC",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONINSPECT",
        "NODE_OPTIONS",
        "NODE_PATH",
        "BASH_ENV",
        "ENV",
    }
)
# Headers the HTTP client must control itself.
_FORBIDDEN_HEADERS = frozenset(
    {"host", "content-length", "transfer-encoding", "connection", "upgrade", "te", "trailer"}
)


class StdioConfig(StrictModel):
    command: str = Field(min_length=1, max_length=1024)
    args: list[str] = Field(default_factory=list, max_length=64)
    cwd: str | None = Field(default=None, max_length=1024)

    @field_validator("args")
    @classmethod
    def _args_are_inert(cls, args: list[str]) -> list[str]:
        for arg in args:
            if len(arg) > 4096:
                raise ValueError("argument is too long")
            if _CONTROL_CHARS.search(arg):
                raise ValueError("arguments must not contain control characters")
        return args


class HttpConfig(StrictModel):
    url: str = Field(min_length=1, max_length=2048)


class AuthConfig(StrictModel):
    """Secrets for a server. Stored encrypted; never returned by the API."""

    env: dict[str, str] = Field(default_factory=dict, max_length=64)
    headers: dict[str, str] = Field(default_factory=dict, max_length=32)

    @field_validator("env")
    @classmethod
    def _env_is_safe(cls, env: dict[str, str]) -> dict[str, str]:
        for name, value in env.items():
            if not _ENV_NAME.fullmatch(name):
                raise ValueError("invalid environment variable name")
            if name.upper() in _FORBIDDEN_ENV:
                raise ValueError(f"environment variable {name} may not be set")
            if "\x00" in value or len(value) > 8192:
                raise ValueError(f"invalid value for environment variable {name}")
        return env

    @field_validator("headers")
    @classmethod
    def _headers_are_safe(cls, headers: dict[str, str]) -> dict[str, str]:
        for name, value in headers.items():
            if not _HEADER_NAME.fullmatch(name):
                raise ValueError("invalid header name")
            if name.lower() in _FORBIDDEN_HEADERS:
                raise ValueError(f"header {name} may not be set")
            # CR/LF in a value would allow header injection.
            if _CONTROL_CHARS.search(value) or len(value) > 8192:
                raise ValueError(f"invalid value for header {name}")
        return headers

    def is_empty(self) -> bool:
        return not self.env and not self.headers


def _first_error(exc: ValidationError) -> str:
    error = exc.errors(include_input=False, include_url=False)[0]
    location = ".".join(str(part) for part in error["loc"])
    return f"{location}: {error['msg']}" if location else str(error["msg"])


def validate_connection_config(
    transport: str, config: dict[str, Any], settings: Settings
) -> dict[str, Any]:
    """Validate and normalise ``config`` for ``transport``. Raises ``ValidationFailed``."""
    try:
        if transport == Transport.STDIO:
            stdio = StdioConfig.model_validate(config)
            if stdio.command not in settings.mcp_stdio_allowed_commands:
                # Exact match against the allowlist: no path tricks, no shell.
                raise ValidationFailed(
                    f"Command {stdio.command!r} is not in the allowed command list",
                    details={"allowed": settings.mcp_stdio_allowed_commands},
                )
            return stdio.model_dump(exclude_none=True)
        if transport == Transport.STREAMABLE_HTTP:
            http = HttpConfig.model_validate(config)
            return {"url": validate_remote_url(http.url, require_https=settings.is_production)}
    except ValidationError as exc:
        raise ValidationFailed(f"Invalid server configuration: {_first_error(exc)}") from exc
    raise ValidationFailed(f"Unsupported transport: {transport}")


def validate_auth_config(transport: str, auth: dict[str, Any]) -> AuthConfig:
    try:
        parsed = AuthConfig.model_validate(auth)
    except ValidationError as exc:
        # include_input=False: the rejected value may itself be a secret.
        raise ValidationFailed(f"Invalid auth configuration: {_first_error(exc)}") from exc
    if transport == Transport.STDIO and parsed.headers:
        raise ValidationFailed("HTTP headers do not apply to a stdio server")
    if transport == Transport.STREAMABLE_HTTP and parsed.env:
        raise ValidationFailed("Environment variables do not apply to a remote server")
    return parsed
