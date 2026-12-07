"""Rigorous test of the local model against ground truth, repeat runs and Sonnet/Haiku.

    python scripts/compare_local_vs_sonnet.py                    # local only: no API cost
    python scripts/compare_local_vs_sonnet.py --call-anthropic   # also Anthropic: spends tokens
    python scripts/compare_local_vs_sonnet.py --report run1.json # save every result to diff later

What it checks (extract):
  gold          requests with known-correct fields (dates computed from today, so they stay valid)
  must_fallback requests that SHOULD be rejected (no route, impossible date, past date...)
  logged        real requests from your DB (no ground truth; only stability and agreement)
  Headline number: SILENT WRONG = the local answer was accepted but is wrong. Fallbacks are safe
  (they cost one Haiku call); silent wrong answers are what hurt a traveller.

What it checks (pick), mostly with no API cost:
  stability     the same input N times (--repeats) must give the same offer
  order         shuffled offer lists (--shuffles) must give the same offer
  time window   if the request says morning/evening/... and any offer fits, the pick must fit
  price rank    where the pick sits by price (1 = cheapest), for you to eyeball
  reference     reference_pick() = agents/booking_rule.py, BOOKING_RULE in Python: how often the
                local model (and, with --call-anthropic, Sonnet) picks what the rule picks, on the
                cases the rule decides itself
  agreement     with --call-anthropic: same offer as Sonnet (asked without the rule in front)

Other: latency p50/p95, per-field mismatch counts, JSON report, and a PASS/FAIL gate with a
non-zero exit code so you can enable the local model only when it passes.

Assumes the machine's local date is the app's "today" (gold dates are computed from it).
Needs the local server running (LOCAL_LLM_BASE_URL) and the project's .env.
"""

from __future__ import annotations

import argparse
import collections
import json
import random
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from traveldesk import config  # noqa: E402
from traveldesk.agents import booking_rule  # noqa: E402
from traveldesk.agents import claude_agent as agent  # noqa: E402
from traveldesk.storage import db  # noqa: E402

EXTRACT_FIELDS = (
    "origin",
    "destination",
    "date_from",
    "return_from",
    "trip_type",
    "return_time_pref",
    "passengers",
    "flex_days",
)
PICK_FIXTURES = ROOT / "tests" / "fixtures" / "plan" / "flights"

# Time-of-day windows (hour of departure). Assumption: edit to match your BOOKING_RULE.
WINDOWS = {"morning": (5, 12), "afternoon": (12, 17), "evening": (17, 22), "night": (22, 5)}

# --------------------------------------------------------------------------------------
# Ground truth for extract. Dates are computed from today so the cases never go stale.
# --------------------------------------------------------------------------------------
TODAY = date.today()


def days(n: int) -> date:
    return TODAY + timedelta(days=n)


def dm(day: int, month: int, year: int | None = None) -> date:
    """Next occurrence of day/month on or after today (or the given year)."""
    if year:
        return date(year, month, day)
    d = date(TODAY.year, month, day)
    return d if d >= TODAY else date(TODAY.year + 1, month, day)


def upcoming(weekday: int, include_today: bool = False) -> date:
    """Next given weekday (Mon=0). Today only counts if include_today."""
    delta = (weekday - TODAY.weekday()) % 7
    if delta == 0 and not include_today:
        delta = 7
    return TODAY + timedelta(days=delta)


def ok(*vals) -> set[str]:
    """A set of acceptable values (ambiguous requests have more than one right answer)."""
    return {str(v) for v in vals}


MON, TUE, FRI, SAT = 0, 1, 4, 5
ONE_WAY = dict(trip_type="one_way", return_from=None, passengers=1, flex_days=0)

GOLD: list[tuple[str, dict]] = [
    ("DEL to BOM 18 Dec", dict(origin="DEL", destination="BOM", date_from=dm(18, 12), **ONE_WAY)),
    ("DEL to BOM 18 Dec DEL to BOM 18 Dec", dict(origin="DEL", destination="BOM", date_from=dm(18, 12))),
    ("delhi to mumbai 18 dec", dict(origin="DEL", destination="BOM", date_from=dm(18, 12), **ONE_WAY)),
    ("DEL TO BOM 18 DEC", dict(origin="DEL", destination="BOM", date_from=dm(18, 12), **ONE_WAY)),
    ("delhi to london 30 dec", dict(origin="DEL", destination=ok("LHR", "LON"), date_from=dm(30, 12))),
    ("DEL to BOM 5 Jan 2027", dict(origin="DEL", destination="BOM", date_from=date(2027, 1, 5))),
    (
        "two tickets DEL to BOM 18 Dec",
        dict(origin="DEL", destination="BOM", date_from=dm(18, 12), passengers=2),
    ),
    ("DEL to BOM 18 Dec 4 pax", dict(origin="DEL", destination="BOM", date_from=dm(18, 12), passengers=4)),
    (
        "Mumbai to Chennai 24 Dec, flexible by 1 day, 3 tickets",
        dict(origin="BOM", destination="MAA", date_from=dm(24, 12), passengers=3, flex_days=1),
    ),
    (
        "DEL to BOM 20 Dec plus minus 2 days",
        dict(origin="DEL", destination="BOM", date_from=dm(20, 12), flex_days=2),
    ),
    (
        "DEL to BOM 18 Dec, back 21 Dec evening",
        dict(
            origin="DEL",
            destination="BOM",
            date_from=dm(18, 12),
            return_from=dm(21, 12),
            trip_type="round_trip",
            return_time_pref="evening",
        ),
    ),
    (
        "round trip delhi to goa 20 dec to 27 dec",
        dict(
            origin="DEL",
            destination="GOI",
            date_from=dm(20, 12),
            return_from=dm(27, 12),
            trip_type="round_trip",
        ),
    ),
    (
        "DEL to BLR 22 Dec, back in 3 days",
        dict(
            origin="DEL",
            destination="BLR",
            date_from=dm(22, 12),
            return_from=dm(22, 12) + timedelta(days=3),
            trip_type="round_trip",
        ),
    ),
    (
        "delhi se mumbai 19 dec ko jana hai aur 23 ko wapas, dates 2 din aage peeche chalega",
        dict(
            origin="DEL",
            destination="BOM",
            date_from=dm(19, 12),
            return_from=dm(23, 12),
            trip_type="round_trip",
            flex_days=2,
        ),
    ),
    (
        "Bangalore to Delhi next monday, return friday morning",
        dict(
            origin="BLR",
            destination="DEL",
            date_from=ok(upcoming(MON), upcoming(MON) + timedelta(days=7)),
            return_from=ok(upcoming(FRI), upcoming(FRI) + timedelta(days=7)),
            trip_type="round_trip",
            return_time_pref="morning",
        ),
    ),
    # Relative dates. "next <weekday>" is ambiguous (this coming one or the one after), so both pass;
    # a bare weekday must be the coming one; the same weekday as today may mean today or +7.
    (
        "del to bom next monday",
        dict(origin="DEL", destination="BOM", date_from=ok(upcoming(MON), upcoming(MON) + timedelta(days=7))),
    ),
    (
        "AMD to BLR next monday",
        dict(origin="AMD", destination="BLR", date_from=ok(upcoming(MON), upcoming(MON) + timedelta(days=7))),
    ),
    (
        "ghaziabad to chennai next monday",
        dict(origin="DEL", destination="MAA", date_from=ok(upcoming(MON), upcoming(MON) + timedelta(days=7))),
    ),
    (
        "delhi to goa next tuesday",
        dict(origin="DEL", destination="GOI", date_from=ok(upcoming(TUE), upcoming(TUE) + timedelta(days=7))),
    ),
    ("DEL to BOM friday evening", dict(origin="DEL", destination="BOM", date_from=upcoming(FRI))),
    (
        "DEL to BOM saturday evening",
        dict(origin="DEL", destination="BOM", date_from=ok(upcoming(SAT, True), upcoming(SAT))),
    ),
    (
        "DEL to BOM next monday 2 tickets",
        dict(
            origin="DEL",
            destination="BOM",
            date_from=ok(upcoming(MON), upcoming(MON) + timedelta(days=7)),
            passengers=2,
        ),
    ),
    ("DEL to BOM today", dict(origin="DEL", destination="BOM", date_from=TODAY)),
    ("DEL to BOM tomorrow", dict(origin="DEL", destination="BOM", date_from=days(1))),
    ("DEL to BOM day after tomorrow", dict(origin="DEL", destination="BOM", date_from=days(2))),
    ("मुझे दिल्ली से मुंबई जाना ह कल दोपहर", dict(origin="DEL", destination="BOM", date_from=days(1))),
    ("mujhe delhi se mumbai jana h kl dophar", dict(origin="DEL", destination="BOM", date_from=days(1))),
]

# Requests the local model must NOT answer (it should fall back so Haiku asks the traveller).
MUST_FALLBACK = [
    "delhi benglore",  # no date
    "hello",
    "book me a flight",
    "DEL to DEL 18 Dec",
    "DEL to BOM 31 Feb",
    "DEL to BOM yesterday",
    "DEL to Atlantis 18 Dec",
    "18 Dec",
]


# --------------------------------------------------------------------------------------
# Pick: exact reference = BOOKING_RULE in Python (agents/booking_rule.py).
# --------------------------------------------------------------------------------------
def reference_pick(request: str, offers: list[dict]) -> str | None:
    """The offer id booking_rule picks, or None where it leaves the pick to a model."""
    return booking_rule.pick_offer(request, offers).offer_id


def sonnet_pick(request: str, offers: list[dict]) -> dict:
    """_choose_one as before the rule: the rule steps aside so Sonnet itself answers."""
    real = booking_rule.pick_offer
    booking_rule.pick_offer = lambda *_a, **_k: booking_rule.RulePick(None, "uncertain: compare script")
    try:
        return agent._choose_one(request, offers, None)
    finally:
        booking_rule.pick_offer = real


# --------------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------------
@dataclass
class XCase:
    request: str
    kind: str  # gold | must_fallback | logged
    exp: dict | None = None


@dataclass
class PCase:
    request: str
    offers: list[dict]


def logged_requests(limit: int) -> list[str]:
    """Distinct request texts from traveldesk.db, newest first (read-only)."""
    path = Path(config.DATABASE_PATH)
    if not path.exists():
        return []
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        texts = [
            r[0]
            for r in con.execute(
                "SELECT b.request FROM bookings b JOIN ai_usage u ON u.booking_id = b.id "
                "WHERE u.task_kind = 'extract' AND COALESCE(b.request, '') != '' ORDER BY b.id DESC"
            )
        ]
        try:
            texts += [
                r[0]
                for r in con.execute(
                    "SELECT query_text FROM request_timings WHERE COALESCE(query_text, '') != '' "
                    "ORDER BY id DESC"
                )
            ]
        except sqlite3.OperationalError:
            pass
    finally:
        con.close()
    return list(dict.fromkeys(t.strip() for t in texts))[:limit]


def _raw_offer(o: dict, origin: str, dest: str) -> dict:
    """A saved offer summary (fixtures) in the raw LetsFG shape _compact_offer reads."""
    dep = datetime.fromisoformat(o["depart_at"])
    arr = None
    if o.get("arrive_time"):
        arr = datetime.combine(dep.date(), datetime.strptime(o["arrive_time"], "%H:%M").time())
        if arr <= dep:
            arr += timedelta(days=1)
    stops = [origin, *(o.get("via") or []), dest]
    segs = [
        {
            "origin": a,
            "destination": b,
            "airline": o.get("airline"),
            "airline_name": o.get("airline_name"),
            "departure": dep.isoformat() if i == 0 else "",
            "arrival": arr.isoformat() if arr and i == len(stops) - 2 else "",
        }
        for i, (a, b) in enumerate(zip(stops, stops[1:], strict=False))
    ]
    return {
        "id": o["offer_id"],
        "price": o.get("price"),
        "currency": o.get("currency"),
        "outbound": {
            "segments": segs,
            "total_duration_seconds": (arr - dep).total_seconds() if arr else None,
        },
    }


def fixture_picks() -> list[PCase]:
    cases = []
    for f in sorted(PICK_FIXTURES.glob("*.json")):
        origin, _, dest = f.stem.partition("-")
        saved = json.loads(f.read_text()).get("offers") or []
        if len(saved) < 2:
            continue
        offers = [_raw_offer(o, origin, dest) for o in saved]
        day = collections.Counter(o["depart_at"][:10] for o in saved).most_common(1)[0][0]
        base = f"{origin} to {dest} on {datetime.fromisoformat(day):%d %b %Y}"
        cases += [PCase(f"{base}{extra}", offers) for extra in ("", " morning", " afternoon", " evening")]
    return cases


def dep_hour(offer: dict) -> int | None:
    try:
        return datetime.fromisoformat(offer["outbound"]["segments"][0]["departure"]).hour
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def in_window(hour: int, name: str) -> bool:
    lo, hi = WINDOWS[name]
    return lo <= hour < hi if lo < hi else (hour >= lo or hour < hi)


def wanted_window(request: str) -> str | None:
    low = request.lower()
    return next((w for w in WINDOWS if w in low), None)


def price_rank(offers: list[dict], offer_id: str) -> int | None:
    try:
        prices = sorted(float(o["price"]) for o in offers)
        chosen = next(float(o["price"]) for o in offers if str(o.get("id")) == offer_id)
    except (KeyError, TypeError, ValueError, StopIteration):
        return None
    return prices.index(chosen) + 1


def local_extract(request: str) -> tuple[dict | None, str | None]:
    return _local("extract", agent._local_route_call(request))


def local_pick(request: str, offers: list[dict]) -> tuple[dict | None, str | None]:
    return _local("pick", agent._local_pick_call(request, offers, ""))


_reasons: list[str] = []


def _local(task: str, call) -> tuple[dict | None, str | None]:
    _reasons.clear()
    out = agent._try_local(task, None, call)
    return out, (None if out is not None else (_reasons[-1] if _reasons else "unknown"))


def timed(fn, *a):
    t0 = time.perf_counter()
    out = fn(*a)
    return out, time.perf_counter() - t0


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def sig(loc: dict | None):
    return None if loc is None else tuple(str(loc.get(k)) for k in EXTRACT_FIELDS)


def accepted(value) -> set[str]:
    return value if isinstance(value, set) else {str(value)}


def field_mismatches(loc: dict, exp: dict) -> list[tuple[str, str, str]]:
    return [
        (k, str(loc.get(k)), "|".join(sorted(accepted(v))))
        for k, v in exp.items()
        if str(loc.get(k)) not in accepted(v)
    ]


# --------------------------------------------------------------------------------------
# Extract run
# --------------------------------------------------------------------------------------
def run_extract(cases: list[XCase], args) -> dict:
    print(f"\n--- extract: {len(cases)} cases, {args.repeats} repeat(s) each")
    s = {
        "n": len(cases),
        "used": 0,
        "correct": 0,
        "silent_wrong": 0,
        "safe_fallback": 0,
        "unstable": 0,
        "reasons": collections.Counter(),
        "fields": collections.Counter(),
        "agree": 0,
        "compared": 0,
        "ant_correct": 0,
        "ant_checked": 0,
        "latency": [],
        "rows": [],
        "failures": [],
    }
    for c in cases:
        runs = []
        for _ in range(args.repeats):
            (loc, reason), dt = timed(local_extract, c.request)
            s["latency"].append(dt)
            runs.append((loc, reason))
        loc, reason = runs[0]
        stable = len({sig(r[0]) for r in runs}) == 1
        s["unstable"] += not stable

        mism: list = []
        if loc is None:
            verdict = "fallback"
            s["safe_fallback"] += 1
            s["reasons"][reason] += 1
        else:
            s["used"] += 1
            if c.kind == "must_fallback":
                verdict = "WRONG"
                mism = [("(should have fallen back)", sig(loc), "fallback")]
            elif c.kind == "gold":
                mism = field_mismatches(loc, c.exp)
                verdict = "ok" if not mism else "WRONG"
            else:
                verdict = "unchecked"
            if verdict == "ok":
                s["correct"] += 1
            elif verdict == "WRONG":
                s["silent_wrong"] += 1
                for m in mism:
                    s["fields"][m[0]] += 1
                s["failures"].append((c.request, loc, mism))

        shown = " ".join(f"{k}={loc.get(k)}" for k in EXTRACT_FIELDS) if loc else f"fallback ({reason})"
        line = f"[{verdict}]{'' if stable else ' [UNSTABLE]'} {c.request}\n   local: {shown}"
        for field, got, want in mism:
            line += f"\n   !! {field}: got {got}, expected {want}"

        row = {
            "request": c.request,
            "kind": c.kind,
            "verdict": verdict,
            "stable": stable,
            "local": loc,
            "reason": reason,
            "mismatches": mism,
        }
        if args.call_anthropic:
            ant = agent._extract_route(c.request, args.extract_model, None)
            ant_ok = ant.get("status") == "ok"
            line += "\n   anthropic: " + " ".join(f"{k}={ant.get(k)}" for k in EXTRACT_FIELDS)
            if c.kind == "gold":
                s["ant_checked"] += 1
                good = ant_ok and not field_mismatches(ant, c.exp)
                s["ant_correct"] += good
                line += "   (matches ground truth)" if good else "   (WRONG vs ground truth)"
            elif c.kind == "must_fallback":
                s["ant_checked"] += 1
                s["ant_correct"] += not ant_ok
            if loc is not None:
                s["compared"] += 1
                same = ant_ok and all(str(loc.get(k)) == str(ant.get(k)) for k in EXTRACT_FIELDS)
                s["agree"] += same
                line += "   AGREE" if same else "   DIFFER"
            row["anthropic"] = {k: ant.get(k) for k in (*EXTRACT_FIELDS, "status")}
        print(line)
        s["rows"].append(row)
    return s


# --------------------------------------------------------------------------------------
# Pick run
# --------------------------------------------------------------------------------------
def run_pick(cases: list[PCase], args) -> dict:
    print(f"\n--- pick: {len(cases)} cases, {args.repeats} repeat(s), {args.shuffles} shuffle(s) each")
    rng = random.Random(args.seed)
    s = {
        "n": len(cases),
        "used": 0,
        "reasons": collections.Counter(),
        "unstable": 0,
        "order_unstable": 0,
        "window_violations": 0,
        "ranks": collections.Counter(),
        "ref_checked": 0,
        "ref_correct": 0,
        "rule_decided": 0,
        "rule_reasons": collections.Counter(),
        "ant_ref_checked": 0,
        "ant_ref_correct": 0,
        "agree": 0,
        "compared": 0,
        "latency": [],
        "rows": [],
        "failures": [],
    }
    for c in cases:
        rule = booking_rule.pick_offer(c.request, c.offers)
        if rule.offer_id:
            s["rule_decided"] += 1
        else:
            s["rule_reasons"][rule.reason] += 1
        runs = []
        for _ in range(args.repeats):
            (loc, reason), dt = timed(local_pick, c.request, c.offers)
            s["latency"].append(dt)
            runs.append((loc, reason))
        loc, reason = runs[0]
        oid = str(loc.get("offer_id")) if loc else None
        stable = len({str(r[0].get("offer_id")) if r[0] else None for r in runs}) == 1
        s["unstable"] += not stable

        notes = []
        if not stable:
            notes.append("UNSTABLE across repeats")
        if loc is None:
            s["reasons"][reason] += 1
        else:
            s["used"] += 1
            # Order invariance: same offers, different order, same pick.
            perms = [list(reversed(c.offers))]
            for _ in range(max(0, args.shuffles - 1)):
                p = list(c.offers)
                rng.shuffle(p)
                perms.append(p)
            for p in perms[: args.shuffles]:
                (loc2, _r2), dt = timed(local_pick, c.request, p)
                s["latency"].append(dt)
                if loc2 is not None and str(loc2.get("offer_id")) != oid:
                    notes.append(f"ORDER-SENSITIVE (reordered -> {loc2.get('offer_id')})")
                    s["order_unstable"] += 1
                    break
            # Time-of-day window.
            want = wanted_window(c.request)
            if want:
                fits = [o for o in c.offers if (h := dep_hour(o)) is not None and in_window(h, want)]
                chosen = next((o for o in c.offers if str(o.get("id")) == oid), None)
                h = dep_hour(chosen) if chosen else None
                if fits and h is not None and not in_window(h, want):
                    notes.append(
                        f"WINDOW VIOLATION: asked {want}, pick departs {h:02d}h, {len(fits)} offer(s) fit"
                    )
                    s["window_violations"] += 1
            rank = price_rank(c.offers, oid)
            if rank:
                s["ranks"][rank] += 1
                notes.append(f"price rank {rank}/{len(c.offers)}")
            ref = reference_pick(c.request, c.offers)
            if ref is not None:
                s["ref_checked"] += 1
                right = oid == str(ref)
                s["ref_correct"] += right
                notes.append("matches reference" if right else f"WRONG vs reference ({ref})")

        flagged = any(
            n.isupper() or "UNSTABLE" in n or "VIOLATION" in n or "SENSITIVE" in n or "WRONG" in n
            for n in notes
        )
        if flagged:
            s["failures"].append((c.request, oid, notes))
        shown = oid if loc else f"fallback ({reason})"
        line = f"[{'CHECK' if flagged else 'ok'}] {c.request} ({len(c.offers)} offers)\n   rule: {rule.offer_id or rule.reason}\n   local: {shown}"
        if notes:
            line += "\n   " + "; ".join(notes)
        row = {"request": c.request, "offers": len(c.offers), "rule": rule.offer_id or rule.reason,
               "local": oid, "reason": reason, "notes": notes}  # fmt: skip
        if args.call_anthropic:
            ant = sonnet_pick(c.request, c.offers)
            aid = (
                str((ant.get("choice") or {}).get("offer_id"))
                if ant.get("status") == "picked"
                else ant.get("status")
            )
            line += f"\n   anthropic: {aid}"
            if rule.offer_id:
                s["ant_ref_checked"] += 1
                s["ant_ref_correct"] += aid == rule.offer_id
                line += "   (= rule)" if aid == rule.offer_id else f"   (RULE PICKS {rule.offer_id})"
            if loc is not None:
                s["compared"] += 1
                same = ant.get("status") == "picked" and oid == aid
                s["agree"] += same
                line += "   AGREE" if same else "   DIFFER"
            row["anthropic"] = aid
        print(line)
        s["rows"].append(row)
    return s


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "--call-anthropic", action="store_true", help="also run the Anthropic path (costs tokens)"
    )
    ap.add_argument(
        "--fixtures",
        type=Path,
        help='extra cases, JSON: {"extract": ["request"], "pick": [{"request": "...", "offers": [...]}]}',
    )
    ap.add_argument("--limit", type=int, default=30, help="most logged extract requests to replay")
    ap.add_argument("--tasks", default="extract,pick")
    ap.add_argument("--extract-model", default=config.CLAUDE_HAIKU_MODEL)
    ap.add_argument("--repeats", type=int, default=3, help="local runs per case, to catch instability")
    ap.add_argument("--shuffles", type=int, default=2, help="reordered offer lists per pick case")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--report", type=Path, help="write all results to this JSON file")
    ap.add_argument(
        "--max-silent-wrong", type=int, default=0, help="gate: accepted-but-wrong extract answers allowed"
    )
    ap.add_argument(
        "--max-pick-violations",
        type=int,
        default=0,
        help="gate: window violations + order-sensitive picks allowed",
    )
    ap.add_argument(
        "--min-agreement",
        type=float,
        default=0.95,
        help="gate with --call-anthropic: agreement with Anthropic",
    )
    args = ap.parse_args()

    # Replays write nothing to ai_usage; the reason of each local fallback is kept here.
    spent = {"usd": 0.0}

    def record(**row):
        if row.get("fallback_reason"):
            _reasons.append(row["fallback_reason"])
        spent["usd"] += db.estimate_cost_usd(
            row["model"], row.get("input_tokens", 0), row.get("output_tokens", 0)
        )
        return 0

    db.record_ai_usage = record

    extract_cases = (
        [XCase(q, "gold", exp) for q, exp in GOLD]
        + [XCase(q, "must_fallback") for q in MUST_FALLBACK]
        + [XCase(q, "logged") for q in logged_requests(args.limit)]
    )
    pick_cases = fixture_picks()
    if args.fixtures:
        extra = json.loads(args.fixtures.read_text())
        extract_cases += [XCase(q, "logged") for q in extra.get("extract") or []]
        pick_cases += [PCase(p["request"], p["offers"]) for p in extra.get("pick") or []]
    tasks = {t.strip() for t in args.tasks.split(",")}

    print(f"local model {config.LOCAL_LLM_MODEL} at {config.LOCAL_LLM_BASE_URL}   today={TODAY} ({TODAY:%a})")
    n_ant = len(extract_cases) * ("extract" in tasks) + len(pick_cases) * ("pick" in tasks)
    if args.call_anthropic:
        print(f"--call-anthropic: making {n_ant} Anthropic calls.")
    else:
        print(f"Local only. --call-anthropic would make {n_ant} Anthropic calls to compare against.")

    config.LOCAL_LLM_ENABLED = False  # the Anthropic side below is today's path, with no local step
    stats = {}
    if "extract" in tasks:
        stats["extract"] = run_extract(extract_cases, args)
    if "pick" in tasks:
        stats["pick"] = run_pick(pick_cases, args)

    # ---------------- summary ----------------
    print("\n=== summary ===")
    gate: list[str] = []
    x = stats.get("extract")
    if x:
        gold_n = sum(c.kind in ("gold", "must_fallback") for c in extract_cases)
        print(
            f"extract  cases={x['n']} (ground truth: {gold_n})  local used={x['used']}  fallback={x['safe_fallback']} "
            f"{dict(x['reasons'])}\n"
            f"         correct={x['correct']}  SILENT WRONG={x['silent_wrong']}  unstable across repeats={x['unstable']}"
        )
        if x["fields"]:
            print(f"         wrong fields: {dict(x['fields'])}")
        if args.call_anthropic:
            if x["ant_checked"]:
                print(f"         anthropic vs ground truth: {x['ant_correct']}/{x['ant_checked']} correct")
            if x["compared"]:
                print(
                    f"         agreement with anthropic: {x['agree']}/{x['compared']} = {x['agree'] / x['compared']:.0%}"
                )
        if x["silent_wrong"] > args.max_silent_wrong:
            gate.append(f"extract: {x['silent_wrong']} silent wrong answers (max {args.max_silent_wrong})")
        if args.call_anthropic and x["compared"] and x["agree"] / x["compared"] < args.min_agreement:
            gate.append(f"extract: agreement {x['agree'] / x['compared']:.0%} < {args.min_agreement:.0%}")
    p = stats.get("pick")
    if p:
        print(
            f"pick     cases={p['n']}  local used={p['used']}  fallback={p['n'] - p['used']} {dict(p['reasons'])}\n"
            f"         unstable across repeats={p['unstable']}  order-sensitive={p['order_unstable']}  "
            f"window violations={p['window_violations']}  price rank counts={dict(sorted(p['ranks'].items()))}"
        )
        print(
            f"         BOOKING_RULE in Python decides {p['rule_decided']}/{p['n']}; leaves to a model: {dict(p['rule_reasons'])}"
        )
        if p["ref_checked"]:
            print(
                f"         local agrees with the rule: {p['ref_correct']}/{p['ref_checked']} = {p['ref_correct'] / p['ref_checked']:.0%}"
            )
        if p["ant_ref_checked"]:
            print(
                f"         Sonnet agrees with the rule: {p['ant_ref_correct']}/{p['ant_ref_checked']} = {p['ant_ref_correct'] / p['ant_ref_checked']:.0%}"
            )
        if args.call_anthropic and p["compared"]:
            print(
                f"         agreement with Sonnet: {p['agree']}/{p['compared']} = {p['agree'] / p['compared']:.0%}"
            )
        bad = p["window_violations"] + p["order_unstable"] + p["unstable"]
        if bad > args.max_pick_violations:
            gate.append(f"pick: {bad} violations/instabilities (max {args.max_pick_violations})")
        if p["ref_checked"] and p["ref_correct"] < p["ref_checked"]:
            gate.append(f"pick: {p['ref_checked'] - p['ref_correct']} wrong vs reference")
        if args.call_anthropic and p["compared"] and p["agree"] / p["compared"] < args.min_agreement:
            gate.append(f"pick: agreement {p['agree'] / p['compared']:.0%} < {args.min_agreement:.0%}")
    for name, s in stats.items():
        lat = s["latency"]
        print(
            f"latency  {name}: p50={pct(lat, 50):.2f}s  p95={pct(lat, 95):.2f}s  max={max(lat, default=0):.2f}s  ({len(lat)} local calls)"
        )
    if args.call_anthropic:
        print(f"Anthropic cost of this run (estimate): ${spent['usd']:.4f}")

    # ---------------- failures, repeated for scanning ----------------
    if x and x["failures"]:
        print("\n=== extract: silent wrong answers ===")
        for req, _loc, mism in x["failures"]:
            print(f"- {req}\n    " + "; ".join(f"{f}: got {g}, expected {w}" for f, g, w in mism))
    if p and p["failures"]:
        print("\n=== pick: cases to review ===")
        for req, oid, notes in p["failures"]:
            print(f"- {req} -> {oid}\n    " + "; ".join(notes))

    print("\n=== gate ===")
    if gate:
        print("FAIL: do not enable the local model for these tasks yet")
        for g in gate:
            print(f"  - {g}")
    else:
        agreement = (
            f", agreement >= {args.min_agreement:.0%}"
            if args.call_anthropic
            else "; Anthropic agreement NOT checked"
        )
        print(
            f"PASS (thresholds: silent wrong <= {args.max_silent_wrong}, "
            f"pick issues <= {args.max_pick_violations}{agreement})"
        )

    if args.report:
        slim = {k: {kk: vv for kk, vv in v.items() if kk not in ("latency",)} for k, v in stats.items()}
        args.report.write_text(
            json.dumps({"today": str(TODAY), "gate_failures": gate, "results": slim}, indent=2, default=str)
        )
        print(f"report written to {args.report}")
    return 1 if gate else 0


if __name__ == "__main__":
    raise SystemExit(main())
