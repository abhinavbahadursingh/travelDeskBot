"""Holiday and pilgrimage packages: curated, tagged, ready-made planner requests.

A package is NOT a bundled booking. It holds no price and books nothing. "Plan this
trip" sends the package's slug with the traveller's own words to the trip planner
(POST /api/plan {text, package_slug}). The planner reads both, the traveller's words
winning (conversation(), apply_settings()), prices the trip live, lets the traveller
change it by chat or voice, and books each part on its own through lock → cart → checkout. LetsFG refuses a flight and a hotel sold together
within 24 hours (EU package-travel law, clients/letsfg_rest.py), so a package never
tries to bundle them.

Rows live in ops_packages (ops/models.py, migration 0008). Admin create/update is
scripts/seed_packages.py for now: it calls upsert() with packages_seed.SEED.
"""

from __future__ import annotations

import calendar
import re
from datetime import date
from typing import Any

from sqlalchemy import select

from traveldesk.ops import db as ops_db
from traveldesk.ops.models import Package, PackageType

TAG_GROUPS = ("inclusions", "amenities", "meal_plan", "accessibility", "season")
TYPES = tuple(t.value for t in PackageType)

# planner_settings keys. Each fills one field of the planner's reading (plan/understand.py),
# only where the traveller's own words left it open: see apply_settings().
STAY_STYLES = ("any", "budget", "mid", "upscale")
FLIGHT_PREFS = ("best", "cheapest", "nonstop", "fastest")
PACES = ("relaxed", "balanced", "packed")
SETTING_KEYS = ("stay_near", "stay_style", "activities", "pace", "food", "flight_pref", "purpose")

MAX_REQUEST = 400  # planner_request: the package's part of what the planner reads
_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class PackageError(ValueError):
    """Bad package data: `field` names what to fix."""

    def __init__(self, field: str, message: str):
        super().__init__(f"{field}: {message}")
        self.field = field
        self.message = message


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text or "").lower()).strip("-")


# --- what the planner gets ------------------------------------------------------------

# setting → (field of the planner's reading, its fact key, values that mean "not set")
_SETTING_FIELDS = {
    "stay_near": ("stay_near", "stay", ("",)),
    "stay_style": ("stay_style", "stay", ("", "any")),
    "pace": ("pace", "pace", ("",)),
    "food": ("diet", "diet", ("",)),
    "flight_pref": ("flight_pref", "flights", ("",)),
    "purpose": ("purpose", "purpose", ("",)),
}
FALLBACK = "Use it only for what the traveller's own words above leave open; where they differ, the traveller's words win."


def conversation(pkg: dict, text: str) -> list[str]:
    """What the planner reads for a trip started from a package: the traveller's own words
    first, then the package's request, marked as the fallback. The settings are not in it:
    apply_settings() fills them in afterwards, so the model can't let them win."""
    request = pkg["request"].strip().rstrip(".")
    line = f'Package the traveller picked, "{pkg["title"]}": {request}.'
    text = (text or "").strip()
    return [text, f"{line} {FALLBACK}"] if text else [line]


def apply_settings(u: dict, settings: dict | None) -> dict:
    """The planner's reading with the package's settings filled in where the traveller
    didn't set them: a field the traveller said (its fact is `said`) and gave a value keeps
    that value. Activities are added to the traveller's, never replace them."""
    out = dict(u)
    said = {f.get("key") for f in out.get("facts") or [] if isinstance(f, dict) and f.get("said")}
    for key, value in (settings or {}).items():
        if key == "activities":
            have = list(out.get("activities") or [])
            seen = {h.lower() for h in have}
            out["activities"] = have + [a for a in value if a.lower() not in seen]
            continue
        if key not in _SETTING_FIELDS:
            continue
        field, fact, unset = _SETTING_FIELDS[key]
        if fact in said and (out.get(field) or "") not in unset:
            continue  # the traveller said it: theirs wins
        out[field] = value
    return out


def for_planner(slug: str) -> dict:
    """{slug, title, request, settings} of an active package, for POST /api/plan.
    Raises PackageError("package_slug", …) when there is none."""
    for p in _rows():
        if p.slug == slug:
            return {
                "slug": p.slug,
                "title": p.title,
                "request": p.planner_request,
                "settings": dict(p.planner_settings or {}),
            }
    raise PackageError("package_slug", "no such package, or it isn't offered now")


# --- checking data --------------------------------------------------------------------


def _str(data: dict, key: str, limit: int, required: bool = True) -> str:
    v = data.get(key)
    v = "" if v is None else v
    if not isinstance(v, str):
        raise PackageError(key, "must be text")
    v = v.strip()
    if required and not v:
        raise PackageError(key, "is required")
    if len(v) > limit:
        raise PackageError(key, f"is longer than {limit} characters")
    return v


def _words(v: Any, key: str) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not all(isinstance(x, str) and x.strip() for x in v):
        raise PackageError(key, "must be a list of words")
    out: list[str] = []
    for x in v:
        x = x.strip()
        if len(x) > 60:
            raise PackageError(key, f"'{x[:20]}…' is longer than 60 characters")
        if x not in out:
            out.append(x)
    return out


def _date(v: Any, key: str) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise PackageError(key, "must be a date like 2027-05-01") from None


def validate(data: dict) -> dict:
    """Checked, normalised column values for one package. Raises PackageError."""
    if not isinstance(data, dict):
        raise PackageError("package", "must be an object")
    slug = _str(data, "slug", 80)
    if not _SLUG.match(slug):
        raise PackageError("slug", "use lower-case letters, digits and single dashes")
    kind = data.get("type")
    if kind not in TYPES:
        raise PackageError("type", f"must be one of {', '.join(TYPES)}")

    raw_tags = data.get("tags") or {}
    if not isinstance(raw_tags, dict):
        raise PackageError("tags", "must be an object of tag groups")
    unknown = set(raw_tags) - set(TAG_GROUPS)
    if unknown:
        raise PackageError("tags", f"unknown group {sorted(unknown)[0]!r}; use {', '.join(TAG_GROUPS)}")
    tags = {g: _words(raw_tags.get(g), f"tags.{g}") for g in TAG_GROUPS}

    nights = data.get("nights")
    if not isinstance(nights, int) or isinstance(nights, bool) or not 1 <= nights <= 60:
        raise PackageError("nights", "must be a whole number from 1 to 60")

    months = data.get("best_months") or []
    if not isinstance(months, list) or not all(isinstance(m, int) and 1 <= m <= 12 for m in months):
        raise PackageError("best_months", "must be a list of month numbers 1–12")
    months = sorted(set(months))

    opens, closes = (
        _date(data.get("seasonal_open"), "seasonal_open"),
        _date(data.get("seasonal_close"), "seasonal_close"),
    )
    if (opens is None) != (closes is None):
        raise PackageError("seasonal_open", "set both seasonal_open and seasonal_close, or neither")
    if opens and closes and closes < opens:
        raise PackageError("seasonal_close", "must be on or after seasonal_open")

    settings = data.get("planner_settings") or {}
    if not isinstance(settings, dict):
        raise PackageError("planner_settings", "must be an object")
    unknown = set(settings) - set(SETTING_KEYS)
    if unknown:
        raise PackageError(
            "planner_settings", f"unknown key {sorted(unknown)[0]!r}; use {', '.join(SETTING_KEYS)}"
        )
    clean: dict[str, Any] = {}
    for k in ("stay_near", "food", "purpose"):
        if settings.get(k):
            clean[k] = _str(settings, k, 80)
    for k, allowed in (("stay_style", STAY_STYLES), ("flight_pref", FLIGHT_PREFS), ("pace", PACES)):
        if settings.get(k):
            if settings[k] not in allowed:
                raise PackageError(f"planner_settings.{k}", f"must be one of {', '.join(allowed)}")
            clean[k] = settings[k]
    if settings.get("activities"):
        clean["activities"] = _words(settings["activities"], "planner_settings.activities")

    request = _str(data, "planner_request", MAX_REQUEST)

    return {
        "slug": slug,
        "title": _str(data, "title", 200),
        "destination": _str(data, "destination", 120),
        "type": PackageType(kind),
        "tags": tags,
        "nights": nights,
        "best_months": months,
        "seasonal_open": opens,
        "seasonal_close": closes,
        "planner_request": request,
        "planner_settings": clean,
        "summary": _str(data, "summary", 1000, required=False),
        "is_active": bool(data.get("is_active", True)),
    }


# --- create, read, update, delete ---------------------------------------------------------


def upsert(data: dict) -> tuple[str, bool]:
    """Create the package, or update the one with the same slug. (slug, created)."""
    values = validate(data)
    with ops_db.session_scope() as s:
        row = s.scalar(select(Package).where(Package.slug == values["slug"]))
        created = row is None
        if created:
            row = Package(**values)
            s.add(row)
        else:
            for k, v in values.items():
                setattr(row, k, v)
    return values["slug"], created


def delete(slug: str) -> bool:
    with ops_db.session_scope() as s:
        row = s.scalar(select(Package).where(Package.slug == slug))
        if row is None:
            return False
        s.delete(row)
    return True


def _rows(active_only: bool = True) -> list[Package]:
    with ops_db.session_scope() as s:
        q = select(Package).order_by(Package.title)
        if active_only:
            q = q.where(Package.is_active.is_(True))
        return list(s.scalars(q))


# --- seasons --------------------------------------------------------------------------------


def open_on(p: Package, day: date) -> bool:
    if p.seasonal_open is None or p.seasonal_close is None:
        return True
    return p.seasonal_open <= day <= p.seasonal_close


def open_in_month(p: Package, month: int) -> bool:
    """Open for at least part of that month (by month only: the dates are set yearly)."""
    if p.seasonal_open is None or p.seasonal_close is None:
        return True
    return p.seasonal_open.month <= month <= p.seasonal_close.month


def opens_month(p: Package) -> str | None:
    """ "May": the month a seasonal package next opens in."""
    return calendar.month_name[p.seasonal_open.month] if p.seasonal_open else None


def _month_range(months: list[int]) -> str:
    """[10, 11, 12, 1, 2, 3] → "Oct–Mar"; gaps are listed: [1, 3] → "Jan, Mar"."""
    if not months:
        return ""
    ms = sorted(set(months))
    if len(ms) == 12:
        return "All year"
    # Start the run after the biggest gap, so Oct–Mar wraps over the year end.
    gaps = [((ms[(i + 1) % len(ms)] - m) % 12, i) for i, m in enumerate(ms)]
    start = (max(gaps)[1] + 1) % len(ms)
    run = ms[start:] + ms[:start]
    if all((run[i + 1] - run[i]) % 12 == 1 for i in range(len(run) - 1)):
        a, b = calendar.month_abbr[run[0]], calendar.month_abbr[run[-1]]
        return a if a == b else f"{a}–{b}"
    return ", ".join(calendar.month_abbr[m] for m in run)


def public(p: Package, today: date, month: int | None = None) -> dict:
    """The package as the page sees it. No price: the planner prices it live."""
    is_open = open_in_month(p, month) if month else open_on(p, today)
    return {
        "slug": p.slug,
        "title": p.title,
        "destination": p.destination,
        "destinationSlug": slugify(p.destination),
        "type": p.type.value,
        "tags": {g: list((p.tags or {}).get(g) or []) for g in TAG_GROUPS},
        "nights": p.nights,
        "bestMonths": list(p.best_months or []),
        "bestTime": _month_range(list(p.best_months or [])),
        "season": {
            "open": p.seasonal_open.isoformat() if p.seasonal_open else None,
            "close": p.seasonal_close.isoformat() if p.seasonal_close else None,
            "inSeason": is_open,
            "opensIn": None if is_open else opens_month(p),
        },
        "summary": p.summary,
        "plannerRequest": p.planner_request,
        "plannerSettings": dict(p.planner_settings or {}),
    }


def _today() -> date:
    return date.today()


def get(slug: str, today: date | None = None) -> dict | None:
    for p in _rows():
        if p.slug == slug:
            return public(p, today or _today())
    return None


def search(
    *,
    type: str | None = None,  # noqa: A002 — the filter's name on the page
    tags: list[str] | None = None,
    destination: str | None = None,
    month: int | None = None,
    today: date | None = None,
) -> dict:
    """Active packages that match every filter.

    type: holiday | pilgrimage. tags: every one must be on the package (any group).
    destination: matched on the name or its slug. month (1–12): open that month;
    without it, open today. Out-of-season matches go to `upcoming` with "opensIn",
    not to `packages`. Packages whose best months include the month come first.
    `tags` in the answer: every tag in use, by group, for the page's chips.
    """
    today = today or _today()
    if type not in (None, "", *TYPES):
        raise PackageError("type", f"must be one of {', '.join(TYPES)}")
    if month is not None and not 1 <= month <= 12:
        raise PackageError("month", "must be 1–12")
    want = {t.strip().lower() for t in tags or [] if t.strip()}
    dest = slugify(destination or "")
    rows = _rows()

    all_tags: dict[str, list[str]] = {g: [] for g in TAG_GROUPS}
    for p in rows:
        for g in TAG_GROUPS:
            for t in (p.tags or {}).get(g) or []:
                if t not in all_tags[g]:
                    all_tags[g].append(t)

    found, upcoming = [], []
    for p in rows:
        if type and p.type.value != type:
            continue
        if dest and dest not in (slugify(p.destination), p.slug):
            continue
        have = {t.lower() for g in TAG_GROUPS for t in (p.tags or {}).get(g) or []}
        if not want <= have:
            continue
        item = public(p, today, month)
        (found if item["season"]["inSeason"] else upcoming).append(item)

    ref = month or today.month
    found.sort(key=lambda i: (ref not in i["bestMonths"], i["title"]))
    return {"packages": found, "upcoming": upcoming, "tags": {g: sorted(v) for g, v in all_tags.items()}}
