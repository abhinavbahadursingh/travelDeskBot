"""Search: validate → prune by the sector list → Search → parse (UTC times) → rank → enrich the top N.

Validation runs before any TBO call and returns field-level errors (FieldErrors), so the agent
layer can ask for exactly what's wrong. Enrichment (FareUpsell for baggage/inclusions, FareRule for
refund/reissue penalties) runs only for the top ~10 results, in parallel; whatever isn't back
within `enrich_wait_s` keeps going in the background and is picked up with `enrichment()`.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import cache

from sqlalchemy import delete, func, select

from traveldesk.booking.flight_scope import INDIA_AIRPORTS, airport_tz
from traveldesk.ops import db as ops_db
from traveldesk.ops.supplier.base import FareConditions, Leg, Segment
from traveldesk.ops.supplier.flight_provider import (
    BookingUnit,
    Cabin,
    FieldError,
    FieldErrors,
    FlightOption,
    FlightSearch,
    FlightSearchResult,
    Money,
    SpecialFare,
    TimeOfDay,
    TripShape,
)
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.apilog import CallContext
from traveldesk.ops.supplier.tbo.client import TboClient
from traveldesk.ops.supplier.tbo.errors import TboError
from traveldesk.ops.supplier.tbo.store import TboSector
from traveldesk.ops.units import IST, to_paise, utcnow

log = logging.getLogger("traveldesk.ops.supplier.tbo.search")

MAX_PAX = 9

_TIME_SLOT = {
    TimeOfDay.ANY: m.TimeSlot.ANY,
    TimeOfDay.MORNING: m.TimeSlot.MORNING,
    TimeOfDay.AFTERNOON: m.TimeSlot.AFTERNOON,
    TimeOfDay.EVENING: m.TimeSlot.EVENING,
    TimeOfDay.NIGHT: m.TimeSlot.NIGHT,
}
_CABIN = {
    Cabin.ALL: m.CabinClass.ALL,
    Cabin.ECONOMY: m.CabinClass.ECONOMY,
    Cabin.PREMIUM_ECONOMY: m.CabinClass.PREMIUM_ECONOMY,
    Cabin.BUSINESS: m.CabinClass.BUSINESS,
    Cabin.PREMIUM_BUSINESS: m.CabinClass.PREMIUM_BUSINESS,
    Cabin.FIRST: m.CabinClass.FIRST,
}
_JOURNEY = {
    TripShape.ONE_WAY: m.JourneyType.ONE_WAY,
    TripShape.RETURN: m.JourneyType.RETURN,
    TripShape.MULTI_CITY: m.JourneyType.MULTI_CITY,
    TripShape.SPECIAL_RETURN: m.JourneyType.SPECIAL_RETURN,
}
_SPECIAL = {
    SpecialFare.STUDENT: m.ResultFareType.STUDENT,
    SpecialFare.ARMED_FORCES: m.ResultFareType.ARMED_FORCES,
    SpecialFare.SENIOR_CITIZEN: m.ResultFareType.SENIOR_CITIZEN,
}
_IATA = re.compile(r"^[A-Z]{3}$")
_AIRLINE = re.compile(r"^[A-Z0-9]{2}$")


# --- geography --------------------------------------------------------------------------------


@cache
def _countries() -> dict[str, str]:
    import airportsdata

    return {code: a.get("country") or "" for code, a in airportsdata.load("IATA").items()}


def airport_country(code: str) -> str | None:
    code = code.upper()
    if code in INDIA_AIRPORTS:
        return "IN"
    return _countries().get(code) or None


def is_international(airports: Iterable[str]) -> bool:
    return any(airport_country(a) not in ("IN", None) for a in airports)


# --- validation (before any TBO call) -------------------------------------------------------


def validate(fs: FlightSearch, *, today: date | None = None) -> list[FieldError]:
    today = today or datetime.now(IST).date()
    errs: list[FieldError] = []
    add = lambda f, c, msg: errs.append(FieldError(f, c, msg))  # noqa: E731

    if not fs.legs:
        add("legs", "missing", "Where and when are you flying?")
        return errs
    for i, leg in enumerate(fs.legs):
        p = f"legs[{i}]"
        if not _IATA.match(leg.origin or ""):
            add(f"{p}.origin", "invalid", f"'{leg.origin}' is not a 3-letter airport code.")
        if not _IATA.match(leg.destination or ""):
            add(f"{p}.destination", "invalid", f"'{leg.destination}' is not a 3-letter airport code.")
        if leg.origin == leg.destination:
            add(f"{p}.destination", "same_as_origin", "The origin and destination are the same.")
        if leg.depart_date < today:
            add(f"{p}.depart_date", "in_past", f"{leg.depart_date:%d %b %Y} is in the past.")
        if not isinstance(leg.time_of_day, TimeOfDay):
            add(
                f"{p}.time_of_day",
                "invalid",
                "Time of day must be any, morning, afternoon, evening or night.",
            )
        if i and leg.depart_date < fs.legs[i - 1].depart_date:
            add(f"{p}.depart_date", "before_previous", "Each flight must be on or after the one before it.")

    n = len(fs.legs)
    if fs.shape == TripShape.ONE_WAY and n != 1:
        add("shape", "legs_mismatch", "A one-way trip has exactly one flight.")
    if fs.shape in (TripShape.RETURN, TripShape.SPECIAL_RETURN):
        if n != 2:
            add("shape", "legs_mismatch", "A return trip has exactly two flights.")
        elif (fs.legs[1].origin, fs.legs[1].destination) != (fs.legs[0].destination, fs.legs[0].origin):
            add("legs[1]", "not_a_return", "The return flight must go back the way the outbound came.")
    if fs.shape == TripShape.MULTI_CITY and n < 2:
        add("shape", "legs_mismatch", "A multi-city trip has at least two flights.")
    if fs.shape == TripShape.SPECIAL_RETURN and is_international(
        a for leg in fs.legs for a in (leg.origin, leg.destination)
    ):
        add("shape", "special_return_domestic_only", "Special return fares are for domestic trips only.")

    pax = fs.pax
    if pax.adults < 1:
        add("pax.adults", "min", "At least one adult must travel.")
    if min(pax.adults, pax.children, pax.infants) < 0:
        add("pax", "negative", "Passenger counts can't be negative.")
    if pax.total > MAX_PAX:
        add("pax", "max", f"At most {MAX_PAX} passengers per booking, infants included ({pax.total} asked).")
    if pax.infants > pax.adults:
        add("pax.infants", "more_than_adults", "Each infant needs an adult: no more infants than adults.")

    if not isinstance(fs.cabin, Cabin):
        add("cabin", "invalid", "Unknown cabin class.")
    for code in fs.sources:
        if code != "GDS" and not _AIRLINE.match(code):
            add("sources", "invalid", f"'{code}' is not an airline code or GDS.")
    if fs.preferred_airlines and fs.sources and "GDS" not in fs.sources:
        add("preferred_airlines", "gds_only", "Preferred airlines only work for GDS (full-service) airlines.")
    for code in fs.preferred_airlines:
        if not _AIRLINE.match(code):
            add("preferred_airlines", "invalid", f"'{code}' is not an airline code.")
    if (fs.reissue_pnr is None) != (fs.reissue_booking_id is None):
        add("reissue", "incomplete", "A reissue search needs both the PNR and the booking id.")
    return errs


# --- request ----------------------------------------------------------------------------------


def build_request(
    fs: FlightSearch, *, sources: tuple[str, ...] | None = None, preferred: tuple[str, ...] | None = None
) -> m.SearchRequest:
    sources = fs.sources if sources is None else sources
    preferred = fs.preferred_airlines if preferred is None else preferred
    return m.SearchRequest(
        adult_count=fs.pax.adults,
        child_count=fs.pax.children,
        infant_count=fs.pax.infants,
        direct_flight=fs.direct_only,
        one_stop_flight=fs.one_stop_only,
        journey_type=_JOURNEY[fs.shape],
        preferred_airlines=list(preferred) or None,
        segments=[
            m.SearchSegment(
                origin=leg.origin,
                destination=leg.destination,
                cabin=_CABIN[fs.cabin],
                preferred_departure_time=f"{leg.depart_date.isoformat()}{_TIME_SLOT[leg.time_of_day].value}",
                preferred_arrival_time=f"{leg.depart_date.isoformat()}{_TIME_SLOT[leg.time_of_day].value}",
            )
            for leg in fs.legs
        ],
        sources=list(sources) or None,
        auto_ticketing_only=True if fs.auto_ticketing_only else None,
        result_fare_type=_SPECIAL[fs.special_fare] if fs.special_fare else None,
        corporate_codes=list(fs.corporate_codes) or None,
        search_type=m.REISSUE_SEARCH_TYPE if fs.reissue_pnr else None,
        pnr=fs.reissue_pnr,
        booking_id=fs.reissue_booking_id,
    )


# --- sector list ------------------------------------------------------------------------------


class SectorCache:
    """Which airlines fly which routes (GetAirlineSectorList), refreshed once a day."""

    def __init__(self, client: TboClient, *, clock: Callable[[], datetime] = utcnow):
        self.client = client
        self.clock = clock
        self._lock = threading.Lock()

    def _today(self) -> date:
        return self.clock().astimezone(IST).date()

    def refreshed_on(self) -> date | None:
        with ops_db.session_scope() as s:
            return s.scalar(select(func.max(TboSector.refreshed_on)))

    def refresh(self) -> int:
        reply = self.client.call_ok(m.Method.SECTOR_LIST, m.SectorListRequest())
        sectors = m.SectorListResponse.parse(reply.payload).sectors
        today = self._today()
        rows = {(x.airline_code.upper(), x.origin.upper(), x.destination.upper()) for x in sectors}
        with ops_db.session_scope() as s:
            s.execute(delete(TboSector))
            s.add_all(
                TboSector(airline_code=a, origin=o, destination=d, refreshed_on=today) for a, o, d in rows
            )
        log.info("tbo sector list refreshed: %d routes", len(rows))
        return len(rows)

    def ensure_fresh(self) -> bool:
        """Refresh when older than today. False (and no pruning) when the refresh fails."""
        with self._lock:
            if self.refreshed_on() == self._today():
                return True
            try:
                self.refresh()
                return True
            except Exception as e:  # noqa: BLE001 — the sector list only prunes; search goes on
                log.warning("tbo sector list refresh failed: %s", e)
                return self.refreshed_on() is not None

    def airlines_for(self, origin: str, destination: str) -> set[str] | None:
        """Airlines that fly this route, or None when the cache knows nothing (don't prune)."""
        with ops_db.session_scope() as s:
            if not s.scalar(select(func.count()).select_from(TboSector)):
                return None
            return set(
                s.scalars(
                    select(TboSector.airline_code).where(
                        TboSector.origin == origin.upper(), TboSector.destination == destination.upper()
                    )
                )
            )


def prune(
    codes: tuple[str, ...], fs: FlightSearch, serving: Callable[[str, str], set[str] | None]
) -> tuple[str, ...]:
    """Drop airline codes that fly none of the trip's legs (keeps "GDS" and unknown routes)."""
    if not codes:
        return codes
    known = [serving(leg.origin, leg.destination) for leg in fs.legs]
    if any(k is None for k in known):
        return codes
    flies = set().union(*known)  # type: ignore[arg-type]
    return tuple(c for c in codes if c == "GDS" or c.upper() in flies)


# --- parsing ----------------------------------------------------------------------------------


def _segment(s: m.FlightSegment) -> Segment:
    o, d = s.origin.airport.code.upper(), s.destination.airport.code.upper()
    dep_local, arr_local = s.origin.dep_time, s.destination.arr_time
    dep_utc = _to_utc(dep_local, o)
    arr_utc = _to_utc(arr_local, d)
    return Segment(
        origin=o,
        destination=d,
        depart_at=dep_utc,
        arrive_at=arr_utc,
        depart_local=dep_local,
        arrive_local=arr_local,
        carrier=s.airline.code.upper(),
        carrier_name=s.airline.name,
        flight_no=s.airline.flight_number,
        duration_s=int((arr_utc - dep_utc).total_seconds()) if dep_utc and arr_utc else None,
        origin_city=s.origin.airport.city_name,
        destination_city=s.destination.airport.city_name,
    )


def _to_utc(local: str | None, airport: str) -> datetime | None:
    """TBO times are airport-local with no offset: attach the airport's zone, then UTC."""
    if not local:
        return None
    tz = airport_tz(airport)
    if tz is None:
        return None
    try:
        naive = datetime.fromisoformat(local[:19])
    except ValueError:
        return None
    return naive.replace(tzinfo=tz).astimezone(UTC)


def _leg(segs: list[m.FlightSegment]) -> Leg:
    parsed = tuple(_segment(s) for s in segs)
    dur = None
    if parsed and parsed[0].depart_at and parsed[-1].arrive_at:
        dur = int((parsed[-1].arrive_at - parsed[0].depart_at).total_seconds())
    return Leg(segments=parsed, duration_s=dur)


def _last_ticket(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v[:19])
    except ValueError:
        return None
    return (
        dt.replace(tzinfo=IST).astimezone(UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    )  # IST assumed: Q9


def _conditions_from_segments(r: m.SearchResult) -> FareConditions:
    bags = [s.baggage for leg in r.segments for s in leg if s.baggage is not None]
    cabin = [s.cabin_baggage for leg in r.segments for s in leg if s.cabin_baggage is not None]
    refund = (
        "unknown" if r.is_refundable is None else ("allowed_with_fee" if r.is_refundable else "not_allowed")
    )
    return FareConditions(
        refund=refund,
        checked_bag=_bag_level(bags),
        carry_on=_bag_level(cabin),
        seller="TBO",
    )


def _bag_level(values: list[str]) -> str:
    if not values:
        return "unknown"
    return "included" if all(_has_allowance(v) for v in values) else "not_included"


def _has_allowance(text: str) -> bool:
    nums = re.findall(r"\d+", text or "")
    return any(int(n) > 0 for n in nums)


def option_from_result(r: m.SearchResult, trace_id: str) -> FlightOption:
    legs = tuple(_leg(segs) for segs in r.segments if segs)
    airline = r.validating_airline or (legs[0].segments[0].carrier if legs and legs[0].segments else None)
    return FlightOption(
        result_index=r.result_index,
        trace_id=trace_id,
        is_lcc=r.is_lcc,
        is_ndc=r.is_ndc,
        source=str(r.source) if r.source is not None else None,
        legs=legs,
        fare=Money(
            published_paise=to_paise(r.fare.published_fare),
            offered_paise=to_paise(r.fare.offered_fare),
            currency=r.fare.currency,
        ),
        airline_code=(airline or "").upper() or None,
        airline_remark=r.airline_remark,
        last_ticket_date=_last_ticket(r.last_ticket_date),
        smart_choice_rank=r.smart_choice_ranking,
        non_stop_first_rank=r.non_stop_first_ranking,
        conditions=_conditions_from_segments(r),
        raw=r.to_wire(),
    )


def rank(options: Iterable[FlightOption], how: str = "smart") -> list[FlightOption]:
    """smart: TBO's SmartChoiceRanking; nonstop: NonStopFirstRanking; price. Ties → cheaper first."""
    big = 10**9

    def key(o: FlightOption):
        if how == "smart":
            r = o.smart_choice_rank
        elif how == "nonstop":
            r = o.non_stop_first_rank
        else:
            r = None
        return (r if r is not None else big, o.fare.published_paise)

    return sorted(options, key=key)


def parse_response(
    resp: m.SearchResponse, fs: FlightSearch, *, created_at: datetime, ranking: str = "smart"
) -> FlightSearchResult:
    if not resp.trace_id:
        raise TboError("TBO Search returned no TraceId", method="Search")
    lists = [[option_from_result(r, resp.trace_id) for r in group] for group in resp.results]
    international = is_international(a for leg in fs.legs for a in (leg.origin, leg.destination))
    two_lists = fs.shape in (TripShape.RETURN, TripShape.SPECIAL_RETURN) and not international
    outbound = rank(lists[0], ranking) if lists else []
    inbound = rank(lists[1], ranking) if two_lists and len(lists) > 1 else []
    if not two_lists and len(lists) > 1:  # defensive: flatten unexpected extra groups
        outbound = rank([o for group in lists for o in group], ranking)
    return FlightSearchResult(
        trace_id=resp.trace_id,
        created_at=created_at,
        search=fs,
        outbound=tuple(outbound),
        inbound=tuple(inbound),
        is_international=international,
    )


# --- the three return shapes -----------------------------------------------------------------


def booking_units(
    result: FlightSearchResult, outbound: FlightOption, inbound: FlightOption | None = None
) -> list[BookingUnit]:
    """
    - Domestic normal return: OB and IB are booked separately → two units, two PNRs.
    - Domestic special return: FareQuote takes "OB,IB"; Book/Ticket continue with OB only → one PNR.
    - International return (and one-way, multi-city): one ResultIndex covers everything → one unit.
    """
    shape = result.search.shape
    if shape in (TripShape.RETURN, TripShape.SPECIAL_RETURN) and result.split_directions:
        if inbound is None:
            raise FieldErrors(
                [FieldError("inbound", "missing", "Pick a return flight as well.")], "selection"
            )
        if shape == TripShape.SPECIAL_RETURN:
            return [
                BookingUnit(
                    "ALL",
                    f"{outbound.result_index},{inbound.result_index}",
                    outbound.result_index,
                    outbound,
                    inbound,
                )
            ]
        return [
            BookingUnit("OB", outbound.result_index, outbound.result_index, outbound),
            BookingUnit("IB", inbound.result_index, inbound.result_index, inbound),
        ]
    if inbound is not None:
        raise FieldErrors(
            [FieldError("inbound", "unexpected", "This fare already includes the return.")], "selection"
        )
    return [BookingUnit("ALL", outbound.result_index, outbound.result_index, outbound)]


# --- enrichment -------------------------------------------------------------------------------


def conditions_from_rules(rules: m.FareRuleResponse, base: FareConditions) -> FareConditions:
    """MiniFareRules (type 0 refund, 1 reissue) → refund/change levels and the adult fee.

    The free-text rule may contradict the structured one (Q7: "Not Allowed" vs a fee). Then the
    level is "unknown": the agent shows "check with ops" rather than guessing."""
    flat = [r for group in rules.mini_fare_rules for r in group]
    text = " ".join((t.detail or "") for t in rules.fare_rules).lower()
    text_says_no_refund = bool(re.search(r"non[- ]?refundable|refund[^.]{0,40}not allowed", text))

    def level(kind: m.MiniFareRuleType) -> tuple[str, int | None]:
        rs = [r for r in flat if r.type == kind and r.pax_type in (None, m.PaxType.ADULT)]
        if not rs:
            return "unknown", None
        fees = []
        for r in rs:
            d = (r.details or "").strip().lower()
            if "not allowed" in d or "non refundable" in d:
                return "not_allowed", None
            nums = re.findall(r"\d+(?:\.\d+)?", d.replace(",", ""))
            if nums:
                fees.append(to_paise(nums[-1]))
        if not fees:
            return "unknown", None
        fee = min(fees)
        return ("allowed" if fee == 0 else "allowed_with_fee"), fee

    refund, refund_fee = level(m.MiniFareRuleType.REFUND)
    change, change_fee = level(m.MiniFareRuleType.REISSUE)
    if refund in ("allowed", "allowed_with_fee") and text_says_no_refund:
        refund, refund_fee = "unknown", None  # Q7: the two disagree → "check with ops"
    elif refund == "unknown":
        refund = "not_allowed" if text_says_no_refund else base.refund
    return replace(
        base,
        refund=refund,
        change=change if change != "unknown" else base.change,
        refund_penalty_paise=refund_fee,
        change_fee_paise=change_fee,
    )


def apply_upsell(o: FlightOption, u: m.UpsellOption | None) -> FlightOption:
    if u is None:
        return o
    c = o.conditions
    c = replace(
        c,
        checked_bag=_bag_level([u.baggage]) if u.baggage is not None else c.checked_bag,
        carry_on=_bag_level([u.cabin_baggage]) if u.cabin_baggage is not None else c.carry_on,
        fare_family=u.fare_family or c.fare_family,
    )
    return replace(o, conditions=c, inclusions=tuple(u.inclusions) or o.inclusions)


class Enricher:
    """FareUpsell (≤10 indexes per call) + FareRule (one per index), in parallel, for the top N."""

    def __init__(self, client: TboClient, *, top_n: int = 10, wait_s: float = 8.0, workers: int = 6):
        self.client = client
        self.top_n = top_n
        self.wait_s = wait_s
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tbo-enrich")
        self._done: dict[tuple[str, str], FlightOption] = {}
        self._lock = threading.Lock()

    def enrich(self, options: tuple[FlightOption, ...]) -> tuple[FlightOption, ...]:
        """Returns the options with whatever came back in time; the rest finish in the background."""
        top = list(options[: self.top_n])
        if not top:
            return options
        trace = top[0].trace_id
        upsell_futs: list[Future] = [
            self.pool.submit(
                self._upsell, trace, [o.result_index for o in top[i : i + m.FARE_UPSELL_MAX_INDEXES]]
            )
            for i in range(0, len(top), m.FARE_UPSELL_MAX_INDEXES)
        ]
        rule_futs = {o.result_index: self.pool.submit(self._rule, trace, o.result_index) for o in top}
        futs = [*upsell_futs, *rule_futs.values()]
        wait(futs, timeout=self.wait_s)

        def finish() -> None:
            wait(futs)
            self._merge(top, upsell_futs, rule_futs)

        all_done = all(f.done() for f in futs)
        merged = self._merge(top, upsell_futs, rule_futs, only_done=True)
        if not all_done:
            self.pool.submit(finish)
        by_index = {o.result_index: o for o in merged}
        return tuple(by_index.get(o.result_index, o) for o in options)

    def enrichment(self, trace_id: str, result_index: str) -> FlightOption | None:
        with self._lock:
            return self._done.get((trace_id, result_index))

    def _upsell(self, trace: str, indexes: list[str]) -> dict[str, m.UpsellOption]:
        reply = self.client.call_ok(
            m.Method.FARE_UPSELL,
            m.FareUpsellRequest(trace_id=trace, result_indexes=indexes),
            ctx=CallContext(trace_id=trace),
        )
        return {u.result_index: u for u in m.FareUpsellResponse.parse(reply.payload).results}

    def _rule(self, trace: str, index: str) -> m.FareRuleResponse:
        reply = self.client.call_ok(
            m.Method.FARE_RULE,
            m.FareRuleRequest(trace_id=trace, result_index=index),
            ctx=CallContext(trace_id=trace),
        )
        return m.FareRuleResponse.parse(reply.payload)

    def _merge(
        self,
        top: list[FlightOption],
        upsell_futs: list[Future],
        rule_futs: dict[str, Future],
        *,
        only_done: bool = False,
    ) -> list[FlightOption]:
        upsells: dict[str, m.UpsellOption] = {}
        for f in upsell_futs:
            if (not only_done or f.done()) and not f.exception():
                upsells.update(f.result())
        out = []
        for o in top:
            got_any = False
            if o.result_index in upsells:
                o = apply_upsell(o, upsells[o.result_index])
                got_any = True
            f = rule_futs[o.result_index]
            if (not only_done or f.done()) and not f.exception():
                o = replace(o, conditions=conditions_from_rules(f.result(), o.conditions))
                got_any = True
            if got_any:
                o = replace(o, enriched=True)
                with self._lock:
                    self._done[(o.trace_id, o.result_index)] = o
            out.append(o)
        for f in [*upsell_futs, *rule_futs.values()]:
            if f.done() and f.exception():
                log.warning("tbo enrichment call failed: %s", f.exception())
        return out


# --- the search service -----------------------------------------------------------------------


class SearchService:
    def __init__(
        self,
        client: TboClient,
        *,
        sectors: SectorCache | None = None,
        enricher: Enricher | None = None,
        clock: Callable[[], datetime] = utcnow,
        today: Callable[[], date] | None = None,
    ):
        self.client = client
        self.clock = clock
        self.sectors = sectors or SectorCache(client, clock=clock)
        cfg = client.cfg
        self.enricher = enricher or Enricher(client, top_n=cfg.enrich_top_n, wait_s=cfg.enrich_wait_s)
        self._today = today or (lambda: self.clock().astimezone(IST).date())

    def search(
        self, fs: FlightSearch, *, enrich: bool = True, ranking: str = "smart", ctx: CallContext | None = None
    ) -> FlightSearchResult:
        errs = validate(fs, today=self._today())
        if errs:
            raise FieldErrors(errs, "search")
        self.client.cfg.require_ready()
        sources, preferred = fs.sources, fs.preferred_airlines
        if sources or preferred:
            serving = self.sectors.airlines_for if self.sectors.ensure_fresh() else (lambda _o, _d: None)
            sources, preferred = prune(fs.sources, fs, serving), prune(fs.preferred_airlines, fs, serving)
            if fs.sources and not sources:
                route = "-".join([fs.legs[0].origin, *(leg.destination for leg in fs.legs)])
                return FlightSearchResult(
                    trace_id="",
                    created_at=self.clock(),
                    search=fs,
                    note=f"None of {', '.join(fs.sources)} flies {route} (TBO sector list).",
                )
        created = self.clock()
        reply = self.client.call_ok(
            m.Method.SEARCH, build_request(fs, sources=sources, preferred=preferred), ctx=ctx
        )
        result = parse_response(
            m.SearchResponse.parse(reply.payload), fs, created_at=created, ranking=ranking
        )
        if enrich:
            result = replace(
                result,
                outbound=self.enricher.enrich(result.outbound),
                inbound=self.enricher.enrich(result.inbound) if result.inbound else result.inbound,
            )
        return result


def trace_age(created_at: datetime, now: datetime) -> timedelta:
    return now - created_at
