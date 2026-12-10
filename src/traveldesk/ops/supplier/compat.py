"""TEMPORARY bridge: a neutral Offer → the LetsFG-shaped offer dict the legacy readers expect.

The readers that still take LetsFG dicts are booking/flight_scope, booking/fare_choice,
web/offers, policy/evaluate, agents/claude_agent and trips/snapshot. Each one moves to the
neutral fields (Offer.legs / Offer.conditions / fare_paise / adults); when none is left,
delete this file.

Rules:
- A LetsFG offer that still has its `raw` is returned unchanged (that dict *is* the shape),
  except that a search for 2+ adults gets its price keys divided down to one adult's fare.
- Anything else is rebuilt with LetsFG's keys and values. `price` / `price_total` are rupees
  for ONE adult (fare_paise / adults / 100): the legacy readers treat a LetsFG price as one
  adult's fare (policy/service.FARE_PAX, plan/costs).
- Conditions the supplier didn't give ("unknown") are left out, not written as "unknown":
  web/offers._fare_rules reads any refund text as a rule and would show "Non-refundable".
- `_supplier` and `_search_id` say where the offer came from (underscore keys are private).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from traveldesk.ops.supplier.base import (
    FareConditions,
    Leg,
    Offer,
    SearchQuery,
    Segment,
    Supplier,
    SupplierError,
    new_trace_id,
)


def _local(s: Segment, side: str) -> str:
    """The segment's airport-local time as LetsFG writes it ("YYYY-MM-DDTHH:MM:SS").

    Uses depart_local/arrive_local; without them, converts the UTC time to the airport's
    zone (flight_scope.airport_tz). Empty when neither is known."""
    given = s.depart_local if side == "dep" else s.arrive_local
    if given:
        return given
    at = s.depart_at if side == "dep" else s.arrive_at
    if at is None:
        return ""
    from traveldesk.booking import flight_scope

    tz = flight_scope.airport_tz(s.origin if side == "dep" else s.destination)
    return at.astimezone(tz).replace(tzinfo=None).isoformat(timespec="seconds") if tz else ""


def _segment(s: Segment) -> dict[str, Any]:
    return {
        "airline": s.carrier or "",
        "airline_name": s.carrier_name or "",
        "flight_no": s.flight_no or "",
        "origin": s.origin,
        "destination": s.destination,
        "departure": _local(s, "dep"),
        "arrival": _local(s, "arr"),
        "duration_seconds": s.duration_s,
        "cabin_class": s.cabin or "",
        **({"origin_city": s.origin_city} if s.origin_city else {}),
        **({"destination_city": s.destination_city} if s.destination_city else {}),
    }


def _leg(leg: Leg) -> dict[str, Any]:
    return {
        "segments": [_segment(s) for s in leg.segments],
        "total_duration_seconds": leg.duration_s,
        "stopovers": leg.stops,
    }


def _rupees(paise: int | None) -> float | None:
    return paise / 100 if paise is not None else None


def _conditions(c: FareConditions) -> dict[str, Any]:
    out: dict[str, Any] = {
        "refund_before_departure": c.refund,
        "change_before_departure": c.change,
        "refund_penalty_amount": _rupees(c.refund_penalty_paise),
        "change_penalty_amount": _rupees(c.change_fee_paise),
        "checked_bag": c.checked_bag,
        "carry_on": c.carry_on,
        "fare_family": c.fare_family,
        "self_transfer": "self_transfer" if c.self_transfer else None,
        "seller_label": c.seller,
    }
    return {k: v for k, v in out.items() if v not in (None, "unknown")}


def as_offer_dict(offer: Offer) -> dict[str, Any]:
    """The LetsFG-shaped dict for `offer` (see the module docstring)."""
    adults = max(1, int(offer.adults or 1))
    if offer.supplier == "letsfg" and offer.raw:
        if adults == 1:
            return offer.raw
        # LetsFG's price is for the whole party searched: one adult's share in each price key.
        one = offer.fare_paise / adults / 100
        return {**offer.raw, **{k: one for k in ("price", "price_total") if k in offer.raw}}
    if len(offer.legs) > 2:
        raise ValueError("a multi-city offer has no LetsFG outbound/inbound shape")
    price = offer.fare_paise / adults / 100
    segs = offer.segments
    out: dict[str, Any] = {
        "id": offer.offer_id,
        "price": price,
        "price_total": price,
        "currency": offer.currency,
        "owner_airline": offer.carrier or (segs[0].carrier if segs else None) or "",
        "conditions": _conditions(offer.conditions),
        "_supplier": offer.supplier,
        "_search_id": offer.search_id,
    }
    for key, leg in zip(("outbound", "inbound"), offer.legs, strict=False):
        out[key] = _leg(leg)
    return out


def search_dict(q: SearchQuery, *, supplier: Supplier | None = None) -> dict[str, Any]:
    """get_supplier().search(q) as the dict letsfg_rest.search_flights returned, for the callers
    that still read that dict (agents/claude_agent, web/searches, slack/app, plan/service).

    ok:     {"status": "ok", "search_id", "offers": [as_offer_dict(o) ...], "currency"}
    failed: {"status": "failed" | <the error code>, "allowance"?: True, "message", "http_status"?}
            ("allowance" → status "failed" + allowance=True, as LetsFG's 402/429 answer was;
            http_status is what fare_choice.note_search reads to pause split searches).
    """
    from traveldesk.ops.supplier import get_supplier

    s = supplier or get_supplier()
    try:
        res = s.search(q, trace_id=new_trace_id())
    except SupplierError as e:
        out: dict[str, Any] = {"status": "failed" if e.code in ("allowance", "error") else e.code}
        if e.code == "allowance":
            out["allowance"] = True
        out["message"] = str(e)
        if e.http_status is not None:
            out["http_status"] = e.http_status
        return out
    return {
        "status": "ok",
        "search_id": getattr(res, "search_id", None),
        "offers": [as_offer_dict(o) for o in res],
        "currency": getattr(res, "currency", None) or "INR",
    }


def search_flights(
    origin: str, destination: str, date_from: str, *, return_from: str | None = None, adults: int = 1
) -> dict[str, Any]:
    """search_dict with letsfg_rest.search_flights' arguments (ISO dates), economy class."""
    q = SearchQuery(
        origin=origin,
        destination=destination,
        depart_date=date.fromisoformat(date_from),
        return_date=date.fromisoformat(return_from) if return_from else None,
        adults=max(1, int(adults or 1)),
    )
    return search_dict(q)
