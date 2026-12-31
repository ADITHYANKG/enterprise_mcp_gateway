import json
import logging

import pytest

from app.core.logging import REDACTED, configure_logging, get_logger, redact_sensitive


def redact(**event: object) -> dict[str, object]:
    return dict(redact_sensitive(None, "info", dict(event)))


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "db_passwd",
        "jwt_secret_key",
        "access_token",
        "API-Key",
        "api_key",
        "Authorization",
        "credentials",
        "database_url",
        "set_cookie",
        "private_key",
    ],
)
def test_sensitive_keys_are_masked(key: str) -> None:
    assert redact(**{key: "value"})[key] == REDACTED


def test_nested_structures_are_masked() -> None:
    out = redact(
        server={"name": "github", "auth": {"token": "ghp_abc", "kind": "pat"}},
        headers=[{"authorization": "Bearer abc"}, {"accept": "json"}],
    )
    assert out["server"] == {"name": "github", "auth": {"token": REDACTED, "kind": "pat"}}
    assert out["headers"] == [{"authorization": REDACTED}, {"accept": "json"}]


def test_credentials_inside_strings_are_masked() -> None:
    out = redact(
        event="connect failed for postgresql+asyncpg://gateway:hunter2@db:5432/app",
        detail="upstream said: Bearer eyJhbGciOi.payload.sig rejected",
    )
    assert "hunter2" not in str(out["event"])
    assert "db:5432/app" in str(out["event"])
    assert "eyJhbGciOi" not in str(out["detail"])


def test_non_sensitive_values_untouched() -> None:
    event = {"event": "tool_executed", "tool": "read_file", "duration_ms": 12.5, "ok": True}
    assert redact(**event) == event


def test_pipeline_emits_redacted_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("INFO", "json")

    get_logger("test").info("server_registered", server="pg", password="hunter2")
    # Records from plain stdlib loggers (third-party libraries) take the same path.
    logging.getLogger("thirdparty").warning("dsn=%s", "redis://user:topsecret@cache:6379/0")

    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert lines[0]["event"] == "server_registered"
    assert lines[0]["password"] == REDACTED
    assert lines[0]["level"] == "info"
    assert "timestamp" in lines[0]
    assert "topsecret" not in lines[1]["event"]
    assert lines[1]["logger"] == "thirdparty"


def test_http_client_request_logging_is_suppressed(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("DEBUG", "json")

    logging.getLogger("httpx").info("HTTP Request: GET https://mcp.example/mcp?api_key=abc")
    logging.getLogger("httpx").warning("retrying")

    out = capsys.readouterr().out
    assert "api_key=abc" not in out
    assert "retrying" in out
