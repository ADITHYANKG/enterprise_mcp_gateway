"""The bundled Weather MCP server, exercised through a real MCP client with the
upstream HTTP API replaced: no network access."""

import json
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import make_settings
from mcp import Client

from app.models import HealthStatus
from app.services.mcp_client_manager import ConnectionSpec, McpClientManager
from app.services.tool_executor import validate_arguments
from mcp_servers.weather.server import FORECAST_URL, GEOCODING_URL, build_server

PARIS = {
    "results": [
        {
            "name": "Paris",
            "country": "France",
            "latitude": 48.85341,
            "longitude": 2.3488,
            "timezone": "Europe/Paris",
        }
    ]
}
CURRENT = {
    "current": {
        "time": "2026-12-28T10:00",
        "temperature_2m": 6.4,
        "apparent_temperature": 3.1,
        "relative_humidity_2m": 81,
        "wind_speed_10m": 14.2,
        "precipitation": 0.2,
        "weather_code": 61,
    }
}
DAILY = {
    "daily": {
        "time": ["2026-12-28", "2026-12-29", "2026-12-30"],
        "temperature_2m_min": [2.0, 1.5, -0.5],
        "temperature_2m_max": [7.0, 6.0, 4.0],
        "precipitation_sum": [1.2, 0.0, 3.4],
        "precipitation_probability_max": [80, 10, 95],
        "weather_code": [61, 2, 71],
    }
}


class Upstream:
    """Stand-in for Open-Meteo that records what it was asked."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.geocoding: Any = PARIS
        self.forecast: Any = None
        self.status = 200
        self.raises: Exception | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.raises is not None:
            raise self.raises
        base = str(request.url).split("?")[0]
        if base == GEOCODING_URL:
            return httpx.Response(self.status, json=self.geocoding)
        assert base == FORECAST_URL, f"unexpected upstream URL {base}"
        body = self.forecast if self.forecast is not None else {**CURRENT, **DAILY}
        return httpx.Response(self.status, json=body)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def upstream() -> Upstream:
    return Upstream()


async def call(upstream: Upstream, tool: str, arguments: dict[str, Any]) -> Any:
    async with Client(build_server(upstream.client()), cache=None) as client:
        return await client.call_tool(tool, arguments)


async def test_capabilities_are_discoverable() -> None:
    async with Client(build_server(), cache=None) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == {"find_location", "get_current_weather", "get_forecast"}
        for tool in tools.values():
            assert tool.description
            assert tool.annotations is not None and tool.annotations.read_only_hint is True
            assert tool.annotations.destructive_hint is False
        schema = tools["get_forecast"].input_schema
        assert schema["required"] == ["city"]
        assert schema["properties"]["days"]["maximum"] == 7
        # The gateway validates against this schema before the server is called.
        assert validate_arguments(schema, {"city": "Paris", "days": 3}) == []
        assert validate_arguments(schema, {"city": "Paris", "days": 30})
        assert validate_arguments(schema, {"days": 3})
        assert validate_arguments(schema, {"city": ""})

        resources = (await client.list_resources()).resources
        assert [str(r.uri) for r in resources] == ["weather://codes"]
        codes = json.loads((await client.read_resource("weather://codes")).contents[0].text)  # type: ignore[union-attr]
        assert codes["0"] == "Clear sky" and codes["95"] == "Thunderstorm"
        prompts = (await client.list_prompts()).prompts
        assert [p.name for p in prompts] == ["weather_briefing"]
        prompt = await client.get_prompt("weather_briefing", {"city": "Oslo"})
        assert "Oslo" in prompt.messages[0].content.text  # type: ignore[union-attr]


async def test_current_weather(upstream: Upstream) -> None:
    result = await call(upstream, "get_current_weather", {"city": "  Paris "})
    assert result.is_error is False
    data = result.structured_content
    assert data["location"] == {
        "name": "Paris",
        "country": "France",
        "latitude": 48.85341,
        "longitude": 2.3488,
        "timezone": "Europe/Paris",
    }
    assert data["temperature_c"] == 6.4 and data["conditions"] == "Slight rain"
    assert data["relative_humidity_percent"] == 81 and data["wind_speed_kmh"] == 14.2

    geocode, forecast = upstream.requests
    assert geocode.url.params["name"] == "Paris"
    assert forecast.url.params["latitude"] == "48.85341"
    assert "temperature_2m" in forecast.url.params["current"]


async def test_forecast(upstream: Upstream) -> None:
    result = await call(upstream, "get_forecast", {"city": "Paris", "days": 2})
    days = result.structured_content["days"]
    assert [d["date"] for d in days] == ["2026-12-28", "2026-12-29"]
    assert days[0] == {
        "date": "2026-12-28",
        "min_temperature_c": 2.0,
        "max_temperature_c": 7.0,
        "precipitation_mm": 1.2,
        "precipitation_probability_percent": 80,
        "conditions": "Slight rain",
    }
    assert upstream.requests[1].url.params["forecast_days"] == "2"
    default = await call(upstream, "get_forecast", {"city": "Paris"})
    assert len(default.structured_content["days"]) == 3


async def test_find_location_and_unknown_place(upstream: Upstream) -> None:
    found = await call(upstream, "find_location", {"city": "Paris"})
    assert found.structured_content["timezone"] == "Europe/Paris"

    upstream.geocoding = {"generationtime_ms": 0.3}  # Open-Meteo omits "results" when empty
    missing = await call(upstream, "get_current_weather", {"city": "Xyzzyville"})
    assert missing.is_error is True
    assert "No place found matching 'Xyzzyville'" in missing.content[0].text
    assert len(upstream.requests) == 2  # no forecast request for an unknown place


@pytest.mark.parametrize(
    ("arguments", "tool"),
    [
        ({"city": ""}, "get_current_weather"),
        ({"city": "x" * 101}, "get_current_weather"),
        ({}, "get_current_weather"),
        ({"city": "Paris", "days": 0}, "get_forecast"),
        ({"city": "Paris", "days": 8}, "get_forecast"),
        ({"city": "Paris", "days": "many"}, "get_forecast"),
    ],
)
async def test_invalid_arguments_never_reach_the_upstream(
    upstream: Upstream, arguments: dict[str, Any], tool: str
) -> None:
    result = await call(upstream, tool, arguments)
    assert result.is_error is True
    assert upstream.requests == []


async def test_upstream_failures_become_clean_tool_errors(upstream: Upstream) -> None:
    upstream.status = 503
    result = await call(upstream, "get_current_weather", {"city": "Paris"})
    assert result.is_error is True and "HTTP 503" in result.content[0].text

    upstream.status = 200
    upstream.raises = httpx.ConnectTimeout("slow")
    timed_out = await call(upstream, "get_current_weather", {"city": "Paris"})
    assert timed_out.is_error is True and "timed out" in timed_out.content[0].text

    upstream.raises = httpx.ConnectError("dns failure for internal-host.local")
    unreachable = await call(upstream, "get_forecast", {"city": "Paris"})
    assert unreachable.is_error is True
    assert "could not be reached" in unreachable.content[0].text
    assert "internal-host" not in unreachable.content[0].text  # no transport detail

    upstream.raises = None
    upstream.forecast = {"current": {}}
    empty = await call(upstream, "get_current_weather", {"city": "Paris"})
    assert empty.is_error is True and "no current conditions" in empty.content[0].text
    upstream.forecast = {"daily": {"time": []}}
    no_days = await call(upstream, "get_forecast", {"city": "Paris"})
    assert no_days.is_error is True and "no forecast" in no_days.content[0].text


async def test_place_names_cannot_redirect_requests(upstream: Upstream) -> None:
    """Arguments are data: they end up in the query string of the fixed hosts."""
    hostile = "http://169.254.169.254/latest?x=1&name=evil#frag"
    await call(upstream, "get_current_weather", {"city": hostile})
    for request in upstream.requests:
        assert request.url.host in ("geocoding-api.open-meteo.com", "api.open-meteo.com")
    assert upstream.requests[0].url.params["name"] == hostile


async def test_runs_as_a_stdio_server_through_the_gateway_manager() -> None:
    """The real entry point, started the way a registered server is started."""
    manager = McpClientManager(make_settings("sqlite+aiosqlite:///:memory:"))
    spec = ConnectionSpec(
        server_id=uuid.uuid4(),
        name="weather",
        transport="stdio",
        command=sys.executable,
        args=("-m", "mcp_servers.weather"),
        cwd=str(Path(__file__).parent.parent),
    )
    try:
        await manager.start(spec)
        state = await manager.wait_until_settled(spec.server_id, 30)
        assert state.status == HealthStatus.CONNECTED, state.last_error
        assert state.server_name == "weather"
        names = {t.name for t in await manager.list_tools(spec.server_id, timeout=10)}
        assert names == {"find_location", "get_current_weather", "get_forecast"}
    finally:
        await manager.shutdown()
