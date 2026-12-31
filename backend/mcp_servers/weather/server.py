"""Weather MCP server (custom, bundled with the gateway).

Serves current conditions and forecasts from Open-Meteo, which needs no API
key. Built on the official MCP SDK; runs over stdio:

    python -m mcp_servers.weather

Register it in the gateway as a stdio server with
``{"command": "python", "args": ["-m", "mcp_servers.weather"]}``.

The upstream hosts are fixed. Tool arguments only ever become query-string
values, so a caller cannot make this server send requests anywhere else.
"""

from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

GEOCODING_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

# WMO weather interpretation codes, as used by Open-Meteo.
WMO_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}

City = Annotated[str, Field(min_length=1, max_length=100, description="City or place name")]


class Location(BaseModel):
    name: str
    country: str | None
    latitude: float
    longitude: float
    timezone: str | None


class CurrentWeather(BaseModel):
    location: Location
    observed_at: str
    temperature_c: float
    apparent_temperature_c: float | None
    relative_humidity_percent: float | None
    wind_speed_kmh: float | None
    precipitation_mm: float | None
    conditions: str


class DailyForecast(BaseModel):
    date: str
    min_temperature_c: float
    max_temperature_c: float
    precipitation_mm: float | None
    precipitation_probability_percent: float | None
    conditions: str


class Forecast(BaseModel):
    location: Location
    days: list[DailyForecast]


class WeatherError(ToolError):
    """A failure whose message is safe to show to the caller.

    The SDK hides the text of any other exception from the client, so
    unexpected errors never leak internals.
    """


def describe(code: Any) -> str:
    return WMO_CODES.get(int(code), f"Unknown (code {code})") if code is not None else "Unknown"


class WeatherService:
    def __init__(self, http: httpx.AsyncClient | None = None) -> None:
        # Injectable so tests run without network access.
        self._http = http
        self._owns_http = http is None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0),
                follow_redirects=False,
                headers={"User-Agent": "mcp-weather-server"},
            )
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and self._owns_http:
            await self._http.aclose()

    async def _get(self, url: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            response = await self._client().get(url, params=params)
        except httpx.TimeoutException as exc:
            raise WeatherError("The weather service timed out") from exc
        except httpx.HTTPError as exc:
            raise WeatherError("The weather service could not be reached") from exc
        if response.status_code != httpx.codes.OK:
            raise WeatherError(f"The weather service returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise WeatherError("The weather service returned an unreadable response") from exc
        if not isinstance(data, dict):
            raise WeatherError("The weather service returned an unexpected response")
        return data

    async def geocode(self, city: str) -> Location:
        data = await self._get(
            GEOCODING_URL, {"name": city.strip(), "count": 1, "language": "en", "format": "json"}
        )
        results = data.get("results") or []
        if not results:
            raise WeatherError(f"No place found matching {city.strip()!r}")
        top = results[0]
        return Location(
            name=top["name"],
            country=top.get("country"),
            latitude=top["latitude"],
            longitude=top["longitude"],
            timezone=top.get("timezone"),
        )

    async def current(self, city: str) -> CurrentWeather:
        location = await self.geocode(city)
        data = await self._get(
            FORECAST_URL,
            {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "wind_speed_10m,precipitation,weather_code",
                "timezone": "auto",
            },
        )
        current = data.get("current")
        if not isinstance(current, dict) or "temperature_2m" not in current:
            raise WeatherError("The weather service returned no current conditions")
        return CurrentWeather(
            location=location,
            observed_at=str(current.get("time", "")),
            temperature_c=current["temperature_2m"],
            apparent_temperature_c=current.get("apparent_temperature"),
            relative_humidity_percent=current.get("relative_humidity_2m"),
            wind_speed_kmh=current.get("wind_speed_10m"),
            precipitation_mm=current.get("precipitation"),
            conditions=describe(current.get("weather_code")),
        )

    async def forecast(self, city: str, days: int) -> Forecast:
        location = await self.geocode(city)
        data = await self._get(
            FORECAST_URL,
            {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "daily": "temperature_2m_min,temperature_2m_max,precipitation_sum,"
                "precipitation_probability_max,weather_code",
                "forecast_days": days,
                "timezone": "auto",
            },
        )
        daily = data.get("daily")
        if not isinstance(daily, dict) or not daily.get("time"):
            raise WeatherError("The weather service returned no forecast")

        def column(name: str) -> list[Any]:
            values = daily.get(name) or []
            return list(values) + [None] * (len(daily["time"]) - len(values))

        rows = zip(
            daily["time"],
            column("temperature_2m_min"),
            column("temperature_2m_max"),
            column("precipitation_sum"),
            column("precipitation_probability_max"),
            column("weather_code"),
            strict=True,
        )
        return Forecast(
            location=location,
            days=[
                DailyForecast(
                    date=date,
                    min_temperature_c=low,
                    max_temperature_c=high,
                    precipitation_mm=rain,
                    precipitation_probability_percent=chance,
                    conditions=describe(code),
                )
                for date, low, high, rain, chance, code in rows
            ][:days],
        )


def build_server(http: httpx.AsyncClient | None = None) -> MCPServer:
    service = WeatherService(http)
    server = MCPServer(
        "weather",
        version="1.0.0",
        instructions="Current weather and forecasts for a named place, from Open-Meteo.",
        log_level="ERROR",
    )
    read_only = ToolAnnotations(
        read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
    )

    @server.tool(
        description="Find a place by name and return its coordinates.", annotations=read_only
    )
    async def find_location(city: City) -> Location:
        return await service.geocode(city)

    @server.tool(description="Current weather conditions for a city.", annotations=read_only)
    async def get_current_weather(city: City) -> CurrentWeather:
        return await service.current(city)

    @server.tool(
        description="Daily weather forecast for a city, up to 7 days.", annotations=read_only
    )
    async def get_forecast(
        city: City,
        days: Annotated[int, Field(ge=1, le=7, description="Number of days, 1 to 7")] = 3,
    ) -> Forecast:
        return await service.forecast(city, days)

    @server.resource(
        "weather://codes",
        description="WMO weather codes and their meanings.",
        mime_type="application/json",
    )
    def weather_codes() -> dict[str, str]:
        return {str(code): text for code, text in WMO_CODES.items()}

    @server.prompt(description="Ask for a short weather briefing for a city.")
    def weather_briefing(city: str) -> str:
        return (
            f"Using the weather tools, give a short briefing for {city}: current "
            "conditions, then the outlook for the next three days. Mention anything "
            "a traveller should prepare for."
        )

    return server


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
