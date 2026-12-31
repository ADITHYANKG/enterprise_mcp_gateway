import json

import httpx
import pytest
from fastapi import FastAPI

from app import __version__
from app.core.config import Settings, get_settings
from app.main import create_app
from app.middleware.request_context import REQUEST_ID_HEADER


async def test_liveness(client: httpx.AsyncClient) -> None:
    response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


async def test_request_id_is_generated(client: httpx.AsyncClient) -> None:
    first = await client.get("/health/live")
    second = await client.get("/health/live")
    assert len(first.headers[REQUEST_ID_HEADER]) == 32
    assert first.headers[REQUEST_ID_HEADER] != second.headers[REQUEST_ID_HEADER]


async def test_safe_client_request_id_is_echoed(client: httpx.AsyncClient) -> None:
    response = await client.get("/health/live", headers={REQUEST_ID_HEADER: "trace-abc-12345"})
    assert response.headers[REQUEST_ID_HEADER] == "trace-abc-12345"


@pytest.mark.parametrize("bad", ["short", "x" * 65, 'abc"}\n{"forged":"line', "has space 12345"])
async def test_unsafe_client_request_id_is_replaced(client: httpx.AsyncClient, bad: str) -> None:
    response = await client.get("/health/live", headers={REQUEST_ID_HEADER: bad.encode()})
    assert response.headers[REQUEST_ID_HEADER] != bad
    assert len(response.headers[REQUEST_ID_HEADER]) == 32


async def test_error_responses_carry_request_id(client: httpx.AsyncClient) -> None:
    response = await client.get("/does-not-exist")
    assert response.status_code == 404
    assert REQUEST_ID_HEADER in response.headers


async def test_access_log_has_context_and_no_query_string(
    client: httpx.AsyncClient, capsys: pytest.CaptureFixture[str]
) -> None:
    response = await client.get("/health/live?token=leak-me")

    records = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    access = next(r for r in records if r["event"] == "http_request")
    assert access["request_id"] == response.headers[REQUEST_ID_HEADER]
    assert access["path"] == "/health/live"
    assert access["status_code"] == 200
    assert "leak-me" not in json.dumps(records)


async def test_cors_allows_only_configured_origins(client: httpx.AsyncClient) -> None:
    allowed = await client.get("/health/live", headers={"Origin": "http://localhost:5173"})
    denied = await client.get("/health/live", headers={"Origin": "https://evil.example"})
    assert allowed.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-origin" not in denied.headers


async def test_docs_available_outside_production(client: httpx.AsyncClient) -> None:
    assert (await client.get("/docs")).status_code == 200
    assert (await client.get("/api/v1/openapi.json")).status_code == 200


async def test_docs_disabled_in_production(settings: Settings) -> None:
    production = settings.model_copy(update={"environment": "production"})
    transport = httpx.ASGITransport(app=create_app(production))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        assert (await c.get("/docs")).status_code == 404
        assert (await c.get("/api/v1/openapi.json")).status_code == 404
        assert (await c.get("/health/live")).status_code == 200


def test_settings_dependency_resolves_to_app_settings(app: FastAPI, settings: Settings) -> None:
    assert app.dependency_overrides[get_settings]() is settings
