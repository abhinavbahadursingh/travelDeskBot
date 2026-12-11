"""tbo-cert: run the TBO certification cases on staging and export what TBO asks to see.

    python -m traveldesk.ops.supplier.tbo.cert --list
    python -m traveldesk.ops.supplier.tbo.cert                      # sample + mandatory 1–5
    python -m traveldesk.ops.supplier.tbo.cert --cases 2,4 --optional
    python -m traveldesk.ops.supplier.tbo.cert --until hold         # stop before Ticket

Each case gets a folder: NN_<Method>.request.json / .response.json for every call (raw JSON,
only Password/TokenId masked: TBO reviews the passenger blocks, which hold fixture data), plus
summary.json (PNRs, BookingIds, final states, errors). summary.md lists every case.

Every case books 2 adults + 1 child + 1 infant (the cert fixture) through the same
BookingService the product uses: open → FareQuote → passengers → SSR → confirm → Book/Ticket.
It never runs outside staging (refused even with TBO_ALLOW_PROD) and exits with code 2 and a
clear message while the TBO_* staging credentials are missing from .env.
Exit codes: 0 every selected case passed, 1 a case failed, 2 not configured / refused.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from traveldesk.ops.settings import OpsSettings, get_settings
from traveldesk.ops.supplier.base import SupplierError
from traveldesk.ops.supplier.flight_provider import (
    FlightOption,
    FlightSearch,
    FlightSearchResult,
    Gender,
    Guardian,
    Passenger,
    PaxCounts,
    PaxKind,
    SearchLeg,
    TripShape,
)
from traveldesk.ops.supplier.tbo import config as tbo_config
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.apilog import Exchange, dumps
from traveldesk.ops.supplier.tbo.errors import TboConfigError
from traveldesk.ops.supplier.tbo.ssr import PaxChoice, SsrOffer

Pick = str  # "lcc" | "gds" | "ndc" | "any"


@dataclass(frozen=True)
class Case:
    id: str
    title: str
    legs: tuple[tuple[str, str, int], ...]  # origin, destination, days from today
    shape: TripShape = TripShape.ONE_WAY
    pick: Pick = "any"
    ssr: bool = False
    hold_first: bool = False  # GDS: Book (hold) then Ticket
    release: bool = False  # hold, then ReleasePNRRequest instead of Ticket
    mandatory: bool = True


# TBO's list (PDF §11): routes DEL–BOM, DEL–BLR, BLR–BOM, DEL–DXB, DEL–BKK; NDC DEL–LON / DEL–SIN 3+ months out.
CASES: tuple[Case, ...] = (
    Case(
        "sample", "Sample: domestic return", (("DEL", "BOM", 21), ("BOM", "DEL", 24)), TripShape.RETURN, "lcc"
    ),
    Case("1", "GDS domestic one-way", (("DEL", "BOM", 21),), pick="gds", hold_first=True),
    Case("2", "LCC domestic one-way with SSR", (("DEL", "BLR", 22),), pick="lcc", ssr=True),
    Case("3", "LCC domestic return", (("BLR", "BOM", 23), ("BOM", "BLR", 26)), TripShape.RETURN, "lcc"),
    Case("4", "LCC international one-way with SSR", (("DEL", "DXB", 24),), pick="lcc", ssr=True),
    Case(
        "5",
        "GDS international return",
        (("DEL", "BKK", 25), ("BKK", "DEL", 30)),
        TripShape.RETURN,
        "gds",
        hold_first=True,
    ),
    Case(
        "6",
        "LCC domestic special return",
        (("DEL", "BOM", 27), ("BOM", "DEL", 29)),
        TripShape.SPECIAL_RETURN,
        "lcc",
        mandatory=False,
    ),
    Case(
        "7",
        "GDS hold, then release",
        (("DEL", "BLR", 28),),
        pick="gds",
        hold_first=True,
        release=True,
        mandatory=False,
    ),
    # TBO-OPEN-QUESTION Q21: TBO lists "DEL–LON"; LON is a city code. LHR until TBO confirms Search takes city codes.
    Case("8", "NDC DEL–LHR (3+ months out)", (("DEL", "LHR", 100),), pick="ndc", mandatory=False),
    Case("9", "NDC DEL–SIN (3+ months out)", (("DEL", "SIN", 100),), pick="ndc", mandatory=False),
)


def passengers(travel: date, *, international: bool) -> list[Passenger]:
    """The cert fixture: 2 adults + 1 child + 1 infant. Ages are set from the travel date so the
    child stays 2–11 and the infant under 2. Names and documents are made up."""

    def years_before(n: int, days: int = 0) -> date:
        return travel.replace(year=travel.year - n) - timedelta(days=days)

    doc = {
        "nationality": "IN",
        "passport_issue_country": "IN",
        "passport_issue_date": travel.replace(year=travel.year - 2),
        "passport_expiry": travel.replace(year=travel.year + 6),
    }

    def pp(no: str) -> dict[str, Any]:
        return {**doc, "passport_no": no} if international else {"nationality": "IN"}

    guardian = Guardian("Mr", "Ravi", "Kumar", pan="ABCPK1234F")
    return [
        Passenger(
            PaxKind.ADULT,
            title="Mr",
            first_name="Ravi",
            last_name="Kumar",
            gender=Gender.MALE,
            date_of_birth=date(1988, 4, 12),
            phone="9876543210",
            cell_country_code="91",
            email="cert@example.com",
            pan="ABCPK1234F",
            address="1 Test Road",
            city="Delhi",
            country_code="IN",
            is_lead=True,
            **pp("Z1234561"),
        ),
        Passenger(
            PaxKind.ADULT,
            title="Mrs",
            first_name="Priya",
            last_name="Kumar",
            gender=Gender.FEMALE,
            date_of_birth=date(1990, 7, 3),
            phone="9876543211",
            email="cert2@example.com",
            pan="ABCPK1235F",
            **pp("Z1234562"),
        ),
        Passenger(
            PaxKind.CHILD,
            title="Mstr",
            first_name="Aarav",
            last_name="Kumar",
            gender=Gender.MALE,
            date_of_birth=years_before(8, 40),
            guardian=guardian,
            **pp("Z1234563"),
        ),
        Passenger(
            PaxKind.INFANT,
            title="Miss",
            first_name="Anaya",
            last_name="Kumar",
            gender=Gender.FEMALE,
            date_of_birth=years_before(1, 30),
            guardian=guardian,
            **pp("Z1234564"),
        ),
    ]


# --- export ------------------------------------------------------------------------------------


def _mask(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: ("***" if k in m.SECRET_KEYS and x else _mask(x)) for k, x in v.items()}
    if isinstance(v, list):
        return [_mask(x) for x in v]
    return v


class Recorder:
    """ApiLog observer: writes each exchange of the current case into its folder."""

    def __init__(self) -> None:
        self.folder: Path | None = None
        self.n = 0

    def start(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.folder, self.n = folder, 0

    def __call__(self, ex: Exchange) -> None:
        if self.folder is None:
            return
        self.n += 1
        stem = f"{self.n:02d}_{ex.method}"
        (self.folder / f"{stem}.request.json").write_text(_pretty(_mask(ex.request)))
        body = (
            ex.response
            if ex.response is not None
            else {"_outcome": ex.outcome, "_http_status": ex.http_status}
        )
        (self.folder / f"{stem}.response.json").write_text(_pretty(_mask(body)))


def _pretty(v: Any) -> str:
    return json.dumps(json.loads(dumps(v)), indent=2, ensure_ascii=False) + "\n"


# --- running a case -------------------------------------------------------------------------------


class CaseFailed(Exception):
    pass


@dataclass
class Outcome:
    case: Case
    status: str = "passed"  # passed | failed | skipped
    sessions: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str | None = None


def _matches(o: FlightOption, pick: Pick) -> bool:
    if pick == "lcc":
        return o.is_lcc
    if pick == "gds":
        return not o.is_lcc and not o.is_ndc
    if pick == "ndc":
        return bool(o.is_ndc)
    return True


def _choose(options: list[FlightOption], pick: Pick, what: str) -> FlightOption:
    for o in options:
        if _matches(o, pick):
            return o
    raise CaseFailed(f"no {pick.upper()} {what} flight in the search results")


def _ssr_choice(offer: SsrOffer, n_pax: int) -> list[PaxChoice]:
    """The first adult gets the cheapest paid bag (else a meal, else nothing), so the payload
    carries a real SSR; everyone else keeps the defaults (free/mandatory items)."""
    first = PaxChoice()
    paid_bags = sorted((o for o in offer.baggage if not o.free), key=lambda o: o.price_paise)
    meals = sorted(offer.meals, key=lambda o: o.price_paise)
    if paid_bags:
        first = PaxChoice(baggage={paid_bags[0].journey: paid_bags[0].code})
    elif meals:
        first = PaxChoice(meals={meals[0].journey: meals[0].code})
    elif offer.nonlcc_meals:
        first = PaxChoice(meal=offer.nonlcc_meals[0].code)
    return [first] + [PaxChoice() for _ in range(n_pax - 1)]


def _check(v, step: str):
    if v.errors:
        raise CaseFailed(f"{step}: " + "; ".join(f"{e.field}: {e.message}" for e in v.errors))
    return v


class CertRunner:
    def __init__(
        self,
        provider,
        *,
        out: Path,
        until: str = "ticket",
        today: date | None = None,
        run_id: str | None = None,
        echo: Callable[[str], None] = print,
    ):
        self.p = provider
        self.out = out
        self.until = until
        self.today = today or datetime.now(UTC).date()
        self.run_id = run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
        self.echo = echo
        self.recorder = Recorder()
        provider.client.api_log.observers.append(self.recorder)

    def run(self, cases: list[Case]) -> list[Outcome]:
        results = [self.run_case(c) for c in cases]
        self._write_index(results)
        return results

    def run_case(self, case: Case) -> Outcome:
        folder = self.out / f"case_{case.id}"
        self.recorder.start(folder)
        out = Outcome(case)
        self.echo(f"[{case.id}] {case.title} …")
        try:
            self._run(case, out)
        except CaseFailed as e:
            out.status, out.error = "failed", str(e)
        except SupplierError as e:
            out.status, out.error = "failed", f"{type(e).__name__}: {e}"
        except Exception as e:  # noqa: BLE001 — report and carry on with the next case
            out.status, out.error = "failed", f"unexpected {type(e).__name__}: {e}"
        if out.status == "failed" and out.error and out.error.startswith("no NDC"):
            out.status = "skipped"
        (folder / "summary.json").write_text(
            _pretty(
                {
                    "case": case.id,
                    "title": case.title,
                    "status": out.status,
                    "error": out.error,
                    "sessions": out.sessions,
                    "notes": out.notes,
                }
            )
        )
        self.echo(
            f"[{case.id}] {out.status}"
            + (f": {out.error}" if out.error else "")
            + "".join(
                f"  PNR {s.get('pnr')} BookingId {s.get('booking_id')}" for s in out.sessions if s.get("pnr")
            )
        )
        return out

    def _search(self, case: Case) -> FlightSearchResult:
        legs = tuple(SearchLeg(o, d, self.today + timedelta(days=n)) for o, d, n in case.legs)
        fs = FlightSearch(
            legs=legs,
            shape=case.shape,
            pax=PaxCounts(2, 1, 1),
            sources=("GDS",) if case.pick == "gds" else (),
        )
        return self.p.search(fs, enrich=False)

    def _run(self, case: Case, out: Outcome) -> None:
        res = self._search(case)
        ob = _choose(list(res.outbound), case.pick, "outbound")
        ib = _choose(list(res.inbound), case.pick, "return") if res.inbound else None
        units = self.p.booking_units(res, ob, ib)
        travel = self.today + timedelta(days=case.legs[0][2])
        pax = passengers(travel, international=_international(res))
        for unit in units:
            out.sessions.append(self._book_unit(case, res, unit, pax, out))

    def _book_unit(
        self, case: Case, res: FlightSearchResult, unit, pax: list[Passenger], out: Outcome
    ) -> dict[str, Any]:
        b = self.p.booking
        v = b.open(
            idempotency_key=f"cert:{self.run_id}:{case.id}:{unit.direction}",
            result=res,
            unit=unit,
            channel="cert",
            user_ref="tbo-cert",
        )
        info: dict[str, Any] = {
            "direction": unit.direction,
            "result_index": unit.quote_index,
            "session_id": v.id,
        }
        _check(b.quote(v.id), "FareQuote")
        _check(b.set_passengers(v.id, pax, allow_duplicate=True), "passengers")
        if case.ssr:
            offer = b.ssr_options(v.id)
            sel = _check(b.select_ssr(v.id, _ssr_choice(offer, len(pax))), "SSR")
            out.notes.extend(sel.notes)
        if self.until == "quote":
            return {**info, "state": b.view(v.id).state}
        _check(b.confirm(v.id, b.view(v.id).customer_price_paise or 0), "confirm")
        if case.hold_first or self.until == "hold":
            v = b.book(v.id, want_hold=True)
            v = self._settle_price_change(v, out)
            if v.state != "held":
                raise CaseFailed(
                    f"Book ended in {v.state}: {v.message or '; '.join(e.message for e in v.errors)}"
                )
            if case.release:
                v = self.p.post.release(v.id, reason="certification case")
                return {**info, **_summary(v)}
            if self.until == "hold":
                return {**info, **_summary(v)}
        v = self._settle_price_change(b.book(v.id), out)
        if v.state != "ticketed":
            raise CaseFailed(
                f"Ticket ended in {v.state}: {v.message or '; '.join(e.message for e in v.errors)}"
            )
        return {**info, **_summary(v)}

    def _settle_price_change(self, v, out: Outcome):
        if v.state == "price_changed":
            out.notes.append(f"price changed to {v.customer_price_paise} paise: accepted for the cert run")
            v = self.p.booking.accept_price_change(v.id, accepted=True)
        return v

    def _write_index(self, results: list[Outcome]) -> None:
        lines = [
            f"# TBO certification run {self.run_id}",
            "",
            "| Case | Title | Status | PNR / BookingId | Notes |",
            "|---|---|---|---|---|",
        ]
        for r in results:
            refs = (
                ", ".join(f"{s.get('pnr')} / {s.get('booking_id')}" for s in r.sessions if s.get("pnr"))
                or "-"
            )
            note = (r.error or "; ".join(r.notes) or "").replace("|", "/")
            lines.append(f"| {r.case.id} | {r.case.title} | {r.status} | {refs} | {note} |")
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "summary.md").write_text("\n".join(lines) + "\n")


def _international(res: FlightSearchResult) -> bool:
    from traveldesk.ops.supplier.tbo.search import is_international

    return is_international(a for leg in res.search.legs for a in (leg.origin, leg.destination))


def _summary(v) -> dict[str, Any]:
    return {
        "state": v.state,
        "pnr": v.pnr,
        "booking_id": v.tbo_booking_id,
        "price_paise": v.customer_price_paise,
    }


# --- CLI ---------------------------------------------------------------------------------------------


def preflight(settings: OpsSettings) -> str | None:
    """Why the cert run can't start, or None. Never talks to TBO."""
    if settings.tbo_env != "staging":
        return f"tbo-cert runs on TBO staging only (TBO_ENV is {settings.tbo_env!r})."
    try:
        cfg = tbo_config.load(settings)
        cfg.require_ready()
    except TboConfigError as e:
        return str(e)
    return None


def select(ids: str | None, optional: bool) -> list[Case]:
    if ids:
        wanted = [x.strip() for x in ids.split(",") if x.strip()]
        unknown = [w for w in wanted if w not in {c.id for c in CASES}]
        if unknown:
            raise SystemExit(f"unknown case(s): {', '.join(unknown)} (see --list)")
        return [c for c in CASES if c.id in wanted]
    return [c for c in CASES if c.mandatory or optional]


def main(argv: list[str] | None = None, *, settings: OpsSettings | None = None, provider=None) -> int:
    ap = argparse.ArgumentParser(prog="tbo-cert", description="Run the TBO certification cases on staging.")
    ap.add_argument("--cases", help="comma-separated case ids (default: sample + 1–5)")
    ap.add_argument("--optional", action="store_true", help="also run the optional cases")
    ap.add_argument(
        "--until", choices=("quote", "hold", "ticket"), default="ticket", help="stop after this step"
    )
    ap.add_argument("--out", type=Path, help="output folder (default: tbo_cert/<run id>)")
    ap.add_argument("--list", action="store_true", help="list the cases and exit")
    args = ap.parse_args(argv)

    if args.list:
        for c in CASES:
            route = " → ".join(f"{o}-{d}" for o, d, _ in c.legs)
            print(f"{c.id:>6}  {'mandatory' if c.mandatory else 'optional ':9}  {c.title}  ({route})")
        return 0
    cases = select(args.cases, args.optional)
    s = settings or get_settings()
    if provider is None:
        why = preflight(s)
        if why:
            print(f"tbo-cert: {why}", file=sys.stderr)
            return 2
        from traveldesk.ops.supplier.tbo.provider import build

        provider = build(s)
    runner = CertRunner(
        provider,
        out=args.out or Path("tbo_cert") / datetime.now(UTC).strftime("%Y%m%dT%H%M%S"),
        until=args.until,
    )
    results = runner.run(cases)
    print(f"tbo-cert: results in {runner.out}/summary.md")
    return 0 if all(r.status != "failed" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
