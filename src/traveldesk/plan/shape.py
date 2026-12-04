"""The plan the page shows: one shape, typed here and in the UI (src/services/plan.ts).

Every field comes from a real source (Claude's reading of the request, LetsFG,
Open-Meteo, Wikipedia) or is empty: nothing is filled in to look complete."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

ItemType = Literal["flight", "stay", "place"]


class Fact(TypedDict):
    key: str  # origin | destination | dates | pax | budget | trip_type | return_time | flights | stay | activities
    label: str  # "From Mumbai", "16–18 Jan", "Under ₹40,000"
    said: bool  # the traveller said it (solid chip) or it was assumed (dashed chip)


class Question(TypedDict):
    text: str
    options: list[str]  # up to 3; the page adds "You decide"


TripInfo = TypedDict(
    "TripInfo",
    {"from": str, "to": str, "start": str | None, "end": str | None, "pax": int, "nights": int | None},
)


class Item(TypedDict):
    time: str  # "08:05"
    type: ItemType
    kind: str  # sight | activity | meal | rest | transfer | free | work | flight | stay ("" in older plans)
    minutes: int | None  # how long it takes; the slack check needs it
    title: str
    sub: str
    lat: float | None  # from the flight's airport, the hotel or the place; never guessed
    lng: float | None


class Day(TypedDict):
    date: str
    items: list[Item]
    backup: str  # an indoor alternative for a day with outdoor plans, "" if none


class Leg(TypedDict):
    origin: str
    destination: str
    dep: str
    arr: str
    stops: int
    duration: str


class Flight(TypedDict):
    id: str
    name: str  # "IndiGo · Nonstop"
    sub: str  # "Out 08:05 → 09:20 · Back 15:40 → 16:55"
    price: float | None  # the whole party, both ways
    currency: str
    bags: str
    fareRules: str
    out: Leg | None
    back: Leg | None
    twoTickets: bool


class Flights(TypedDict):
    chosen: Flight | None
    alternatives: list[Flight]  # up to 2


class Stay(TypedDict):
    name: str
    sub: str  # area · board · refundable
    price: float | None  # the whole stay
    currency: str
    nights: int | None
    stars: int | None
    rating: float | None
    lat: float | None
    lng: float | None
    photoUrl: str | None
    refundable: bool | None
    rateHeldUntil: str | None  # LetsFG holds a searched rate's price for 6 hours


class Weather(TypedDict):
    date: str
    hi: int
    lo: int
    code: int  # WMO weather code


class Place(TypedDict):
    name: str
    sub: str
    photoUrl: str | None
    lat: float | None
    lng: float | None
    inPlan: bool


class Hold(TypedDict):
    heldUntil: str | None  # the stay's rate is held until then; LetsFG can't hold flight fares
    watching: bool  # the flight price is re-checked until the trip is booked


class PriceDrop(TypedDict):
    flightId: str
    price: float
    was: float


class StepError(TypedDict):
    step: str  # flights | stays | destination | itinerary
    message: str


class BookingPart(TypedDict):
    status: str  # flight: the booking row's status; stay: queued | booking | booked | failed | …
    message: str
    bookingId: NotRequired[int | str | None]
    pnr: NotRequired[str | None]
    ticketUrl: NotRequired[str | None]
    payUrl: NotRequired[str | None]
    confirmation: NotRequired[str | None]
    bookAfter: NotRequired[str | None]


class Booking(TypedDict):
    flight: BookingPart | None
    stay: BookingPart | None


class CostLine(TypedDict):
    item: str  # Flights | Stay | Local transport | Food | Entry fees and activities | Buffer
    perPerson: int | None
    total: int | None  # the whole party
    source: str  # "LetsFG live fare", or the Numbeo pages the estimate was worked out from
    estimate: bool
    note: str  # the working: "1,500/day per traveller × 3 days · india other, mid level"


class CostFix(TypedDict):
    text: str
    saves: int


class Costs(TypedDict):  # plan.costs.table
    lines: list[CostLine]
    total: int
    perPerson: int
    compared: int  # held against the budget: the total, or flights + hotel (covers "travel_and_stay")
    covers: str  # all | travel_and_stay
    budget: float | None
    overBy: int
    fixes: list[CostFix]  # up to 3, biggest saving first, only when over budget
    missing: list[str]  # "Flights" / "Stay" not priced


class Check(TypedDict):  # plan.checks.run
    id: str
    group: str  # hard | feasibility | grounding | context
    label: str
    ok: bool | None  # None: doesn't apply to this trip
    detail: str


class Plan(TypedDict):
    tripId: str
    status: str
    facts: list[Fact]
    question: Question | None
    trip: TripInfo
    budget: float | None
    total: float | None  # costs.total once the dates are known (live prices + estimates)
    currency: str
    days: list[Day]
    flights: Flights
    stay: Stay | None
    weather: list[Weather]
    places: list[Place]
    tips: list[str]
    hold: Hold | None
    priceDrop: PriceDrop | None
    booking: Booking | None
    errors: list[StepError]
    reply: str
    refines: list[str]
    questions: list[Question]  # all of this turn's questions (up to 3); `question` is the first
    costs: Costs | None
    headsUp: list[str]  # overrun + fixes, assumptions to confirm, visas, failed checks
    checks: list[Check]
