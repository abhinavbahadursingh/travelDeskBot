"""FlightProvider: the multi-step flight booking interface (search → rules → quote → SSR → book →
ticket → after-booking). Supplier-neutral: no TBO names here. The agent layer and the channels
(Slack, web, later WhatsApp) talk to this, never to a supplier's wire API.

The older `Supplier` protocol (base.py) stays for search/price-check/watchdog callers; the TBO
`TBOSupplier` adapter implements it on top of this.

Money: paise (int). Times: aware UTC, plus the airport-local string the supplier gave.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol, runtime_checkable

from traveldesk.ops.supplier.base import FareConditions, Leg, SupplierError

# --- search input --------------------------------------------------------------------------


class PaxKind(enum.StrEnum):
    ADULT = "ADT"
    CHILD = "CHD"
    INFANT = "INF"


class Cabin(enum.StrEnum):
    ALL = "all"
    ECONOMY = "economy"
    PREMIUM_ECONOMY = "premium_economy"
    BUSINESS = "business"
    PREMIUM_BUSINESS = "premium_business"
    FIRST = "first"


class TimeOfDay(enum.StrEnum):
    ANY = "any"
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"
    NIGHT = "night"


class TripShape(enum.StrEnum):
    ONE_WAY = "one_way"
    RETURN = "return"
    SPECIAL_RETURN = "special_return"  # domestic, one PNR (TBO JourneyType 5)
    MULTI_CITY = "multi_city"


class SpecialFare(enum.StrEnum):
    STUDENT = "student"
    ARMED_FORCES = "armed_forces"
    SENIOR_CITIZEN = "senior_citizen"


@dataclass(frozen=True)
class PaxCounts:
    adults: int = 1
    children: int = 0
    infants: int = 0

    @property
    def total(self) -> int:
        return self.adults + self.children + self.infants


@dataclass(frozen=True)
class SearchLeg:
    origin: str
    destination: str
    depart_date: date
    time_of_day: TimeOfDay = TimeOfDay.ANY


@dataclass(frozen=True)
class FlightSearch:
    """What the intent parser produces. Validated before anything is sent to a supplier."""

    legs: tuple[SearchLeg, ...]
    shape: TripShape = TripShape.ONE_WAY
    pax: PaxCounts = PaxCounts()
    cabin: Cabin = Cabin.ECONOMY
    direct_only: bool = False
    one_stop_only: bool = False
    sources: tuple[str, ...] = ()  # airline codes ("6E", "SG") or "GDS"
    preferred_airlines: tuple[str, ...] = ()  # GDS only
    auto_ticketing_only: bool = False
    special_fare: SpecialFare | None = None
    corporate_codes: tuple[str, ...] = ()
    # Reissue search: the booking being changed.
    reissue_pnr: str | None = None
    reissue_booking_id: int | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "legs": [
                {
                    "origin": leg.origin,
                    "destination": leg.destination,
                    "depart_date": leg.depart_date.isoformat(),
                    "time_of_day": leg.time_of_day.value,
                }
                for leg in self.legs
            ],
            "shape": self.shape.value,
            "pax": {"adults": self.pax.adults, "children": self.pax.children, "infants": self.pax.infants},
            "cabin": self.cabin.value,
            "direct_only": self.direct_only,
            "one_stop_only": self.one_stop_only,
            "sources": list(self.sources),
            "preferred_airlines": list(self.preferred_airlines),
            "auto_ticketing_only": self.auto_ticketing_only,
            "special_fare": self.special_fare.value if self.special_fare else None,
            "corporate_codes": list(self.corporate_codes),
            "reissue_pnr": self.reissue_pnr,
            "reissue_booking_id": self.reissue_booking_id,
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> FlightSearch:
        return cls(
            legs=tuple(
                SearchLeg(
                    leg["origin"],
                    leg["destination"],
                    date.fromisoformat(leg["depart_date"]),
                    TimeOfDay(leg.get("time_of_day") or "any"),
                )
                for leg in d["legs"]
            ),
            shape=TripShape(d.get("shape") or "one_way"),
            pax=PaxCounts(**(d.get("pax") or {})),
            cabin=Cabin(d.get("cabin") or "economy"),
            direct_only=bool(d.get("direct_only")),
            one_stop_only=bool(d.get("one_stop_only")),
            sources=tuple(d.get("sources") or ()),
            preferred_airlines=tuple(d.get("preferred_airlines") or ()),
            auto_ticketing_only=bool(d.get("auto_ticketing_only")),
            special_fare=SpecialFare(d["special_fare"]) if d.get("special_fare") else None,
            corporate_codes=tuple(d.get("corporate_codes") or ()),
            reissue_pnr=d.get("reissue_pnr"),
            reissue_booking_id=d.get("reissue_booking_id"),
        )


# --- errors the agent layer turns into questions --------------------------------------------


@dataclass(frozen=True)
class FieldError:
    """One thing to ask the user for (or fix). pax_index: which passenger (0-based), if any."""

    field: str
    code: str
    message: str
    pax_index: int | None = None


class FieldErrors(SupplierError):
    """The input can't be sent as it is. `errors` says exactly what's missing or wrong."""

    def __init__(self, errors: list[FieldError], what: str = "request"):
        self.errors = list(errors)
        super().__init__(
            f"{what} has {len(errors)} problem(s): " + "; ".join(e.message for e in errors[:5]),
            code="invalid_input",
        )


# --- search output --------------------------------------------------------------------------


@dataclass(frozen=True)
class Money:
    """A fare in paise. published = what the customer sees; offered ≈ our cost."""

    published_paise: int
    offered_paise: int | None = None
    currency: str = "INR"


@dataclass(frozen=True)
class FlightOption:
    """One bookable result. `result_index` is the supplier's opaque handle (a string)."""

    result_index: str
    trace_id: str
    is_lcc: bool
    legs: tuple[Leg, ...]
    fare: Money
    airline_code: str | None = None
    is_ndc: bool | None = None
    source: str | None = None
    airline_remark: str | None = None
    last_ticket_date: datetime | None = None
    smart_choice_rank: int | None = None
    non_stop_first_rank: int | None = None
    conditions: FareConditions = FareConditions()
    inclusions: tuple[str, ...] = ()
    enriched: bool = False  # rules/baggage fetched (FareRule/FareUpsell)
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def segments(self):
        return tuple(s for leg in self.legs for s in leg.segments)

    def signature(self) -> tuple[tuple[str, str, str, str, str], ...]:
        """(airline, flight number, origin, destination, local departure to the minute) per
        segment: the same flights in a later search, whatever their new result index."""
        return tuple(
            (
                (s.carrier or "").upper(),
                normalise_flight_no(s.flight_no),
                s.origin,
                s.destination,
                (s.depart_local or "")[:16],
            )
            for s in self.segments
        )


def normalise_flight_no(n: str | None) -> str:
    """'6E 0204' / '0204' / '204' → '204'."""
    s = "".join(ch for ch in str(n or "") if ch.isalnum()).upper()
    digits = s.lstrip("0") if s.isdigit() else s
    return digits or s


@dataclass(frozen=True)
class FlightSearchResult:
    """outbound/inbound are separate lists only for a domestic return (normal or special);
    an international return has both directions inside each outbound option."""

    trace_id: str
    created_at: datetime
    search: FlightSearch
    outbound: tuple[FlightOption, ...] = ()
    inbound: tuple[FlightOption, ...] = ()
    is_international: bool = False
    note: str = ""  # e.g. "no airline in the sector list flies DEL-XYZ"

    @property
    def split_directions(self) -> bool:
        return bool(self.inbound) or (
            self.search.shape in (TripShape.RETURN, TripShape.SPECIAL_RETURN) and not self.is_international
        )


@dataclass(frozen=True)
class BookingUnit:
    """One PNR's worth of booking: what to FareQuote and what to Book/Ticket with."""

    direction: str  # OB | IB | ALL
    quote_index: str  # special return: "OB,IB"
    book_index: str
    option: FlightOption
    inbound: FlightOption | None = None  # special return: the IB half of "OB,IB"

    def parts(self) -> list[FlightOption]:
        return [self.option, *([self.inbound] if self.inbound else [])]


# --- the interface --------------------------------------------------------------------------


@runtime_checkable
class FlightProvider(Protocol):
    name: str

    def search(self, search: FlightSearch, *, enrich: bool = True) -> FlightSearchResult: ...

    def booking_units(
        self, result: FlightSearchResult, outbound: FlightOption, inbound: FlightOption | None = None
    ) -> list[BookingUnit]:
        """How a choice is booked: two units (two PNRs) for a domestic normal return, one otherwise."""
        ...

    def fare_rule(self, trace_id: str, result_index: str) -> FareConditions: ...

    def fare_upsell(self, trace_id: str, result_indexes: list[str]) -> dict[str, Any]: ...

    def balance_paise(self) -> int: ...


# --- passengers -----------------------------------------------------------------------------


class Gender(enum.StrEnum):
    MALE = "M"
    FEMALE = "F"


@dataclass(frozen=True)
class Guardian:
    """A child's/infant's guardian, sent when the fare needs a PAN (TBO GuardianDetails)."""

    title: str
    first_name: str
    last_name: str
    pan: str | None = None
    passport_no: str | None = None


@dataclass(frozen=True)
class Passenger:
    """One traveller on the booking. Any field may be missing: validation says what to ask."""

    kind: PaxKind
    title: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    gender: Gender | None = None
    date_of_birth: date | None = None
    phone: str | None = None
    cell_country_code: str | None = None  # "91"
    email: str | None = None
    nationality: str | None = None  # ISO 3166 alpha-2
    passport_no: str | None = None
    passport_expiry: date | None = None
    passport_issue_date: date | None = None
    passport_issue_country: str | None = None
    pan: str | None = None
    address: str | None = None
    city: str | None = None
    country_code: str | None = None
    is_lead: bool = False
    guardian: Guardian | None = None

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in self.__dict__.items():
            if isinstance(v, enum.Enum):
                v = v.value
            elif isinstance(v, date):
                v = v.isoformat()
            elif isinstance(v, Guardian):
                v = dict(v.__dict__)
            out[k] = v
        return out

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Passenger:
        kw = dict(d)
        kw["kind"] = PaxKind(kw["kind"])
        if kw.get("gender"):
            kw["gender"] = Gender(kw["gender"])
        for k in ("date_of_birth", "passport_expiry", "passport_issue_date"):
            if kw.get(k):
                kw[k] = date.fromisoformat(kw[k])
        if kw.get("guardian"):
            kw["guardian"] = Guardian(**kw["guardian"])
        return cls(**kw)
