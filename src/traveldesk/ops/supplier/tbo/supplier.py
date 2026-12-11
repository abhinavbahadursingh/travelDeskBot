"""TBOSupplier: the older `Supplier` protocol (chat/web search, planner, watchdog, group booking)
on top of TboFlightProvider, so SUPPLIER=tbo works for existing callers.

- search: one-way and international return map 1:1. A domestic return comes back from TBO as two
  lists (two PNRs); each outbound is paired with the cheapest inbound into one Offer, and booking
  such an offer through this adapter is refused: use FlightProvider (two sessions) instead.
- price_check: re-search and re-match by airline + flight number + departure time.
- book/hold: one adult traveller, through a booking session (idempotent on the key). It books
  only if the fresh quote is not above the offer's fare; otherwise it returns "failed" with the
  new price so the caller's re-price flow asks the user.
- cancel: refused here. A TBO cancellation must show the charges and get the user's OK first
  (PostBooking.cancellation_quote → cancel).

The provider is built on first use, so `TBOSupplier()` works without credentials; every call
then raises SupplierError(code="not_configured") until TBO_* is set.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

from traveldesk.ops.supplier.base import (
    BookingResult,
    CancelResult,
    Leg,
    Offer,
    PriceQuote,
    SearchQuery,
    SearchResult,
    SupplierError,
    SupplierUnsupported,
    TravelerDetails,
    logged_call,
)
from traveldesk.ops.supplier.flight_provider import (
    Cabin,
    FlightOption,
    FlightSearch,
    FlightSearchResult,
    Gender,
    Passenger,
    PaxCounts,
    PaxKind,
    SearchLeg,
    TripShape,
)
from traveldesk.ops.supplier.tbo.research import rematch

_CABIN = {
    "economy": Cabin.ECONOMY,
    "premium_economy": Cabin.PREMIUM_ECONOMY,
    "business": Cabin.BUSINESS,
    "first": Cabin.FIRST,
}
_STATE = {
    "held": "held",
    "price_changed": "held",
    "payment_captured": "pending",
    "ticketing": "pending",
    "holding": "pending",
    "needs_manual_review": "pending",
    "ticketed": "ticketed",
    "cancel_requested": "ticketed",
    "cancelled": "cancelled",
    "released": "cancelled",
    "failed": "failed",
    "reissued": "cancelled",
}


def _ref(session_id: int) -> str:
    return f"tbo:{session_id}"


def _session_id(ref: str) -> int:
    if not ref.startswith("tbo:"):
        raise SupplierError(f"not a TBO booking reference: {ref!r}", code="bad_ref")
    return int(ref[4:])


class TBOSupplier:
    name = "tbo"
    supports_hold = True
    payment_mode = "wallet"  # TBO deducts from the prepaid agency balance (base.Prepaid)

    def __init__(self, provider=None):
        self._provider = provider

    @property
    def provider(self):
        if self._provider is None:
            from traveldesk.ops.supplier.tbo.provider import build

            self._provider = build()
        return self._provider

    def wallet_balance_paise(self, *, trace_id: str) -> int:
        return logged_call(self.name, "balance", trace_id, lambda: self.provider.balance_paise())

    # --- search ---------------------------------------------------------------------------------

    def _flight_search(self, q: SearchQuery) -> FlightSearch:
        legs = [SearchLeg(q.origin, q.destination, q.depart_date)]
        if q.return_date:
            legs.append(SearchLeg(q.destination, q.origin, q.return_date))
        return FlightSearch(
            legs=tuple(legs),
            shape=TripShape.RETURN if q.return_date else TripShape.ONE_WAY,
            pax=PaxCounts(adults=q.adults),
            cabin=_CABIN.get(q.cabin, Cabin.ECONOMY),
        )

    def search(self, q: SearchQuery, *, trace_id: str) -> SearchResult:
        def call() -> SearchResult:
            fs = self._flight_search(q)
            res = self.provider.search(fs)
            return SearchResult(
                offers=tuple(self._offers(res, q.adults)), search_id=res.trace_id or None, currency="INR"
            )

        return logged_call(self.name, "search", trace_id, call, route=f"{q.origin}-{q.destination}")

    def _offers(self, res: FlightSearchResult, adults: int) -> list[Offer]:
        if not res.inbound:
            return [self._offer(o, res, adults) for o in res.outbound]
        cheapest_ib = min(res.inbound, key=lambda o: o.fare.published_paise)
        out = []
        for ob in res.outbound:
            combo = replace(
                ob,
                legs=ob.legs + cheapest_ib.legs,
                fare=replace(
                    ob.fare, published_paise=ob.fare.published_paise + cheapest_ib.fare.published_paise
                ),
            )
            offer = self._offer(combo, res, adults)
            out.append(
                replace(
                    offer,
                    offer_id=f"{ob.result_index}|{cheapest_ib.result_index}",
                    raw={**offer.raw, "two_pnrs": True},
                )
            )
        return out

    def _offer(self, o: FlightOption, res: FlightSearchResult, adults: int) -> Offer:
        segs = o.segments
        first, last = (segs[0], segs[-1]) if segs else (None, None)
        return Offer(
            supplier=self.name,
            offer_id=o.result_index,
            search_id=res.trace_id,
            route=f"{first.origin}-{o.legs[0].segments[-1].destination}" if first else "",
            depart_at=first.depart_at if first else None,
            arrive_at=last.arrive_at if last else None,
            fare_paise=o.fare.published_paise,
            carrier=o.airline_code,
            flight_no=first.flight_no if first else None,
            refundable=None if o.conditions.refund == "unknown" else o.conditions.refund != "not_allowed",
            raw={
                "trace_id": res.trace_id,
                "result_index": o.result_index,
                "is_lcc": o.is_lcc,
                "search": res.search.to_json(),
                "created_at": res.created_at.isoformat(),
            },
            legs=tuple(Leg(segments=leg.segments, duration_s=leg.duration_s) for leg in o.legs),
            conditions=o.conditions,
            adults=adults,
        )

    def price_check(self, offer: Offer, *, trace_id: str, exact: bool = False) -> PriceQuote:
        def call() -> PriceQuote:
            fs = FlightSearch.from_json(offer.raw["search"]) if offer.raw.get("search") else None
            if fs is None:
                raise SupplierError("offer has no search to re-run", code="bad_offer")
            res = self.provider.search(fs, enrich=False)
            offers = self._offers(res, offer.adults)
            options = [_as_option(o) for o in offers]
            rm = rematch(offer.signature(), offer.fare_paise, options)
            if rm.option is None and not exact:
                want = [(c, f) for c, f, *_ in offer.signature()]
                same_numbers = [o for o in offers if [(c, f) for c, f, *_ in o.signature()] == want]
                if same_numbers:
                    best = min(same_numbers, key=lambda o: o.fare_paise)
                    return PriceQuote(True, best.fare_paise, best.depart_at, best.arrive_at, best)
            if rm.option is None:
                return PriceQuote(available=False, fare_paise=None)
            hit = next(o for o in offers if o.offer_id == rm.option.result_index)
            return PriceQuote(True, hit.fare_paise, hit.depart_at, hit.arrive_at, hit)

        return logged_call(self.name, "price_check", trace_id, call, offer_id=offer.offer_id, exact=exact)

    # --- booking -------------------------------------------------------------------------------

    def hold(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        return logged_call(
            self.name,
            "hold",
            trace_id,
            lambda: self._book(offer, traveler, idempotency_key, want_hold=True),
            key=idempotency_key,
        )

    def book(
        self, offer: Offer, traveler: TravelerDetails, *, idempotency_key: str, trace_id: str
    ) -> BookingResult:
        return logged_call(
            self.name,
            "book",
            trace_id,
            lambda: self._book(offer, traveler, idempotency_key, want_hold=False),
            key=idempotency_key,
        )

    def _book(self, offer: Offer, traveler: TravelerDetails, key: str, *, want_hold: bool) -> BookingResult:
        if offer.raw.get("two_pnrs"):
            raise SupplierUnsupported("a TBO domestic return is two bookings: book it through FlightProvider")
        if offer.adults != 1:
            raise SupplierUnsupported("this adapter books one adult; use FlightProvider for groups/families")
        p = self.provider
        q = p.booking
        pq = self.price_check(offer, trace_id=key, exact=True)
        if not pq.available or pq.offer is None:
            return BookingResult(
                state="failed", supplier_ref=None, message="The flight is no longer available."
            )
        fresh = pq.offer
        fs = FlightSearch.from_json(fresh.raw["search"])
        res = p.search(fs, enrich=False)
        option = next((o for o in res.outbound if o.result_index == fresh.offer_id), None)
        if option is None:
            return BookingResult(
                state="failed", supplier_ref=None, message="The flight is no longer available."
            )
        unit = p.booking_units(res, option)[0]
        v = q.open(idempotency_key=key, result=res, unit=unit, user_ref=traveler.slack_id, channel="supplier")
        if v.state in ("searched", "quoted"):
            v = q.quote(v.id)
            if not v.ok:
                return BookingResult(
                    state="failed", supplier_ref=_ref(v.id), message="; ".join(e.message for e in v.errors)
                )
            if (v.customer_price_paise or 0) > offer.fare_paise:
                return BookingResult(
                    state="failed",
                    supplier_ref=_ref(v.id),
                    fare_paise=v.customer_price_paise,
                    message=f"price changed to {v.customer_price_paise} paise",
                )
            pv = q.set_passengers(v.id, [_passenger(traveler)])
            if not pv.ok:
                return BookingResult(
                    state="failed", supplier_ref=_ref(v.id), message="; ".join(e.message for e in pv.errors)
                )
            q.confirm(v.id, v.customer_price_paise or 0)
            v = q.book(v.id, want_hold=want_hold)
        return self._result(v)

    def _result(self, v) -> BookingResult:
        return BookingResult(
            state=_STATE.get(v.state, "pending"),
            supplier_ref=_ref(v.id),
            pnr=v.pnr,
            fare_paise=v.customer_price_paise,
            hold_expires_at=v.last_ticket_date if v.state == "held" else None,
            message=v.message or "; ".join(e.message for e in v.errors),
        )

    def requote_hold(self, supplier_ref: str, offer: Offer, *, trace_id: str) -> BookingResult:
        raise SupplierUnsupported("TBO hold re-quote isn't built yet (release + rebook needs the user's OK)")

    def get_booking(self, supplier_ref: str, *, trace_id: str) -> BookingResult:
        return logged_call(
            self.name,
            "get_booking",
            trace_id,
            lambda: self._result(self.provider.booking.view(_session_id(supplier_ref))),
            ref=supplier_ref,
        )

    def cancel(self, supplier_ref: str, *, trace_id: str) -> CancelResult:
        raise SupplierUnsupported(
            "TBO cancellation shows the charges first: use PostBooking.cancellation_quote, then cancel"
        )


def _as_option(o: Offer) -> FlightOption:
    from traveldesk.ops.supplier.flight_provider import Money

    return FlightOption(
        result_index=o.offer_id,
        trace_id=o.search_id or "",
        is_lcc=bool(o.raw.get("is_lcc")),
        legs=o.legs,
        fare=Money(o.fare_paise),
    )


def _passenger(t: TravelerDetails) -> Passenger:
    x = t.extra or {}
    g = str(x.get("gender") or "").upper()[:1]

    def d(k: str) -> date | None:
        v = x.get(k)
        return date.fromisoformat(v) if isinstance(v, str) and v else v if isinstance(v, date) else None

    return Passenger(
        kind=PaxKind.ADULT,
        first_name=t.given_name,
        last_name=t.family_name,
        gender=Gender.MALE if g == "M" else Gender.FEMALE if g == "F" else None,
        date_of_birth=d("date_of_birth"),
        phone=t.phone,
        email=t.email,
        nationality=x.get("nationality"),
        passport_no=x.get("passport_number"),
        passport_expiry=d("passport_expiry"),
        passport_issue_date=d("passport_issue"),
        passport_issue_country=x.get("passport_country"),
        is_lead=True,
    )
