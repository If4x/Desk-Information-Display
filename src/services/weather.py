"""Open-Meteo weather fetcher (no API key required) with geocoding and offline mock fallback."""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta
from typing import Optional

import httpx

from src.models import ForecastDay, HourlyTempPoint, WeatherConfig, WeatherData

logger = logging.getLogger(__name__)

WMO_CODES: dict[int, str] = {
    0: "Clear Sky",
    1: "Mainly Clear",
    2: "Partly Cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime Fog",
    51: "Light Drizzle",
    53: "Drizzle",
    55: "Heavy Drizzle",
    56: "Freezing Drizzle",
    57: "Heavy Freezing Drizzle",
    61: "Light Rain",
    63: "Rain",
    65: "Heavy Rain",
    66: "Freezing Rain",
    67: "Heavy Freezing Rain",
    71: "Light Snow",
    73: "Snow",
    75: "Heavy Snow",
    77: "Snow Grains",
    80: "Rain Showers",
    81: "Moderate Showers",
    82: "Heavy Showers",
    85: "Snow Showers",
    86: "Heavy Snow Showers",
    95: "Thunderstorm",
    96: "Storm + Hail",
    99: "Severe Storm",
}


def build_mock_weather(config: WeatherConfig, forecast_days: int = 4) -> WeatherData:
    today = date.today()
    is_f = config.unit == "F"
    t_now = 64.0 if is_f else 18.0
    t_feels = 63.0 if is_f else 17.0
    forecast = []
    pattern = [
        (12, 20, 2, 15),
        (10, 17, 61, 65),
        (11, 21, 0, 5),
        (13, 22, 1, 10),
        (9, 16, 3, 30),
        (8, 15, 80, 70),
        (11, 19, 2, 20),
    ]
    days_count = max(1, min(14, int(forecast_days)))
    for delta in range(days_count):
        lo_c, hi_c, code, pop = pattern[delta % len(pattern)]
        d = today + timedelta(days=delta)
        lo = round(lo_c * 9 / 5 + 32, 1) if is_f else float(lo_c)
        hi = round(hi_c * 9 / 5 + 32, 1) if is_f else float(hi_c)
        forecast.append(
            ForecastDay(
                date=d.isoformat(),
                day_label="Today" if delta == 0 else d.strftime("%a %d.%m") if days_count > 4 else d.strftime("%a"),
                temp_min=lo,
                temp_max=hi,
                weather_code=code,
                condition=WMO_CODES.get(code, "Cloudy"),
                precip_prob=pop,
            )
        )
    # Build realistic smooth 24-hour temperature curve for today (coolest ~05:00, warmest ~15:00)
    lo_base = 12.0
    hi_base = 20.0
    hourly_today: list[HourlyTempPoint] = []
    for hr in range(24):
        # Sinusoidal diurnal cycle peaking at 15:00
        phase = (hr - 9.0) * math.pi / 12.0
        temp_c = (lo_base + hi_base) / 2.0 + ((hi_base - lo_base) / 2.0) * math.sin(phase)
        temp_val = round(temp_c * 9 / 5 + 32, 1) if is_f else round(temp_c, 1)
        hourly_today.append(HourlyTempPoint(hour=hr, temp=temp_val))

    return WeatherData(
        location_name=config.location_name or "Demo City",
        temperature=t_now,
        feels_like=t_feels,
        humidity=58,
        wind_speed=12.4,
        weather_code=2,
        condition="Partly Cloudy",
        unit=config.unit,
        fetched_at=datetime.now(),
        forecast=forecast,
        hourly_today=hourly_today,
        is_mock=True,
    )


async def fetch_weather(config: WeatherConfig, forecast_days: int = 4) -> Optional[WeatherData]:
    if not config.enabled:
        return None

    days_count = max(1, min(14, int(forecast_days)))
    temp_unit = "fahrenheit" if config.unit == "F" else "celsius"
    params = {
        "latitude": config.latitude,
        "longitude": config.longitude,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m",
        "hourly": "temperature_2m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "temperature_unit": temp_unit,
        "timezone": "auto",
        "forecast_days": days_count,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
            resp.raise_for_status()
            data = resp.json()

        current = data.get("current", {})
        daily = data.get("daily", {})
        hourly = data.get("hourly", {})
        code = int(current.get("weather_code", 0))

        forecast: list[ForecastDay] = []
        dates = daily.get("time", [])
        mins = daily.get("temperature_2m_min", [])
        maxs = daily.get("temperature_2m_max", [])
        codes = daily.get("weather_code", [])
        pops = daily.get("precipitation_probability_max", [])
        today_iso = date.today().isoformat()
        target_today_iso = dates[0] if dates else today_iso

        hourly_today: list[HourlyTempPoint] = []
        h_times = hourly.get("time", [])
        h_temps = hourly.get("temperature_2m", [])
        for ts, tv in zip(h_times, h_temps):
            if isinstance(ts, str) and ts.startswith(target_today_iso) and tv is not None:
                try:
                    hr = int(ts[11:13])
                    hourly_today.append(HourlyTempPoint(hour=hr, temp=float(tv)))
                except (ValueError, IndexError):
                    continue
        hourly_today.sort(key=lambda pt: pt.hour)

        for i, d_str in enumerate(dates):
            try:
                parsed = date.fromisoformat(d_str)
                day_lbl = "Today" if d_str == target_today_iso else parsed.strftime("%a")
            except ValueError:
                day_lbl = d_str
            d_code = int(codes[i]) if i < len(codes) and codes[i] is not None else 0
            forecast.append(
                ForecastDay(
                    date=d_str,
                    day_label=day_lbl,
                    temp_min=float(mins[i]) if i < len(mins) and mins[i] is not None else 0.0,
                    temp_max=float(maxs[i]) if i < len(maxs) and maxs[i] is not None else 0.0,
                    weather_code=d_code,
                    condition=WMO_CODES.get(d_code, "Unknown"),
                    precip_prob=int(pops[i]) if i < len(pops) and pops[i] is not None else None,
                )
            )

        return WeatherData(
            location_name=config.location_name,
            temperature=float(current.get("temperature_2m", 0.0)),
            feels_like=float(current.get("apparent_temperature", current.get("temperature_2m", 0.0))),
            humidity=int(current["relative_humidity_2m"]) if current.get("relative_humidity_2m") is not None else None,
            wind_speed=float(current["wind_speed_10m"]) if current.get("wind_speed_10m") is not None else None,
            weather_code=code,
            condition=WMO_CODES.get(code, "Clear"),
            unit=config.unit,
            fetched_at=datetime.now(),
            forecast=forecast,
            hourly_today=hourly_today,
            is_mock=False,
        )
    except Exception as exc:
        logger.warning("Open-Meteo weather fetch failed: %s", exc)
        if config.use_mock_fallback:
            return build_mock_weather(config, forecast_days=days_count)
        raise


async def fetch_weather_for_query(
    base_config: WeatherConfig,
    location: str = "",
    days: int = 1,
) -> WeatherData:
    """Fetch live weather for either the configured city or a custom CLI-supplied city and day count."""
    days_count = max(1, min(14, int(days)))
    target_cfg = base_config.model_copy(deep=True)
    target_cfg.enabled = True

    loc = (location or "").strip()
    if loc:
        hits = await geocode_city(loc)
        if not hits:
            if target_cfg.use_mock_fallback:
                target_cfg.location_name = loc
                return build_mock_weather(target_cfg, forecast_days=days_count)
            raise ValueError(f"Location '{loc}' not found.")
        top = hits[0]
        label = top["name"]
        if top.get("country"):
            label = f"{label}, {top['country']}"
        target_cfg.location_name = label
        target_cfg.latitude = float(top["latitude"])
        target_cfg.longitude = float(top["longitude"])

    data = await fetch_weather(target_cfg, forecast_days=days_count)
    if data is None:
        return build_mock_weather(target_cfg, forecast_days=days_count)
    return data


async def geocode_city(query: str) -> list[dict]:
    """Search cities using Open-Meteo geocoding API for easy Web UI configuration."""
    if not query.strip():
        return []
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            resp = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": query.strip(), "count": 5, "language": "en", "format": "json"},
            )
            resp.raise_for_status()
            results = resp.json().get("results", []) or []
            return [
                {
                    "name": item.get("name", ""),
                    "admin1": item.get("admin1", ""),
                    "country": item.get("country", ""),
                    "latitude": item.get("latitude"),
                    "longitude": item.get("longitude"),
                }
                for item in results
            ]
    except Exception as exc:
        logger.warning("City geocoding failed: %s", exc)
        return []
