"""SSR (baggage, meals, seats): the options TBO offers and the per-passenger selection we send.

Rules (PDF section 7):
- LCC: Baggage, MealDynamic, SeatDynamic are arrays sent in Ticket (or in Book when held); their
  prices are added to the wallet deduction, so they are added to what we charge the customer.
- Non-LCC: Meal and Seat are single objects sent in Book: requests only, no confirmation, and no
  baggage.
- International LCC (FlyDubai and others): the free baggage only applies if the baggage option
  with Price 0 is sent. It is added by default for every non-infant passenger, every journey.
- isseatmandatory / ismealmandatory (Super 6E, SpiceMax): the free seat/meal is picked
  automatically when the user picked none.
- Infants: a meal is allowed; no baggage, no seat. Arrays are never null: empty lists.
- When SSRs are added, SSR must be the last call before Ticket (booking.py re-calls SSR if
  anything else ran after it).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from traveldesk.ops.supplier.flight_provider import FieldError, FieldErrors, Passenger, PaxKind
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.apilog import CallContext
from traveldesk.ops.supplier.tbo.client import TboClient
from traveldesk.ops.supplier.tbo.payload import PaxSsrWire
from traveldesk.ops.supplier.tbo.quote import Requirements
from traveldesk.ops.units import to_paise

Kind = Literal["baggage", "meal", "seat"]


@dataclass(frozen=True)
class SsrOption:
    """One option, neutral. `journey` groups options that apply to the same journey/segment
    (one baggage per journey, one meal per segment, one seat per segment)."""

    kind: Kind
    code: str
    price_paise: int
    journey: str  # "DEL-BOM" (origin-destination of the group)
    description: str = ""
    wire: m.SsrOptionWire | None = field(default=None, compare=False, repr=False)

    @property
    def free(self) -> bool:
        return self.price_paise == 0


@dataclass(frozen=True)
class SsrOffer:
    is_lcc: bool
    baggage: tuple[SsrOption, ...] = ()
    meals: tuple[SsrOption, ...] = ()
    seats: tuple[SsrOption, ...] = ()
    nonlcc_meals: tuple[m.NonLccPreference, ...] = ()
    nonlcc_seats: tuple[m.NonLccPreference, ...] = ()

    def journeys(self, kind: Kind) -> list[str]:
        opts = {"baggage": self.baggage, "meal": self.meals, "seat": self.seats}[kind]
        return list(dict.fromkeys(o.journey for o in opts))

    def find(self, kind: Kind, code: str, journey: str | None = None) -> SsrOption | None:
        opts = {"baggage": self.baggage, "meal": self.meals, "seat": self.seats}[kind]
        for o in opts:
            if o.code == code and (journey is None or o.journey == journey):
                return o
        return None


def _journey(o: m.SsrOptionWire, fallback: str) -> str:
    return f"{o.origin}-{o.destination}" if o.origin and o.destination else fallback


def _opt(kind: Kind, o: m.SsrOptionWire, fallback: str) -> SsrOption:
    return SsrOption(kind, o.code, to_paise(o.price), _journey(o, fallback), str(o.description or ""), o)


def parse_offer(resp: m.SsrResponse, *, is_lcc: bool) -> SsrOffer:
    if not is_lcc:
        return SsrOffer(is_lcc=False, nonlcc_meals=tuple(resp.meal), nonlcc_seats=tuple(resp.seat_preference))
    bags = tuple(_opt("baggage", o, f"j{i}") for i, group in enumerate(resp.baggage) for o in group)
    meals = tuple(_opt("meal", o, f"j{i}") for i, group in enumerate(resp.meal_dynamic) for o in group)
    seats = tuple(
        _opt("seat", seat, f"s{bi}.{si}")
        for bi, block in enumerate(resp.seat_dynamic)
        for si, segment in enumerate(block.segment_seats)
        for row in segment.rows
        for seat in row.seats
    )
    return SsrOffer(is_lcc=True, baggage=bags, meals=meals, seats=seats)


def fetch_offer(
    client: TboClient, trace_id: str, result_index: str, *, is_lcc: bool, ctx: CallContext | None = None
) -> SsrOffer:
    reply = client.call_ok(
        m.Method.SSR,
        m.SsrRequest(trace_id=trace_id, result_index=result_index),
        ctx=ctx or CallContext(trace_id=trace_id),
    )
    return parse_offer(m.SsrResponse.parse(reply.payload), is_lcc=is_lcc)


# --- the user's picks → per-passenger selection ---------------------------------------------


@dataclass(frozen=True)
class PaxChoice:
    """What one passenger asked for: codes per journey (LCC) or a single meal/seat (non-LCC)."""

    baggage: dict[str, str] = field(default_factory=dict)  # journey → code
    meals: dict[str, str] = field(default_factory=dict)
    seats: dict[str, str] = field(default_factory=dict)
    meal: str | None = None  # non-LCC
    seat: str | None = None  # non-LCC


@dataclass(frozen=True)
class Selection:
    per_pax: tuple[PaxSsrWire, ...]
    total_paise: int
    chosen: tuple[dict, ...]  # what was picked per passenger (codes, no PII), for the session row
    auto_added: tuple[str, ...] = ()  # human notes: "free 20 kg bag added for passenger 1"

    @property
    def has_paid_or_chosen(self) -> bool:
        return any(c for c in self.chosen)


def _free(opts: Sequence[SsrOption], journey: str) -> SsrOption | None:
    free = [o for o in opts if o.journey == journey and o.free]
    return free[0] if free else None


def select(
    passengers: Sequence[Passenger],
    offer: SsrOffer,
    choices: Sequence[PaxChoice] | None,
    *,
    requirements: Requirements,
    is_international: bool,
) -> Selection:
    choices = list(choices or [PaxChoice() for _ in passengers])
    if len(choices) != len(passengers):
        raise ValueError("one PaxChoice per passenger")
    errs: list[FieldError] = []
    notes: list[str] = []
    per_pax: list[PaxSsrWire] = []
    chosen: list[dict] = []
    total = 0

    for i, (p, c) in enumerate(zip(passengers, choices, strict=True)):
        infant = p.kind == PaxKind.INFANT
        record: dict = {}
        if not offer.is_lcc:
            if c.baggage or c.meals or c.seats:
                errs.append(
                    FieldError(
                        "ssr",
                        "lcc_only",
                        "Extra baggage and per-flight picks are for low-cost airlines only.",
                        i,
                    )
                )
            meal = next((x for x in offer.nonlcc_meals if x.code == c.meal), None) if c.meal else None
            seat = next((x for x in offer.nonlcc_seats if x.code == c.seat), None) if c.seat else None
            if c.meal and meal is None:
                errs.append(FieldError("ssr.meal", "unknown", f"Meal {c.meal} isn't offered.", i))
            if c.seat and (infant or seat is None):
                errs.append(
                    FieldError(
                        "ssr.seat",
                        "infant" if infant else "unknown",
                        "Infants can't have a seat." if infant else f"Seat {c.seat} isn't offered.",
                        i,
                    )
                )
                seat = None
            if meal:
                record["meal"] = meal.code
            if seat:
                record["seat"] = seat.code
            per_pax.append(PaxSsrWire(meal=meal, seat=seat))
            chosen.append(record)
            continue

        bags: list[m.SsrOptionWire] = []
        meals: list[m.SsrOptionWire] = []
        seats: list[m.SsrOptionWire] = []

        def pick(
            kind: Kind,
            journey: str,
            code: str,
            into: list[m.SsrOptionWire],
            i: int = i,
            record: dict = record,
        ) -> None:
            nonlocal total
            opt = offer.find(kind, code, journey)
            if opt is None:
                errs.append(
                    FieldError(
                        f"ssr.{kind}", "unknown", f"{kind.title()} {code} isn't offered on {journey}.", i
                    )
                )
                return
            into.append(
                opt.wire
                if opt.wire is not None
                else m.SsrOptionWire(code=opt.code, price=Decimal(opt.price_paise) / 100)
            )
            total += opt.price_paise
            record.setdefault(kind, {})[journey] = code

        if infant and (c.baggage or c.seats):
            errs.append(FieldError("ssr", "infant", "Infants can have a meal, but no baggage or seat.", i))
        else:
            for j, code in c.baggage.items():
                pick("baggage", j, code, bags)
            for j, code in c.seats.items():
                pick("seat", j, code, seats)
        for j, code in c.meals.items():
            pick("meal", j, code, meals)

        if not infant:
            # International LCC: send the zero-price baggage option, or the passenger gets no bag.
            if is_international:
                for j in offer.journeys("baggage"):
                    if (
                        j not in c.baggage
                        and (free := _free(offer.baggage, j)) is not None
                        and free.wire is not None
                    ):
                        bags.append(free.wire)
                        notes.append(
                            f"Passenger {i + 1}: included free baggage ({free.description or free.code}) on {j}."
                        )
            if requirements.seat_mandatory:
                for j in offer.journeys("seat"):
                    if (
                        j not in c.seats
                        and (free := _free(offer.seats, j)) is not None
                        and free.wire is not None
                    ):
                        seats.append(free.wire)
                        notes.append(
                            f"Passenger {i + 1}: free seat {free.code} picked on {j} (the fare requires one)."
                        )
        if requirements.meal_mandatory:
            for j in offer.journeys("meal"):
                if j not in c.meals and (free := _free(offer.meals, j)) is not None and free.wire is not None:
                    meals.append(free.wire)
                    notes.append(f"Passenger {i + 1}: free meal picked on {j} (the fare requires one).")

        per_pax.append(PaxSsrWire(baggage=bags, meal_dynamic=meals, seat_dynamic=seats))
        chosen.append(record)

    if errs:
        raise FieldErrors(errs, "SSR selection")
    return Selection(tuple(per_pax), total, tuple(chosen), tuple(notes))


# --- which flow: Ticket directly, or Book first ----------------------------------------------


Flow = Literal["ticket", "book_then_ticket"]


def plan_flow(*, is_lcc: bool, requirements: Requirements, has_ssr: bool, want_hold: bool) -> Flow:
    """
    - Non-LCC (GDS/NDC): always Book (hold the PNR) then Ticket.
    - LCC with SSRs and IsHoldMandatoryWithSSR (Air Arabia): Book first, or Ticket fails.
    - LCC the user wants held: only when IsHoldAllowed (and IsHoldAllowedWithSSR if SSRs are chosen).
    - Otherwise LCC goes straight to Ticket.
    """
    if not is_lcc:
        return "book_then_ticket"
    if has_ssr and requirements.hold_mandatory_with_ssr:
        return "book_then_ticket"
    if want_hold and requirements.hold_allowed and (not has_ssr or requirements.hold_allowed_with_ssr):
        return "book_then_ticket"
    return "ticket"
