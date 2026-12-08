"""The live policy, who is checked against which rules, and the records kept.

  live()                     the org's live policy version (cached for CACHE_SECONDS: the Slack bot
                             and the web service are separate processes)
  flight(offer, user, …)     evaluate.evaluate_flight with the traveller's grade, or None when
  stay(offer, hotel, user,…) there is no policy or its mode is off
  save(user, body)           a new version (old versions are never changed)
  record(...)                an ops_policy_decisions row, at booking time
  report(start, end)         out-of-policy bookings by person and month

Grades: travellers.json "grade" (default "default"). A grade without rules of its own for a kind
uses the default grade's. Admins: travellers.json "admin": true, or TRAVEL_ADMIN_SLACK_IDS.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import func, select

from traveldesk import config
from traveldesk.booking import trip as trip_dates
from traveldesk.ops import db as ops_db
from traveldesk.policy import evaluate as E
from traveldesk.policy import rules as R
from traveldesk.policy.models import Policy, PolicyDecision, PolicyRule

log = logging.getLogger("traveldesk.policy")

ORG_ID = 1
# Travellers one LetsFG fare covers. Every flight search is made for one adult
# (letsfg_rest.search_flights adults=1, also for "for 3 people"), so an offer's price is
# already per person: it is not divided again by the party size.
FARE_PAX = 1
CACHE_SECONDS = 30.0
_lock = threading.Lock()
_cache: dict[int, tuple[float, dict | None]] = {}


# --- the live policy ------------------------------------------------------------------------


def _snapshot(p: Policy) -> dict:
    rules: dict[str, dict] = {}
    for r in p.rules:
        rules.setdefault(r.grade, {})[r.kind] = r.rules
    return {
        "id": p.id,
        "org_id": p.org_id,
        "name": p.name,
        "version": p.version,
        "mode": p.mode,
        "active": p.active,
        "settings": p.settings or {},
        "rules": rules,
        "note": p.note,
        "created_by": p.created_by,
        "created_at": p.created_at.isoformat(timespec="seconds") if p.created_at else None,
    }


def live(org_id: int = ORG_ID) -> dict | None:
    """The highest active version, or None when no policy was ever saved."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(org_id)
        if hit and now - hit[0] < CACHE_SECONDS:
            return hit[1]
    try:
        with ops_db.session_scope() as s:
            p = s.scalar(
                select(Policy)
                .where(Policy.org_id == org_id, Policy.active.is_(True))
                .order_by(Policy.version.desc())
                .limit(1)
            )
            snap = _snapshot(p) if p else None
    except Exception as e:  # noqa: BLE001 — no policy table yet (migration not run): no badges
        log.warning("travel policy not readable (%s); checks are off", type(e).__name__)
        snap = None
    with _lock:
        _cache[org_id] = (now, snap)
    return snap


def invalidate() -> None:
    with _lock:
        _cache.clear()


def grade_of(user: str | None) -> str:
    g = str((config.TRAVELLERS.get(user or "") or {}).get("grade") or "").strip().lower()
    return g or R.DEFAULT_GRADE


def is_admin(user: str | None) -> bool:
    if not user:
        return False
    return (config.TRAVELLERS.get(user) or {}).get("admin") is True or user in config.TRAVEL_ADMINS


def rules_for(snap: dict, grade: str, kind: str) -> dict:
    own = (snap.get("rules") or {}).get(grade) or {}
    if kind in own:
        return own[kind]
    return ((snap.get("rules") or {}).get(R.DEFAULT_GRADE) or {}).get(kind) or {}


# --- lookups the evaluator is given --------------------------------------------------------

_FX_FAILED: dict[str, float] = {}
_FX_RETRY_SECONDS = 600


def inr_rate(currency: str) -> float | None:
    """INR per 1 unit, from the app's FX source (ECB via Frankfurter, cached per day in
    ops_fx_rates). None when there is no rate: the check says "Can't check: currency"."""
    c = str(currency or "").upper()
    if c == "INR":
        return 1.0
    if not c or time.monotonic() - _FX_FAILED.get(c, -1e9) < _FX_RETRY_SECONDS:
        return None
    try:
        from traveldesk.ops import fx

        rate, _ = fx.inr_rate(c, trip_dates.today())
        return float(rate)
    except Exception as e:  # noqa: BLE001 — no rate is "unknown", never a guess
        log.warning("no INR rate for %s: %s", c, type(e).__name__)
        _FX_FAILED[c] = time.monotonic()
        return None


_AIRPORTS: dict | None = None


def airport(code: str) -> dict | None:
    global _AIRPORTS
    if _AIRPORTS is None:
        try:
            import airportsdata

            _AIRPORTS = airportsdata.load("IATA")
        except Exception:  # noqa: BLE001 — no airport data: distance bands are "unknown"
            _AIRPORTS = {}
    a = _AIRPORTS.get(str(code or "").upper())
    if not a:
        return None
    return {"country": a.get("country"), "lat": a.get("lat"), "lon": a.get("lon"), "tz": a.get("tz")}


def context(snap: dict, user: str | None, kind: str, today: date | None = None) -> E.Context:
    return E.Context(
        rules=rules_for(snap, grade_of(user), kind),
        settings=snap.get("settings") or {},
        today=today or trip_dates.today(),
        fx=inr_rate,
        airport=airport,
        policy_id=snap["id"],
        version=snap["version"],
        mode=snap["mode"],
    )


def _checking() -> dict | None:
    snap = live()
    return snap if snap and snap["mode"] != "off" else None


def flight(offer: dict | None, user: str | None, *, pax: int = 1, price: float | None = None) -> dict | None:
    """The flight checked against the traveller's rules; None when no policy applies."""
    snap = _checking()
    if not snap:
        return None
    return E.evaluate_flight(offer or {}, context(snap, user, "flight"), pax=pax, price=price)


def stay(
    offer: dict | None,
    hotel: dict | None,
    user: str | None,
    *,
    nights: int | None,
    city: str | None = None,
    rooms: int | None = None,
) -> dict | None:
    snap = _checking()
    if not snap:
        return None
    return E.evaluate_stay(
        offer or {}, hotel or {}, context(snap, user, "hotel"), nights=nights, rooms=rooms, city=city
    )


def rate(rate: dict | None, user: str | None, *, nights: int | None, city: str | None = None) -> dict | None:
    """A hotel rate as the planner keeps it ({"hotel", "offer", "rooms"}); `rooms` is missing on
    rates saved before it was kept (the check then assumes 1 room and says so)."""
    if not rate:
        return None
    return stay(rate.get("offer"), rate.get("hotel"), user, nights=nights, city=city, rooms=rate.get("rooms"))


# --- the admin page -------------------------------------------------------------------------


def defaults() -> dict:
    return {
        "name": "Travel policy",
        "mode": R.DEFAULT_MODE,
        "settings": R.default_settings(),
        "rules": R.default_rules(),
        "modes": list(R.MODES),
        "cabins": list(R.CABINS),
        "bands": list(R.BANDS),
        "tiers": list(R.TIERS),
    }


def save(user: str, body: dict, org_id: int = ORG_ID) -> dict:
    """Add the next version; the old ones stay as they were. Raises rules.Invalid."""
    clean = R.clean(body)
    with ops_db.session_scope() as s:
        latest = s.scalar(select(func.max(Policy.version)).where(Policy.org_id == org_id)) or 0
        p = Policy(
            org_id=org_id,
            name=clean["name"],
            version=latest + 1,
            mode=clean["mode"],
            active=True,
            settings=clean["settings"],
            note=clean["note"],
            created_by=user,
        )
        p.rules = [
            PolicyRule(grade=g, kind=k, rules=r)
            for g, kinds in clean["rules"].items()
            for k, r in kinds.items()
        ]
        s.add(p)
        s.flush()
        snap = _snapshot(p)
    invalidate()
    log.info("travel policy v%s saved by %s (mode %s)", snap["version"], user, snap["mode"])
    return snap


def versions(org_id: int = ORG_ID) -> list[dict]:
    with ops_db.session_scope() as s:
        rows = s.scalars(select(Policy).where(Policy.org_id == org_id).order_by(Policy.version.desc()))
        live_id = (live(org_id) or {}).get("id")
        return [
            {
                "id": p.id,
                "version": p.version,
                "name": p.name,
                "mode": p.mode,
                "note": p.note,
                "created_by": p.created_by,
                "created_at": p.created_at.isoformat(timespec="seconds") if p.created_at else None,
                "live": p.id == live_id,
            }
            for p in rows
        ]


def version(policy_id: int, org_id: int = ORG_ID) -> dict | None:
    with ops_db.session_scope() as s:
        p = s.get(Policy, policy_id)
        return _snapshot(p) if p and p.org_id == org_id else None


# --- decisions and the report --------------------------------------------------------------


def record(
    *,
    ref_type: str,
    ref_id: str | int,
    kind: str,
    user: str,
    evaluation: dict | None,
    reason: str | None = None,
    summary: str = "",
) -> int | None:
    """One row per booking checked. Nothing is recorded when no policy applied."""
    if not evaluation:
        return None
    try:
        with ops_db.session_scope() as s:
            d = PolicyDecision(
                ref_type=ref_type,
                ref_id=str(ref_id),
                kind=kind,
                user_id=user,
                grade=grade_of(user),
                policy_id=evaluation.get("policy_id"),
                version=evaluation.get("version"),
                mode=evaluation.get("mode") or "",
                status=evaluation["status"],
                violations=evaluation.get("violations") or [],
                unchecked=evaluation.get("unchecked") or [],
                reason=(reason or "").strip() or None,
                excess_inr=int(evaluation.get("excess_inr") or 0),
                summary=str(summary or "")[:300],
            )
            s.add(d)
            s.flush()
            return d.id
    except Exception:  # noqa: BLE001 — the booking goes on; the gap is logged for ops
        log.exception("could not record the policy decision for %s %s", ref_type, ref_id)
        return None


def decisions(ref_type: str, ref_id: str | int) -> list[dict]:
    with ops_db.session_scope() as s:
        rows = s.scalars(
            select(PolicyDecision)
            .where(PolicyDecision.ref_type == ref_type, PolicyDecision.ref_id == str(ref_id))
            .order_by(PolicyDecision.id)
        )
        return [_decision_view(d) for d in rows]


def _decision_view(d: PolicyDecision) -> dict:
    return {
        "id": d.id,
        "ref_type": d.ref_type,
        "ref_id": d.ref_id,
        "kind": d.kind,
        "user": d.user_id,
        "grade": d.grade,
        "policy_id": d.policy_id,
        "version": d.version,
        "mode": d.mode,
        "status": d.status,
        "violations": d.violations or [],
        "unchecked": d.unchecked or [],
        "reason": d.reason,
        "excess_inr": d.excess_inr,
        "summary": d.summary,
        "created_at": d.created_at.isoformat(timespec="seconds") if d.created_at else None,
    }


def _month_start(month: str | None, default: date) -> date:
    if not month:
        return default
    y, m = (int(x) for x in str(month)[:7].split("-"))
    return date(y, m, 1)


def report(start: str | None = None, end: str | None = None) -> dict:
    """Out-of-policy and can't-check bookings from month `start` to month `end` (YYYY-MM, both
    included), grouped by person and month: `count` / `excess_inr` are the out-of-policy ones,
    `unchecked_count` the ones some rule couldn't be checked for. `bookings` lists both, each
    with its status, reasons and the rules left unchecked."""
    today = trip_dates.today()
    first = _month_start(start, date(today.year, 1, 1))
    last = _month_start(end, date(today.year, today.month, 1))
    stop = date(last.year + (last.month == 12), last.month % 12 + 1, 1)
    lo = datetime(first.year, first.month, 1, tzinfo=UTC)
    hi = datetime(stop.year, stop.month, 1, tzinfo=UTC)
    with ops_db.session_scope() as s:
        rows = list(
            s.scalars(
                select(PolicyDecision)
                .where(
                    PolicyDecision.status.in_(("out", "unknown")),
                    PolicyDecision.created_at >= lo,
                    PolicyDecision.created_at < hi,
                )
                .order_by(PolicyDecision.created_at)
            )
        )
        items = [_decision_view(d) for d in rows]
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for d in items:
        month = (d["created_at"] or "")[:7]
        g = groups.setdefault(
            (d["user"], month),
            {
                "user": d["user"],
                "name": _name(d["user"]),
                "month": month,
                "count": 0,
                "unchecked_count": 0,
                "excess_inr": 0,
                "bookings": [],
            },
        )
        if d["status"] == "out":
            g["count"] += 1
            g["excess_inr"] += d["excess_inr"] or 0
        else:
            g["unchecked_count"] += 1
        g["bookings"].append(d)
    out = sorted(groups.values(), key=lambda g: (g["month"], g["name"].lower()))
    return {
        "from": first.isoformat()[:7],
        "to": last.isoformat()[:7],
        "rows": out,
        "total_count": sum(g["count"] for g in out),
        "total_unchecked": sum(g["unchecked_count"] for g in out),
        "total_excess_inr": sum(g["excess_inr"] for g in out),
    }


def _name(user: str) -> str:
    p = config.TRAVELLERS.get(user) or {}
    n = f"{p.get('given_name') or ''} {p.get('family_name') or ''}".strip()
    return n or user
