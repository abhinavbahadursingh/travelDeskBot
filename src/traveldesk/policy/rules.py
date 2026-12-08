"""The shape of a policy's rules and settings, their defaults, and their validation.

A rule left empty (None, or an empty list) is not checked. Money is whole rupees (INR).

Flight rules (per grade):
  allowed_cabins       ["economy", "premium_economy", "business", "first"]; [] = any cabin
  max_fare_inr         cap per one-way, per person
  max_fare_by_band     {"domestic_short", "domestic_long", "international"}: a band's cap replaces
                       max_fare_inr for a flight in that band
  min_advance_days     booked at least this many days before departure
  max_stops            per direction
  max_duration_hours   per direction, door to door (connections included)
  refundable_required  true: the fare must be refundable (free or with a fee)
  preferred_airlines   IATA codes or names: marked "Preferred", never a violation
  blocked_airlines     IATA codes or names: a violation

Hotel rules (per grade):
  max_per_night_inr    {"tier1", "tier2", "tier3"}: per room per night
  max_stars            most stars allowed
  free_cancellation_required
  preferred_chains     chain names: marked "Preferred", never a violation

Settings (per policy version): short_haul_km (domestic short < this), city_tiers {city: 1|2|3}.
"""

from __future__ import annotations

import re
from typing import Any

from traveldesk.policy.models import KINDS, MODES

DEFAULT_GRADE = "default"
DEFAULT_MODE = "require_reason"
CABINS = ("economy", "premium_economy", "business", "first")
BANDS = ("domestic_short", "domestic_long", "international")
TIERS = ("tier1", "tier2", "tier3")
DEFAULT_TIER = 2
DEFAULT_SHORT_HAUL_KM = 1000

# India first. Everything not listed is tier 2 unless the admin sets it.
SEED_TIER1 = ("Delhi NCR", "Mumbai", "Bengaluru", "Chennai", "Hyderabad", "Kolkata", "Pune", "Ahmedabad")
# Other names for the same city, so "Bangalore", "New Delhi" or "Gurugram" find their tier.
ALIASES = {
    "delhi": "delhi ncr",
    "new delhi": "delhi ncr",
    "ncr": "delhi ncr",
    "gurgaon": "delhi ncr",
    "gurugram": "delhi ncr",
    "noida": "delhi ncr",
    "greater noida": "delhi ncr",
    "ghaziabad": "delhi ncr",
    "faridabad": "delhi ncr",
    "bangalore": "bengaluru",
    "bombay": "mumbai",
    "navi mumbai": "mumbai",
    "thane": "mumbai",
    "madras": "chennai",
    "calcutta": "kolkata",
    "secunderabad": "hyderabad",
    "poona": "pune",
}

FLIGHT_DEFAULTS: dict[str, Any] = {
    "allowed_cabins": ["economy", "premium_economy"],
    "max_fare_inr": 10000,
    "max_fare_by_band": {"domestic_short": None, "domestic_long": None, "international": None},
    "min_advance_days": 7,
    "max_stops": 1,
    "max_duration_hours": None,
    "refundable_required": False,
    "preferred_airlines": [],
    "blocked_airlines": [],
}
HOTEL_DEFAULTS: dict[str, Any] = {
    "max_per_night_inr": {"tier1": 7000, "tier2": 5000, "tier3": 3500},
    "max_stars": 4,
    "free_cancellation_required": False,
    "preferred_chains": [],
}
DEFAULTS = {"flight": FLIGHT_DEFAULTS, "hotel": HOTEL_DEFAULTS}


def city_key(name: str | None) -> str:
    """ "New Delhi " → "delhi ncr": lower case, single spaces, aliases resolved."""
    k = re.sub(r"\s+", " ", str(name or "").strip().lower())
    k = re.sub(r"[^\w\s]", "", k)
    return ALIASES.get(k, k)


def default_settings() -> dict:
    return {
        "short_haul_km": DEFAULT_SHORT_HAUL_KM,
        "city_tiers": {city_key(c): 1 for c in SEED_TIER1},
    }


def default_rules() -> dict:
    """{grade: {kind: rules}} for a new policy."""
    return {DEFAULT_GRADE: {k: _copy(v) for k, v in DEFAULTS.items()}}


def _copy(v):
    if isinstance(v, dict):
        return {k: _copy(x) for k, x in v.items()}
    if isinstance(v, list):
        return list(v)
    return v


class Invalid(ValueError):
    """A policy the admin page sent that can't be saved; `errors` is {field path: message}."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))
        self.errors = errors


def _money(v, path: str, errors: dict) -> int | None:
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0 or v > 10_000_000:
        errors[path] = "Enter an amount in rupees above 0 (or leave it empty)."
        return None
    return int(round(v))


def _count(v, path: str, errors: dict, lo: int, hi: int) -> int | None:
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not lo <= v <= hi:
        errors[path] = f"Enter a whole number from {lo} to {hi} (or leave it empty)."
        return None
    return int(v)


def _names(v, path: str, errors: dict) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, str):
        v = [p for p in re.split(r"[,\n]", v)]
    if not isinstance(v, list) or len(v) > 50:
        errors[path] = "Give a list of at most 50 names."
        return []
    out = []
    for x in v:
        s = str(x or "").strip()
        if not s:
            continue
        if len(s) > 60:
            errors[path] = "Each name is at most 60 characters."
            return []
        out.append(s)
    return list(dict.fromkeys(out))


def _flag(v, path: str, errors: dict) -> bool:
    if v in (None, ""):
        return False
    if not isinstance(v, bool):
        errors[path] = "Must be true or false."
        return False
    return v


def clean_flight(r: dict, path: str, errors: dict) -> dict:
    r = r if isinstance(r, dict) else {}
    cabins = r.get("allowed_cabins") or []
    if not isinstance(cabins, list) or any(c not in CABINS for c in cabins):
        errors[f"{path}.allowed_cabins"] = "Choose cabins from: " + ", ".join(CABINS) + "."
        cabins = []
    bands_in = r.get("max_fare_by_band") or {}
    if not isinstance(bands_in, dict):
        errors[f"{path}.max_fare_by_band"] = "Must be an object of bands."
        bands_in = {}
    return {
        "allowed_cabins": [c for c in CABINS if c in cabins],
        "max_fare_inr": _money(r.get("max_fare_inr"), f"{path}.max_fare_inr", errors),
        "max_fare_by_band": {
            b: _money(bands_in.get(b), f"{path}.max_fare_by_band.{b}", errors) for b in BANDS
        },
        "min_advance_days": _count(r.get("min_advance_days"), f"{path}.min_advance_days", errors, 0, 365),
        "max_stops": _count(r.get("max_stops"), f"{path}.max_stops", errors, 0, 5),
        "max_duration_hours": _count(
            r.get("max_duration_hours"), f"{path}.max_duration_hours", errors, 1, 72
        ),
        "refundable_required": _flag(r.get("refundable_required"), f"{path}.refundable_required", errors),
        "preferred_airlines": _names(r.get("preferred_airlines"), f"{path}.preferred_airlines", errors),
        "blocked_airlines": _names(r.get("blocked_airlines"), f"{path}.blocked_airlines", errors),
    }


def clean_hotel(r: dict, path: str, errors: dict) -> dict:
    r = r if isinstance(r, dict) else {}
    caps = r.get("max_per_night_inr") or {}
    if not isinstance(caps, dict):
        errors[f"{path}.max_per_night_inr"] = "Must be an object of tiers."
        caps = {}
    return {
        "max_per_night_inr": {t: _money(caps.get(t), f"{path}.max_per_night_inr.{t}", errors) for t in TIERS},
        "max_stars": _count(r.get("max_stars"), f"{path}.max_stars", errors, 1, 5),
        "free_cancellation_required": _flag(
            r.get("free_cancellation_required"), f"{path}.free_cancellation_required", errors
        ),
        "preferred_chains": _names(r.get("preferred_chains"), f"{path}.preferred_chains", errors),
    }


_GRADE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")


def clean(body: dict) -> dict:
    """The admin page's policy → {name, mode, settings, rules: {grade: {flight, hotel}}, note}.
    Raises Invalid with every problem found."""
    errors: dict[str, str] = {}
    body = body if isinstance(body, dict) else {}
    name = str(body.get("name") or "Travel policy").strip()
    if len(name) > 120:
        errors["name"] = "At most 120 characters."
    mode = body.get("mode") or DEFAULT_MODE
    if mode not in MODES:
        errors["mode"] = "Choose one of: " + ", ".join(MODES) + "."
    settings_in = body.get("settings") or {}
    if not isinstance(settings_in, dict):
        errors["settings"] = "Must be an object."
        settings_in = {}
    short = _count(
        settings_in.get("short_haul_km", DEFAULT_SHORT_HAUL_KM), "settings.short_haul_km", errors, 100, 5000
    )
    tiers_in = settings_in.get("city_tiers")
    tiers: dict[str, int] = {}
    if tiers_in is None:
        tiers = default_settings()["city_tiers"]
    elif not isinstance(tiers_in, dict) or len(tiers_in) > 500:
        errors["settings.city_tiers"] = "Give at most 500 cities, each with tier 1, 2 or 3."
    else:
        for city, tier in tiers_in.items():
            k = city_key(city)
            if not k or len(k) > 60:
                errors["settings.city_tiers"] = f"“{city}” isn't a city name."
                continue
            if tier not in (1, 2, 3):
                errors[f"settings.city_tiers.{k}"] = "Tier must be 1, 2 or 3."
                continue
            tiers[k] = tier
    rules_in = body.get("rules")
    if not isinstance(rules_in, dict) or DEFAULT_GRADE not in rules_in:
        errors["rules"] = "Rules for the “default” grade are required."
        rules_in = rules_in if isinstance(rules_in, dict) else {}
    if len(rules_in) > 20:
        errors["rules"] = "At most 20 grades."
    rules: dict[str, dict] = {}
    for grade, kinds in rules_in.items():
        g = str(grade).strip().lower()
        if not _GRADE.match(g):
            errors[f"rules.{grade}"] = "A grade is letters, digits, - or _ (at most 40)."
            continue
        kinds = kinds if isinstance(kinds, dict) else {}
        rules[g] = {}
        for kind in KINDS:
            if kind in kinds and kinds[kind] is not None:
                fn = clean_flight if kind == "flight" else clean_hotel
                rules[g][kind] = fn(kinds[kind], f"rules.{g}.{kind}", errors)
        if g == DEFAULT_GRADE:
            for kind in KINDS:  # the default grade always has both kinds
                rules[g].setdefault(kind, _copy(DEFAULTS[kind]))
    note = str(body.get("note") or "").strip()[:300]
    if errors:
        raise Invalid(errors)
    return {
        "name": name or "Travel policy",
        "mode": mode,
        "settings": {"short_haul_km": short or DEFAULT_SHORT_HAUL_KM, "city_tiers": tiers},
        "rules": rules,
        "note": note,
    }
