import pytest
from pydantic import ValidationError

from app.core.config import Settings

SECRET = "x" * 40
DB_URL = "postgresql+asyncpg://gateway:hunter2@db:5432/gateway"


def make(**overrides: object) -> Settings:
    base: dict[str, object] = {"database_url": DB_URL, "jwt_secret_key": SECRET}
    return Settings(_env_file=None, **(base | overrides))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for key in list(os.environ):
        if key.startswith("GATEWAY_"):
            monkeypatch.delenv(key)


def test_secrets_are_required() -> None:
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)  # type: ignore[call-arg]
    missing = {e["loc"][0] for e in exc.value.errors()}
    assert missing == {"database_url", "jwt_secret_key"}


def test_loads_from_prefixed_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GATEWAY_DATABASE_URL", DB_URL)
    monkeypatch.setenv("GATEWAY_JWT_SECRET_KEY", SECRET)
    monkeypatch.setenv("GATEWAY_CORS_ORIGINS", '["https://gw.example.com"]')
    monkeypatch.setenv("GATEWAY_ACCESS_TOKEN_TTL_MINUTES", "5")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.cors_origins == ["https://gw.example.com"]
    assert settings.access_token_ttl_minutes == 5
    assert settings.database_url.get_secret_value() == DB_URL


def test_secrets_never_appear_in_repr_or_dump() -> None:
    settings = make(llm_api_key="sk-very-secret")
    rendered = f"{settings!r} {settings.model_dump()} {settings.model_dump_json()}"
    assert "hunter2" not in rendered
    assert SECRET not in rendered
    assert "sk-very-secret" not in rendered


def test_short_jwt_secret_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 32 characters"):
        make(jwt_secret_key="too-short")


def test_validation_errors_do_not_echo_secret_inputs() -> None:
    with pytest.raises(ValidationError) as exc:
        make(access_token_ttl_minutes=0)
    assert "hunter2" not in str(exc.value)
    assert SECRET not in str(exc.value)


def test_safe_defaults() -> None:
    settings = make()
    assert settings.debug is False
    assert settings.mcp_allow_private_network_targets is False
    assert settings.cors_origins == []
    assert settings.otel_enabled is False


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"debug": True}, "DEBUG must be false"),
        ({"mcp_allow_private_network_targets": True}, "PRIVATE_NETWORK_TARGETS"),
        ({"secrets_encryption_key": None}, "SECRETS_ENCRYPTION_KEY is required"),
        ({"cors_origins": ["*"]}, "Wildcard CORS"),
    ],
)
def test_production_hardening(overrides: dict[str, object], message: str) -> None:
    production: dict[str, object] = {
        "environment": "production",
        "secrets_encryption_key": "k" * 44,
    }
    assert make(**production).is_production  # baseline is valid

    with pytest.raises(ValidationError, match=message):
        make(**(production | overrides))
