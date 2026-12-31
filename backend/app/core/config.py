"""Application settings, loaded only from environment variables / .env.

Every secret is a ``SecretStr`` so that it is masked in reprs, logs and
tracebacks. Secrets have no defaults: the process refuses to start without them
rather than silently running with a known value.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> repository root
_REPO_ROOT = Path(__file__).resolve().parents[3]

_MIN_SECRET_LENGTH = 32
_MIN_PASSWORD_LENGTH = 12


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATEWAY_",
        env_file=_REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # Validation errors otherwise echo raw input values (e.g. the database
        # URL with its password) into the startup traceback.
        hide_input_in_errors=True,
    )

    # --- Application ---
    environment: Literal["development", "test", "production"] = "development"
    app_name: str = "Enterprise MCP Gateway"
    api_prefix: str = "/api/v1"
    debug: bool = False
    cors_origins: list[str] = Field(default_factory=list)

    # --- Persistence ---
    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")

    # --- Authentication ---
    jwt_secret_key: SecretStr
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_ttl_minutes: int = Field(default=15, ge=1, le=1440)
    refresh_token_ttl_days: int = Field(default=7, ge=1, le=90)

    # Key used to encrypt MCP server credentials at rest (Fernet, urlsafe base64).
    secrets_encryption_key: SecretStr | None = None

    # Self-registration creates Viewer accounts. Disable to make accounts admin-created only.
    allow_self_registration: bool = True
    # Created at start-up when the users table is empty. This is the only way the
    # first Admin comes to exist; nobody becomes Admin by registering first.
    bootstrap_admin_email: str | None = None
    bootstrap_admin_password: SecretStr | None = None

    # --- Rate limiting (per minute) ---
    rate_limit_backend: Literal["redis", "memory"] = "redis"
    rate_limit_login_per_minute: int = Field(default=10, ge=1)
    rate_limit_api_per_minute: int = Field(default=300, ge=1)
    rate_limit_executions_per_minute: int = Field(default=60, ge=1)

    # --- Approvals ---
    approval_ttl_minutes: int = Field(default=60, ge=1, le=10080)
    # Whether a user holding approvals:decide may approve their own request.
    allow_self_approval: bool = False
    # How often overdue approval requests are expired in the background.
    approval_sweep_interval_seconds: float = Field(default=30.0, gt=0)

    # --- Request / execution limits ---
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)
    tool_execution_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    mcp_connect_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    mcp_health_check_interval_seconds: float = Field(default=30.0, gt=0)
    mcp_reconnect_max_attempts: int = Field(default=5, ge=0)
    mcp_reconnect_base_delay_seconds: float = Field(default=1.0, gt=0)
    mcp_reconnect_max_delay_seconds: float = Field(default=60.0, gt=0)
    # Concurrent calls allowed against one MCP server.
    mcp_max_concurrent_calls_per_server: int = Field(default=8, ge=1)
    # Tool results larger than this are truncated before storage / return.
    tool_result_max_bytes: int = Field(default=262_144, ge=1024)
    # Connect enabled servers when the gateway starts.
    mcp_autoconnect_on_startup: bool = True

    # --- MCP connection policy ---
    # Executables a stdio MCP server is allowed to launch. Anything else is rejected
    # at registration time, which is what prevents "register a server" from being
    # an arbitrary-command-execution primitive.
    mcp_stdio_allowed_commands: list[str] = Field(
        default_factory=lambda: ["npx", "uvx", "python", "node"]
    )
    # Remote (Streamable HTTP) targets on loopback/private/link-local ranges are
    # blocked unless this is enabled (SSRF protection). Enable only for local dev.
    mcp_allow_private_network_targets: bool = False

    # --- LLM (any OpenAI-compatible API; defaults to local Ollama) ---
    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: SecretStr | None = None
    llm_model: str = "llama3.1"
    llm_request_timeout_seconds: float = Field(default=60.0, gt=0)
    # Upper bound on agent <-> tool round trips in one run.
    agent_max_steps: int = Field(default=8, ge=1, le=50)
    # For cost estimation only (USD per million tokens). Zero for local models.
    llm_input_cost_per_mtok: float = Field(default=0.0, ge=0)
    llm_output_cost_per_mtok: float = Field(default=0.0, ge=0)
    # LangGraph checkpointer. "auto": PostgreSQL when the database is PostgreSQL,
    # otherwise in-memory (development and tests only: state is lost on restart).
    checkpointer_backend: Literal["auto", "postgres", "memory"] = "auto"

    # --- Observability ---
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "console"] = "json"
    otel_enabled: bool = False
    otel_exporter_otlp_endpoint: str | None = None

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @model_validator(mode="after")
    def _enforce_production_hardening(self) -> Self:
        if len(self.jwt_secret_key.get_secret_value()) < _MIN_SECRET_LENGTH:
            raise ValueError(
                f"GATEWAY_JWT_SECRET_KEY must be at least {_MIN_SECRET_LENGTH} characters"
            )
        bootstrap = self.bootstrap_admin_password
        if bootstrap is not None and 0 < len(bootstrap.get_secret_value()) < _MIN_PASSWORD_LENGTH:
            # Also catches a placeholder left in .env becoming the admin password.
            raise ValueError(
                "GATEWAY_BOOTSTRAP_ADMIN_PASSWORD must be at least "
                f"{_MIN_PASSWORD_LENGTH} characters"
            )
        if not self.is_production:
            return self
        if self.debug:
            raise ValueError("GATEWAY_DEBUG must be false in production")
        if self.mcp_allow_private_network_targets:
            raise ValueError(
                "GATEWAY_MCP_ALLOW_PRIVATE_NETWORK_TARGETS must be false in production"
            )
        if self.secrets_encryption_key is None:
            raise ValueError("GATEWAY_SECRETS_ENCRYPTION_KEY is required in production")
        if "*" in self.cors_origins:
            raise ValueError("Wildcard CORS origins are not allowed in production")
        if self.rate_limit_backend != "redis":
            raise ValueError("GATEWAY_RATE_LIMIT_BACKEND must be redis in production")
        if self.checkpointer_backend == "memory":
            raise ValueError("GATEWAY_CHECKPOINTER_BACKEND must not be memory in production")
        return self


@lru_cache
def get_settings() -> Settings:
    """Process-wide settings. Used as a FastAPI dependency; override it in tests."""
    return Settings()
