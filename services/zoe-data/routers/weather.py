"""
FastAPI router for weather.
Mounted at prefix="/api/weather" with tag "weather".

Data sources (priority order):
  1. OpenWeatherMap — if OPENWEATHERMAP_API_KEY is set
  2. Open-Meteo     — free, no API key required (default)

Geocoding (location search):
  1. OpenWeatherMap Geocoding — if API key set
  2. Open-Meteo Geocoding API — free fallback
"""
import lookup_door
import os
import panel_principal
import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from auth import get_current_user, require_admin
from database import get_db
from models import WeatherPreferences
from push import broadcaster

router = APIRouter(prefix="/api/weather", tags=["weather"])
logger = logging.getLogger(__name__)

OPENWEATHERMAP_API_KEY = os.environ.get("OPENWEATHERMAP_API_KEY", "")

# Keyed TTL cache: {(kind, lat, lon) -> {"ts": monotonic, "data": reading}}.
# Coords are rounded to 3 dp (~110 m) so home-prefs jitter still hits. Replaces
# the old single flat slot, whose one-reading-across-users design forced two
# workarounds (skybridge's cached-city mismatch check and the named-location
# cache=False bypass) — a keyed cache makes both structurally impossible: a
# "weather in Perth" reading lives under Perth's coords and can never feed a
# home-area (or another user's) query.
_weather_cache: dict = {}
_WEATHER_TTL_S = float(os.environ.get("ZOE_WEATHER_CACHE_TTL_S", "600"))


def _ckey(kind: str, lat: float, lon: float) -> tuple:
    return (kind, round(float(lat), 3), round(float(lon), 3))


def _cache_get(kind: str, lat: float, lon: float) -> dict | None:
    """Fresh (within-TTL) cached reading for these coords, else None."""
    entry = _weather_cache.get(_ckey(kind, lat, lon))
    if entry and (time.monotonic() - entry["ts"]) < _WEATHER_TTL_S:
        return entry["data"]
    return None


def _cache_get_stale(kind: str, lat: float, lon: float) -> dict | None:
    """Any-age cached reading for these coords — provider-down fallback only.
    Keyed, so a stale reading is at least for the RIGHT place, never another
    city's (the old flat slot could hand a Perth failure the home reading)."""
    entry = _weather_cache.get(_ckey(kind, lat, lon))
    return entry["data"] if entry else None


def _cache_put(kind: str, lat: float, lon: float, data: dict) -> None:
    _weather_cache[_ckey(kind, lat, lon)] = {"ts": time.monotonic(), "data": data}

# Default location: Geraldton, Western Australia
DEFAULT_CITY = "Geraldton"
DEFAULT_COUNTRY = "AU"
DEFAULT_LAT = -28.7774
DEFAULT_LON = 114.6158
SYSTEM_WEATHER_DEFAULT_KEY = "weather_default_location"

# WMO weather code → (description, OWM-style icon code)
_WMO_MAP = {
    0:  ("clear sky",          "01d"),
    1:  ("mainly clear",       "01d"),
    2:  ("partly cloudy",      "02d"),
    3:  ("overcast",           "04d"),
    45: ("fog",                "50d"),
    48: ("icy fog",            "50d"),
    51: ("light drizzle",      "09d"),
    53: ("moderate drizzle",   "09d"),
    55: ("heavy drizzle",      "09d"),
    61: ("light rain",         "10d"),
    63: ("moderate rain",      "10d"),
    65: ("heavy rain",         "10d"),
    71: ("light snow",         "13d"),
    73: ("moderate snow",      "13d"),
    75: ("heavy snow",         "13d"),
    77: ("snow grains",        "13d"),
    80: ("light showers",      "09d"),
    81: ("moderate showers",   "09d"),
    82: ("heavy showers",      "09d"),
    85: ("light snow showers", "13d"),
    86: ("heavy snow showers", "13d"),
    95: ("thunderstorm",       "11d"),
    96: ("thunderstorm + hail","11d"),
    99: ("thunderstorm + hail","11d"),
}


def _wmo_info(code, is_night: bool = False):
    desc, icon = _WMO_MAP.get(code, ("unknown", "01d"))
    if is_night and icon.endswith("d"):
        icon = icon[:-1] + "n"
    return desc, icon


def _row_to_prefs(row) -> Optional[dict]:
    if row is None:
        return None
    d = dict(row)
    if "use_current_location" in d and d["use_current_location"] is not None:
        d["use_current_location"] = bool(d["use_current_location"])
    return d


def _resolve_location(prefs: Optional[dict], fallback: Optional[dict] = None) -> tuple:
    """Return (lat, lon, city, country) with optional system-level fallback."""
    if prefs:
        lat = prefs.get("latitude")
        lon = prefs.get("longitude")
        city = prefs.get("city") or (fallback or {}).get("city") or DEFAULT_CITY
        country = prefs.get("country") or (fallback or {}).get("country") or DEFAULT_COUNTRY
        if lat is not None and lon is not None:
            return lat, lon, city, country
    if fallback:
        lat = fallback.get("latitude")
        lon = fallback.get("longitude")
        city = fallback.get("city") or DEFAULT_CITY
        country = fallback.get("country") or DEFAULT_COUNTRY
        if lat is not None and lon is not None:
            return lat, lon, city, country
    return DEFAULT_LAT, DEFAULT_LON, DEFAULT_CITY, DEFAULT_COUNTRY


async def _geocode(name: str) -> Optional[tuple]:
    """Resolve a free-text place name ("Perth", "Perth, WA") to
    (lat, lon, city, country) so the user can ask about weather somewhere other
    than their saved home area. Uses Open-Meteo's free, keyless geocoding API
    regardless of the weather provider. Returns None if it can't be resolved."""
    await lookup_door.acheck(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: nothing leaves for someone off the roster; off = a flag read
    q = (name or "").strip()
    if not q:
        return None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": q, "count": 1, "language": "en", "format": "json"},
            )
            lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
            r.raise_for_status()
            data = r.json()
        results = data.get("results") or []
        if not results:
            return None
        top = results[0]
        lat, lon = top.get("latitude"), top.get("longitude")
        if lat is None or lon is None:
            return None
        city = top.get("name") or q
        country = top.get("country_code") or top.get("country") or ""
        return float(lat), float(lon), city, country
    except Exception:
        logger.warning("weather geocode failed for %r", q, exc_info=True)
        return None


def _timezone_from_name(name: str | None):
    if not name:
        return timezone.utc
    try:
        return ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _weather_now(tz) -> datetime:
    return datetime.now(tz)


def _parse_local_forecast_time(value: str, tz) -> datetime:
    dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def _parse_owm_forecast_time(item: dict, tz) -> datetime | None:
    if not isinstance(item, dict):
        return None
    try:
        if item.get("dt") is not None:
            return datetime.fromtimestamp(item["dt"], tz=timezone.utc).astimezone(tz)
        dt_txt = str(item.get("dt_txt") or "")
        dt = datetime.strptime(dt_txt, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return dt.astimezone(tz)
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _owm_weather_info(item: dict) -> dict:
    weather_items = item.get("weather")
    if isinstance(weather_items, list) and weather_items and isinstance(weather_items[0], dict):
        return weather_items[0]
    if isinstance(weather_items, dict):
        return weather_items
    return {}


def _owm_main_info(item: dict) -> dict:
    main = item.get("main")
    return main if isinstance(main, dict) else {}


async def _get_system_default_location(db) -> dict:
    """Read admin-configured default weather location from DB."""
    try:
        cursor = await db.execute(
            "SELECT value FROM system_preferences WHERE key = ?",
            [SYSTEM_WEATHER_DEFAULT_KEY],
        )
        row = await cursor.fetchone()
        if row and row["value"]:
            parsed = json.loads(row["value"])
            if isinstance(parsed, dict):
                lat = parsed.get("latitude")
                lon = parsed.get("longitude")
                if lat is not None and lon is not None:
                    return {
                        "latitude": float(lat),
                        "longitude": float(lon),
                        "city": parsed.get("city") or DEFAULT_CITY,
                        "country": parsed.get("country") or DEFAULT_COUNTRY,
                        "timezone": parsed.get("timezone") or os.environ.get("ZOE_TIMEZONE", "Australia/Perth"),
                        "source": "db",
                    }
    except Exception:
        pass
    return {
        "latitude": float(os.environ.get("ZOE_LOCATION_LAT", str(DEFAULT_LAT))),
        "longitude": float(os.environ.get("ZOE_LOCATION_LON", str(DEFAULT_LON))),
        "city": os.environ.get("ZOE_LOCATION_CITY", DEFAULT_CITY),
        "country": os.environ.get("ZOE_LOCATION_COUNTRY", DEFAULT_COUNTRY),
        "timezone": os.environ.get("ZOE_TIMEZONE", "Australia/Perth"),
        "source": "env",
    }


# ─── Open-Meteo implementation (no API key) ───────────────────────────────────

async def _fetch_openmeteo_current(lat: float, lon: float, city: str, country: str) -> dict:
    await lookup_door.acheck(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: nothing leaves for someone off the roster; off = a flag read
    params = {
        "latitude": lat,
        "longitude": lon,
        "current_weather": "true",
        "hourly": "temperature_2m,weathercode,relativehumidity_2m,apparent_temperature,windspeed_10m",
        "daily": "temperature_2m_max,temperature_2m_min,weathercode,sunrise,sunset,precipitation_probability_max",
        "timezone": "auto",
        "forecast_days": 6,
        "wind_speed_unit": "ms",  # m/s like OpenWeatherMap metric
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
            lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
            r.raise_for_status()
            data = r.json()

        cw = data.get("current_weather", {})
        hourly = data.get("hourly", {})
        daily_d = data.get("daily", {})

        wmo_code = int(cw.get("weathercode", 0))
        is_night = cw.get("is_day", 1) == 0
        desc, icon = _wmo_info(wmo_code, is_night)

        # Current hour index for humidity/feels-like
        now_iso = cw.get("time", "")
        h_times = hourly.get("time", [])
        cur_idx = next((i for i, t in enumerate(h_times) if t == now_iso), 0)

        humidity   = hourly.get("relativehumidity_2m", [None])[cur_idx] if hourly.get("relativehumidity_2m") else None
        feels_like = hourly.get("apparent_temperature", [None])[cur_idx] if hourly.get("apparent_temperature") else None
        wind_speed = cw.get("windspeed", 0) / 3.6  # km/h → m/s for consistent unit

        # Sunrise/sunset from daily[0]
        sunrise_str = (daily_d.get("sunrise") or [None])[0]
        sunset_str  = (daily_d.get("sunset")  or [None])[0]
        # Open-Meteo returns local ISO: "2025-01-01T06:30" — add Z-offset for JS Date()
        def _fix_iso(s):
            if s and "T" in s and "+" not in s and "Z" not in s:
                return s + ":00"  # keep as-is, JS will parse in local TZ which is correct
            return s

        result = {
            "temp": cw.get("temperature"),
            "feels_like": feels_like,
            "humidity": humidity,
            "wind_speed": round(wind_speed, 2) if wind_speed else None,
            "description": desc,
            "icon": icon,
            "city": city,
            "country": country,
            "sunrise": _fix_iso(sunrise_str),
            "sunset": _fix_iso(sunset_str),
            "_hourly_raw": {
                "times": h_times,
                "temps": hourly.get("temperature_2m", []),
                "codes": hourly.get("weathercode", []),
                "timezone": data.get("timezone"),
            },
            "_daily_raw": daily_d,
        }
        _cache_put("current", lat, lon, result)
        return result
    except Exception:
        logger.exception("open-meteo current weather fetch failed")
        return _cache_get_stale("current", lat, lon) or {"cached": False, "error": "Weather provider unavailable"}


async def _fetch_openmeteo_forecast(lat: float, lon: float) -> dict:
    """Build hourly+daily forecast from Open-Meteo."""
    # Reuse the fresh current reading's raw hourly/daily — keyed by THESE coords,
    # so a named-location forecast can never ride the home area's data (the old
    # flat slot needed a cache=False bypass to guarantee that).
    await lookup_door.acheck(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: nothing leaves for someone off the roster; off = a flag read
    cached = _cache_get("current", lat, lon) or {}
    hourly_raw = cached.get("_hourly_raw") or {}
    daily_raw  = cached.get("_daily_raw") or {}

    # If cache is fresh enough, use it; otherwise re-fetch
    if not hourly_raw:
        params = {
            "latitude": lat, "longitude": lon,
            "hourly": "temperature_2m,weathercode",
            "daily": "temperature_2m_max,temperature_2m_min,weathercode,precipitation_probability_max",
            "timezone": "auto", "forecast_days": 6,
        }
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
                lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
                r.raise_for_status()
                data = r.json()
            hourly_raw = {"times": data["hourly"]["time"], "temps": data["hourly"]["temperature_2m"],
                          "codes": data["hourly"]["weathercode"], "timezone": data.get("timezone")}
            daily_raw  = data.get("daily", {})
        except Exception:
            logger.exception("open-meteo forecast fetch failed")
            return _cache_get_stale("forecast", lat, lon) or {"hourly": [], "daily": [], "error": "Weather provider unavailable"}

    # Hourly: next 8 slots from now in the provider/location timezone.
    provider_tz = _timezone_from_name(hourly_raw.get("timezone"))
    now = _weather_now(provider_tz)
    h_times = hourly_raw.get("times", [])
    h_temps = hourly_raw.get("temps", [])
    h_codes = hourly_raw.get("codes", [])
    hourly = []
    for i, t in enumerate(h_times):
        try:
            dt = _parse_local_forecast_time(t, provider_tz)
            if dt < now:
                continue
        except Exception:
            continue
        code = int(h_codes[i]) if i < len(h_codes) else 0
        desc, icon = _wmo_info(code, dt.hour < 6 or dt.hour >= 20)
        hourly.append({"time": t, "temp": h_temps[i] if i < len(h_temps) else None, "description": desc, "icon": icon})
        if len(hourly) >= 8:
            break

    # Daily: skip today, next 5 days. Today's own outlook (high/low/rain chance)
    # rides separately in ``today`` so "how hot is it going to get" has a source.
    today_str = now.date().isoformat()
    d_dates = daily_raw.get("time", [])
    d_maxes = daily_raw.get("temperature_2m_max", [])
    d_mins  = daily_raw.get("temperature_2m_min", [])
    d_codes = daily_raw.get("weathercode", [])
    d_pops  = daily_raw.get("precipitation_probability_max") or []
    today = None
    daily = []
    for i, date_str in enumerate(d_dates):
        if date_str == today_str:
            t_code = int(d_codes[i]) if i < len(d_codes) else 0
            t_desc, _t_icon = _wmo_info(t_code)
            today = {
                "day": date_str,
                "high": d_maxes[i] if i < len(d_maxes) else None,
                "low":  d_mins[i]  if i < len(d_mins)  else None,
                "rain_chance": d_pops[i] if i < len(d_pops) else None,
                "description": t_desc,
            }
            continue
        code = int(d_codes[i]) if i < len(d_codes) else 0
        desc, icon = _wmo_info(code)
        daily.append({
            "day": date_str,
            "high": d_maxes[i] if i < len(d_maxes) else None,
            "low":  d_mins[i]  if i < len(d_mins)  else None,
            "rain_chance": d_pops[i] if i < len(d_pops) else None,
            "description": desc,
            "icon": icon,
        })
        if len(daily) >= 5:
            break

    result = {"hourly": hourly, "daily": daily, "today": today}
    _cache_put("forecast", lat, lon, result)
    return result


# ─── OpenWeatherMap implementation (when API key is set) ──────────────────────

async def _fetch_owm_current(lat: float, lon: float, city: str, country: str) -> dict:
    await lookup_door.acheck(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: nothing leaves for someone off the roster; off = a flag read
    params = {"appid": OPENWEATHERMAP_API_KEY, "units": "metric", "lat": lat, "lon": lon}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get("https://api.openweathermap.org/data/2.5/weather", params=params)
            lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
            r.raise_for_status()
            data = r.json()

        sys_d = data.get("sys", {})
        wind  = data.get("wind", {})
        sr_ts = sys_d.get("sunrise")
        ss_ts = sys_d.get("sunset")

        result = {
            "temp":        data.get("main", {}).get("temp"),
            "feels_like":  data.get("main", {}).get("feels_like"),
            "humidity":    data.get("main", {}).get("humidity"),
            "wind_speed":  wind.get("speed"),
            "wind_deg":    wind.get("deg"),
            "description": (data.get("weather") or [{}])[0].get("description"),
            "icon":        (data.get("weather") or [{}])[0].get("icon"),
            "city":        data.get("name") or city,
            "country":     sys_d.get("country") or country,
            "sunrise": datetime.fromtimestamp(sr_ts, tz=timezone.utc).isoformat() if sr_ts else None,
            "sunset":  datetime.fromtimestamp(ss_ts, tz=timezone.utc).isoformat() if ss_ts else None,
            "pressure":    data.get("main", {}).get("pressure"),
            "visibility":  data.get("visibility"),
        }
        _cache_put("current", lat, lon, result)
        return result
    except Exception:
        logger.exception("openweathermap current weather fetch failed")
        return _cache_get_stale("current", lat, lon) or {"cached": False, "error": "Weather provider unavailable"}


async def _fetch_owm_forecast(lat: float, lon: float) -> dict:
    await lookup_door.acheck(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: nothing leaves for someone off the roster; off = a flag read
    params = {"appid": OPENWEATHERMAP_API_KEY, "units": "metric", "cnt": 40, "lat": lat, "lon": lon}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            r = await client.get("https://api.openweathermap.org/data/2.5/forecast", params=params)
            lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
            r.raise_for_status()
            data = r.json()
        items = data.get("list", [])
        try:
            city = data.get("city")
            if not isinstance(city, dict):
                city = {}
            provider_offset = int(city.get("timezone") or 0)
            provider_tz = timezone(timedelta(seconds=provider_offset))
        except (TypeError, ValueError, OverflowError):
            provider_tz = timezone.utc
        now = _weather_now(provider_tz)

        hourly = []
        for item in items:
            item_dt = _parse_owm_forecast_time(item, provider_tz)
            if item_dt is None:
                continue
            if item_dt < now:
                continue
            wa = _owm_weather_info(item)
            main = _owm_main_info(item)
            hourly.append({
                "time": item_dt.isoformat(),
                "temp": main.get("temp"),
                "description": wa.get("description"),
                "icon": wa.get("icon"),
            })
            if len(hourly) >= 8:
                break

        day_buckets: dict = defaultdict(list)
        for item in items:
            item_dt = _parse_owm_forecast_time(item, provider_tz)
            if item_dt is None:
                continue
            day_buckets[item_dt.date().isoformat()].append(item)

        daily = []
        today = None
        today_str = now.date().isoformat()
        for date_key in sorted(day_buckets.keys()):
            if date_key == today_str:
                # OWM's 3-hourly list only covers what is LEFT of today, so this
                # high/low is the remaining-day range; ``pop`` is a 0..1 chance.
                t_entries = day_buckets[date_key]
                t_temps = [_owm_main_info(e).get("temp") for e in t_entries if _owm_main_info(e).get("temp") is not None]
                t_pops = [e.get("pop") for e in t_entries if isinstance(e.get("pop"), (int, float))]
                t_wa = _owm_weather_info(t_entries[0])
                today = {
                    "day": date_key,
                    "high": max(t_temps) if t_temps else None,
                    "low": min(t_temps) if t_temps else None,
                    "rain_chance": round(max(t_pops) * 100) if t_pops else None,
                    "description": t_wa.get("description"),
                }
                continue
            entries = day_buckets[date_key]
            temps = [_owm_main_info(e).get("temp") for e in entries if _owm_main_info(e).get("temp") is not None]
            midday = min(entries, key=lambda e: abs(_parse_owm_forecast_time(e, provider_tz).hour - 12))
            wa = _owm_weather_info(midday)
            pops = [e.get("pop") for e in entries if isinstance(e.get("pop"), (int, float))]
            daily.append({
                "day":  date_key,
                "high": max(temps) if temps else None,
                "low":  min(temps) if temps else None,
                "rain_chance": round(max(pops) * 100) if pops else None,
                "description": wa.get("description"),
                "icon": wa.get("icon"),
            })
            if len(daily) >= 5:
                break

        result = {"hourly": hourly, "daily": daily, "today": today}
        _cache_put("forecast", lat, lon, result)
        return result
    except Exception:
        logger.exception("openweathermap forecast fetch failed")
        return _cache_get_stale("forecast", lat, lon) or {"hourly": [], "daily": [], "error": "Weather provider unavailable"}


# ─── Public route helpers ─────────────────────────────────────────────────────

async def _get_current(lat, lon, city, country):
    """Current weather for coords — fresh keyed-cache hit short-circuits the
    provider call (voice replies stay instant on the panel-warmed home area)."""
    hit = _cache_get("current", lat, lon)
    if hit is not None:
        return hit
    if OPENWEATHERMAP_API_KEY:
        return await _fetch_owm_current(lat, lon, city, country)
    return await _fetch_openmeteo_current(lat, lon, city, country)


async def _get_forecast(lat, lon):
    hit = _cache_get("forecast", lat, lon)
    if hit is not None:
        return hit
    if OPENWEATHERMAP_API_KEY:
        return await _fetch_owm_forecast(lat, lon)
    return await _fetch_openmeteo_forecast(lat, lon)


# ─── Routes ───────────────────────────────────────────────────────────────────

def _note_member(user) -> None:
    """Note the caller for the lookups door only when they are an identified member. An unsigned guest / the bare panel
    (the wall card's periodic poll) stays automatic: nothing is recorded and nobody is refused."""
    if not panel_principal.is_guest_id((user or {}).get("user_id")):
        panel_principal._note_actor(user)


@router.get("/",response_model=dict)
@router.get("/current", response_model=dict)
async def get_current_weather(user: dict = Depends(get_current_user), db=Depends(get_db)):
    _note_member(user)      # a signed-in member's weather is THEIR lookup (the Zoe OS lookups door: refused off the roster, recorded); a guest's is automatic
    cursor = await db.execute("SELECT * FROM weather_preferences WHERE user_id = ?", [user["user_id"]])
    prefs  = _row_to_prefs(await cursor.fetchone())
    fallback = await _get_system_default_location(db)
    lat, lon, city, country = _resolve_location(prefs, fallback=fallback)
    result = await _get_current(lat, lon, city, country)
    # Strip internal cache keys before returning
    return {k: v for k, v in result.items() if not k.startswith("_")}


@router.get("/forecast", response_model=dict)
async def get_forecast(user: dict = Depends(get_current_user), db=Depends(get_db)):
    _note_member(user)      # as the current reading above
    cursor = await db.execute("SELECT * FROM weather_preferences WHERE user_id = ?", [user["user_id"]])
    prefs  = _row_to_prefs(await cursor.fetchone())
    fallback = await _get_system_default_location(db)
    lat, lon, city, country = _resolve_location(prefs, fallback=fallback)
    # Warm the current reading for THESE coords first (Open-Meteo hourly reuse);
    # a fresh keyed hit makes this a no-op.
    await _get_current(lat, lon, city, country)
    return await _get_forecast(lat, lon)


@router.get("/preferences", response_model=dict)
async def get_preferences(user: dict = Depends(get_current_user), db=Depends(get_db)):
    cursor = await db.execute("SELECT * FROM weather_preferences WHERE user_id = ?", [user["user_id"]])
    row = await cursor.fetchone()
    if row is None:
        fallback = await _get_system_default_location(db)
        return {
            "city": fallback.get("city", DEFAULT_CITY), "country": fallback.get("country", DEFAULT_COUNTRY),
            "latitude": fallback.get("latitude", DEFAULT_LAT), "longitude": fallback.get("longitude", DEFAULT_LON),
            "temperature_unit": "celsius", "use_current_location": False,
        }
    return _row_to_prefs(row)


@router.post("/preferences", response_model=dict)
async def update_preferences(payload: WeatherPreferences, user: dict = Depends(get_current_user), db=Depends(get_db)):
    user_id = user["user_id"]
    await db.execute(
        """INSERT INTO weather_preferences (
            user_id, latitude, longitude, city, country,
            temperature_unit, use_current_location, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NOW())
        ON CONFLICT(user_id) DO UPDATE SET
            latitude=excluded.latitude, longitude=excluded.longitude,
            city=excluded.city, country=excluded.country,
            temperature_unit=excluded.temperature_unit,
            use_current_location=excluded.use_current_location,
            updated_at=NOW()
        """,
        (user_id, payload.latitude, payload.longitude, payload.city, payload.country,
         payload.temperature_unit, 1 if payload.use_current_location else 0),
    )
    await db.commit()
    _weather_cache.clear()  # force fresh fetch with new location

    cursor = await db.execute("SELECT * FROM weather_preferences WHERE user_id = ?", [user_id])
    prefs = _row_to_prefs(await cursor.fetchone())
    await broadcaster.broadcast("weather", "preferences_updated", prefs)
    return prefs


@router.get("/default-location", response_model=dict)
async def get_default_location(user: dict = Depends(require_admin), db=Depends(get_db)):
    return await _get_system_default_location(db)


@router.put("/default-location", response_model=dict)
async def update_default_location(payload: dict, user: dict = Depends(require_admin), db=Depends(get_db)):
    city = str((payload or {}).get("city", "")).strip()
    country = str((payload or {}).get("country", DEFAULT_COUNTRY)).strip().upper()[:2] or DEFAULT_COUNTRY
    timezone_value = str((payload or {}).get("timezone", os.environ.get("ZOE_TIMEZONE", "Australia/Perth"))).strip()
    try:
        lat = float((payload or {}).get("latitude"))
        lon = float((payload or {}).get("longitude"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="latitude/longitude must be numeric") from exc

    if not city:
        raise HTTPException(status_code=400, detail="city is required")
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise HTTPException(status_code=400, detail="latitude/longitude out of range")

    value = {
        "latitude": lat,
        "longitude": lon,
        "city": city,
        "country": country,
        "timezone": timezone_value or "Australia/Perth",
    }
    await db.execute(
        """INSERT INTO system_preferences (key, value, updated_by, updated_at)
           VALUES (?, ?, ?, NOW())
           ON CONFLICT(key) DO UPDATE SET
             value=excluded.value,
             updated_by=excluded.updated_by,
             updated_at=NOW()
        """,
        [SYSTEM_WEATHER_DEFAULT_KEY, json.dumps(value), user.get("user_id", "admin")],
    )
    await db.commit()
    _weather_cache.clear()
    return {**value, "source": "db"}


@router.get("/location/search", response_model=dict)
async def search_locations(query: str = "", limit: int = 8, user: dict = Depends(get_current_user)):
    """Search locations. Uses OpenWeatherMap geocoding (if key set) or Open-Meteo geocoding."""
    _note_member(user)      # a place typed by a signed-in caller is THEIR lookup (nothing else notes this request's caller)
    await lookup_door.acheck(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: nothing leaves for someone off the roster; off = a flag read
    if not query or len(query) < 2:
        return {"results": []}

    if OPENWEATHERMAP_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                r = await client.get(
                    "http://api.openweathermap.org/geo/1.0/direct",
                    params={"q": query, "limit": min(limit, 10), "appid": OPENWEATHERMAP_API_KEY},
                )
                lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
                r.raise_for_status()
                data = r.json()
            results = [{"name": i.get("name",""), "lat": i.get("lat"), "lon": i.get("lon"),
                        "country": i.get("country",""), "admin1": i.get("state","")}
                       for i in data if i.get("lat") is not None]
            return {"results": results}
        except Exception:
            pass  # fall through to Open-Meteo geocoding

    # Open-Meteo geocoding (free, no key)
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            r = await client.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": query, "count": min(limit, 10), "language": "en", "format": "json"},
            )
            lookup_door.sent(lookup_door.WEATHER)      # ZOE_OS_LOOKUPS=kernel: it has been sent: told to the kernel now; off = a flag read
            r.raise_for_status()
            data = r.json()
        results = [
            {"name": i.get("name",""), "lat": i.get("latitude"), "lon": i.get("longitude"),
             "country": i.get("country",""), "admin1": i.get("admin1","")}
            for i in data.get("results", [])
            if i.get("latitude") is not None
        ]
        return {"results": results}
    except Exception:
        logger.exception("weather location search failed")
        return {"results": [], "error": "Location search unavailable"}
