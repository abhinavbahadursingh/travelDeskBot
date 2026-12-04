"""Keyless public data for the trip planner: Open-Meteo (geocoding + forecast)
and Wikipedia (places near the destination, with a photo and a short line).

Nothing here is invented: a lookup that fails returns None / [] and the plan
shows that part as missing."""

from __future__ import annotations

import logging
import math
import time
import unicodedata
from datetime import date

import httpx

log = logging.getLogger("traveldesk.open_data")
_timing_log = logging.getLogger("traveldesk.timing")

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
WIKI_URL = "https://en.wikipedia.org/w/api.php"
FORECAST_DAYS = 16  # Open-Meteo's horizon: later days have no forecast
_HEADERS = {"User-Agent": "Wayvik trip planner/0.1"}

_http_singleton: httpx.Client | None = None


def _http() -> httpx.Client:
    global _http_singleton
    if _http_singleton is None:
        _http_singleton = httpx.Client(timeout=15.0, headers=_HEADERS)
    return _http_singleton


def _get(name: str, url: str, params: dict) -> dict | None:
    start = time.monotonic()
    try:
        resp = _http().get(url, params=params)
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as e:
        log.warning("%s failed: %s", name, type(e).__name__)
        data = None
    _timing_log.info(
        "supplier=%s outcome=%s ms=%d",
        name,
        "ok" if data else "error",
        int((time.monotonic() - start) * 1000),
    )
    return data if isinstance(data, dict) else None


NEAR_KM = 75  # a place-name match farther than this from the expected point is another place


def geocode(city: str, near: tuple[float, float] | None = None, country: str | None = None) -> dict | None:
    """{"name", "lat", "lng", "country"} for the trip's destination.

    A name alone is not enough: "Goa" (a state) finds Genoa in Italy and villages in
    Rajasthan, "Dubai" finds villages in Uttar Pradesh. So `near` (the planner's
    approximate point for the destination) decides: the most populous match within
    NEAR_KM of it, else that point itself. Without `near`, only a sizeable place with
    the same name counts, and None is better than another town's weather."""
    name = (city or "").strip()
    if not name:
        return _at(near, city, country)
    params = {"name": name, "count": 10, "language": "en"}
    results = _results(_get("open_meteo_geocode", GEOCODE_URL, params))
    if country:
        results += _results(_get("open_meteo_geocode", GEOCODE_URL, {**params, "countryCode": country}))
    if near:
        close = [(r, _km(near, (r["latitude"], r["longitude"]))) for r in results]
        close = [(r, km) for r, km in close if km <= NEAR_KM]
        if not close:
            return _at(near, city, country)
        best = max(close, key=lambda rk: (rk[0].get("population") or 0, -rk[1]))[0]
        return _view(best, city)
    same_name = [r for r in results if _plain(r.get("name")) == _plain(name)]
    if country:
        same_name = [r for r in same_name if r.get("country_code") == country]
    elif len({r.get("country_code") for r in same_name}) > 1:
        log.warning("geocode: %r names places in several countries and no point was given", name)
        return None  # which one is meant can't be told: no weather beats the wrong town's
    named = [r for r in same_name if _sizeable(r)]
    if not named:
        log.warning("geocode: no sizeable place named %r and no point to check against", name)
        return None
    return _view(max(named, key=lambda r: r.get("population") or 0), city)


def _results(data: dict | None) -> list[dict]:
    return [
        r
        for r in (data or {}).get("results") or []
        if isinstance(r, dict)
        and isinstance(r.get("latitude"), (int, float))
        and isinstance(r.get("longitude"), (int, float))
    ]


def _view(r: dict, city: str) -> dict:
    return {
        "name": r.get("name") or city,
        "lat": r["latitude"],
        "lng": r["longitude"],
        "country": r.get("country"),
    }


def _at(near: tuple[float, float] | None, city: str, country: str | None) -> dict | None:
    if not near:
        return None
    return {"name": city, "lat": near[0], "lng": near[1], "country": country}


def _sizeable(r: dict) -> bool:
    """A town people travel to, not a hamlet that shares its name."""
    return (r.get("population") or 0) >= 10000 or str(r.get("feature_code") or "").startswith(
        ("PPLA", "PPLC", "ADM")
    )


def _plain(text) -> str:
    folded = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    return folded.casefold().strip()


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(h))


def forecast(lat: float, lng: float, start: str, end: str, *, today: date | None = None) -> list[dict]:
    """Daily [{date, hi, lo, code}] for the trip days Open-Meteo forecasts (≤16 days out)."""
    today = today or date.today()
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        return []
    horizon = date.fromordinal(today.toordinal() + FORECAST_DAYS - 1)
    first, last = max(first, today), min(last, horizon)
    if first > last:
        return []
    data = _get(
        "open_meteo_forecast",
        FORECAST_URL,
        {
            "latitude": lat,
            "longitude": lng,
            "daily": "weather_code,temperature_2m_max,temperature_2m_min",
            "timezone": "auto",
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
        },
    )
    daily = (data or {}).get("daily") or {}
    days = daily.get("time") or []
    out = []
    for i, d in enumerate(days):
        try:
            out.append(
                {
                    "date": d,
                    "hi": round(daily["temperature_2m_max"][i]),
                    "lo": round(daily["temperature_2m_min"][i]),
                    "code": int(daily["weather_code"][i]),
                }
            )
        except (KeyError, IndexError, TypeError, ValueError):
            continue
    return out


def places(lat: float, lng: float, *, radius_m: int = 10000, limit: int = 8) -> list[dict]:
    """The most-read Wikipedia articles with coordinates near a point:
    [{name, sub, photoUrl, lat, lng}], most-read first."""
    data = _get(
        "wikipedia_places",
        WIKI_URL,
        {
            "action": "query",
            "format": "json",
            "formatversion": 2,
            "generator": "geosearch",
            "ggscoord": f"{lat}|{lng}",
            "ggsradius": min(radius_m, 10000),
            "ggslimit": 50,
            "prop": "pageimages|description|coordinates|pageviews",
            "piprop": "thumbnail",
            "pithumbsize": 400,
            "pvipdays": 30,
        },
    )
    pages = ((data or {}).get("query") or {}).get("pages") or []
    out = []
    for p in pages:
        coords = (p.get("coordinates") or [{}])[0]
        if not isinstance(p, dict) or coords.get("lat") is None:
            continue
        desc = str(p.get("description") or "")
        if _not_a_sight(desc):
            continue
        views = sum(v for v in (p.get("pageviews") or {}).values() if isinstance(v, int))
        out.append(
            {
                "name": p.get("title"),
                "sub": desc[:80],
                "photoUrl": ((p.get("thumbnail") or {}).get("source")) or None,
                "lat": coords["lat"],
                "lng": coords["lon"],
                "_views": views,
            }
        )
    out.sort(key=lambda x: -x["_views"])
    return [{k: v for k, v in x.items() if k != "_views"} for x in out[:limit]]


# Administrative areas, people and constituencies are near the point but are not things to see.
_SKIP = (
    "village", "town in", "city in", "census town", "constituency", "district", "taluka",
    "neighbourhood", "suburb", "municipality", "panchayat", "politician", "railway station",
    "human settlement", "ward",
)  # fmt: skip


def _not_a_sight(description: str) -> bool:
    d = description.lower()
    return any(w in d for w in _SKIP)
