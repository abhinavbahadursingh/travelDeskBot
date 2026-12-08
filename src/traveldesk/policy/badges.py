"""Badges: each flight and hotel shown gets `policy` (the evaluation, or None with no policy).

Always worked out from the raw LetsFG offer the server kept, when the page asks, so a changed
policy shows on the next poll without searching again. One place per surface:

  search_cards   /book results (Search.to_json)
  plan           the planner's flight + alternatives, stay + its out-of-policy alternative
  trip_item      a saved trip's flight or hotel item
  hotel_rooms    the hotel details popup, per room
"""

from __future__ import annotations

from traveldesk.policy import service


def summary() -> dict | None:
    """What the page needs besides the badges: the mode (for the reason dialog) and version."""
    snap = service.live()
    if not snap or snap["mode"] == "off":
        return None
    return {"mode": snap["mode"], "version": snap["version"], "policy_id": snap["id"], "min_reason": 10}


def search_cards(cards: list[dict], offers: list[dict], split: dict | None, user: str) -> None:
    """Add `policy` to each card of a /book search, by offer id."""
    if not cards or not service.live():
        return
    raw = {str(o.get("id")): o for o in offers or []}
    if split:
        raw[str(split["id"])] = split
    seen: dict[str, dict | None] = {}
    for c in cards:
        cid = str(c.get("id"))
        if cid not in seen:
            seen[cid] = service.flight(raw.get(cid), user, pax=service.FARE_PAX) if cid in raw else None
        c["policy"] = seen[cid]


def _nights(u: dict) -> int | None:
    from datetime import date

    try:
        return (date.fromisoformat(u["end_date"]) - date.fromisoformat(u["start_date"])).days
    except (KeyError, TypeError, ValueError):
        return None


def plan(plan: dict, state: dict, user: str | None, known_offers: dict[str, dict]) -> dict:
    """The planner's plan with badges; `known_offers` = service._known_offers(state). Always
    worked out again, so a stored plan never keeps a badge from an older policy."""
    p = {**plan, "policy": summary()}
    on = p["policy"] is not None
    u = state.get("understanding") or {}
    flights = plan.get("flights") or {}

    def badge(view: dict | None) -> dict | None:
        if not view:
            return view
        raw = known_offers.get(str(view.get("id"))) if on else None
        return {**view, "policy": service.flight(raw, user, pax=service.FARE_PAX) if raw else None}

    if flights.get("chosen") or flights.get("alternatives"):
        p["flights"] = {
            **flights,
            "chosen": badge(flights.get("chosen")),
            "alternatives": [badge(a) for a in flights.get("alternatives") or []],
        }
    stay_state = state.get("stay") or {}
    nights, city = _nights(u), u.get("destination_city")
    if plan.get("stay"):
        ev = service.rate(stay_state.get("rate"), user, nights=nights, city=city) if on else None
        p["stay"] = {**plan["stay"], "policy": ev}
    alt = stay_state.get("policy_alt") or {}
    p["stayAlternatives"] = (
        [{**alt["view"], "policy": service.rate(alt["rate"], user, nights=nights, city=city)}]
        if on and alt.get("rate") and alt.get("view")
        else []
    )
    return p


def trip_item(
    item_type: str, payload: dict | None, owner: str, *, nights: int | None, city: str | None
) -> dict | None:
    """A saved trip's flight or hotel item, checked for the trip's owner (who books it)."""
    payload = payload or {}
    if item_type == "flight" and payload.get("_offer"):
        return service.flight(payload["_offer"], owner, pax=service.FARE_PAX)
    if item_type == "hotel" and payload.get("_rate"):
        n = payload.get("nights") if isinstance(payload.get("nights"), int) else nights
        return service.rate(payload["_rate"], owner, nights=n, city=city)
    return None


def hotel_rooms(details: dict, rate: dict, user: str | None, *, city: str | None) -> dict:
    """The popup's shape with `policy` on each room and on the hotel (its cheapest room)."""
    if not service.live():
        return details
    hotel = rate.get("hotel") or {}
    nights = details.get("nights")
    rooms = [
        {
            **room,
            "policy": service.stay(
                _room_offer(room), hotel, user, nights=nights, city=city, rooms=rate.get("rooms")
            ),
        }
        for room in details.get("rooms") or []
    ]
    return {**details, "rooms": rooms, "policy": rooms[0]["policy"] if rooms else None}


def _room_offer(room: dict) -> dict:
    """The popup's room back into the fields the check reads."""
    return {
        "price": room.get("price_total"),
        "currency": room.get("currency"),
        "refundable": room.get("refundable"),
    }
