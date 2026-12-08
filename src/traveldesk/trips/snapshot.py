"""A saved trip's starting items, copied from what the planner or /book already produced.

Nothing here searches or plans: it reads the planner trip's stored plan (plan/store.py,
the same JSON GET /api/plan/<id> returns) or a /book search's offer, using the page's own
views (web/offers.card). It is a snapshot: later edits to the plan don't reach the saved trip.

Item payloads carry what the trip page shows. Private keys start with "_" (the LetsFG offer
or hotel rate the price came from) and never leave the server (service._public).
"""

from __future__ import annotations

from datetime import date
from typing import Any

from traveldesk.plan import store as plan_store
from traveldesk.web.errors import BookingError

READY = (plan_store.PLANNED, plan_store.LOCKED, plan_store.BOOKING, plan_store.BOOKED)


def _iso_date(v: Any) -> date | None:
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def from_plan(t: dict, priced_at: str) -> dict:
    """{title, destination, start_date, end_date, items}. `t` is a plan/store.py trip row."""
    if t["status"] not in READY or not t.get("plan"):
        raise BookingError(
            409, "This plan isn't ready yet. Save it once the days are shown.", code="not_ready"
        )
    plan, state = t["plan"], t.get("state") or {}
    info = plan.get("trip") or {}
    to, frm = str(info.get("to") or "").strip(), str(info.get("from") or "").strip()
    currency = plan.get("currency") or "INR"
    items: list[dict] = []

    chosen = (plan.get("flights") or {}).get("chosen")
    if chosen:
        priv = (state.get("flights") or {}).get("private") or {}
        raw = next((o for o in priv.get("offers") or [] if str(o.get("id")) == str(chosen.get("id"))), None)
        if raw is None and priv.get("split") and str(priv["split"].get("id")) == str(chosen.get("id")):
            raw = priv["split"]
        items.append(
            {
                "type": "flight",
                "day": 1,
                "payload": {
                    "title": chosen.get("name") or "Flight",
                    "sub": chosen.get("sub") or "",
                    "price": chosen.get("price"),
                    "currency": chosen.get("currency") or currency,
                    "bags": chosen.get("bags") or "",
                    "out": chosen.get("out"),
                    "back": chosen.get("back"),
                    "priced_at": priced_at,
                    "_offer": raw,
                    "_offer_id": chosen.get("id"),
                },
            }
        )
    stay = plan.get("stay")
    if stay:
        items.append(
            {
                "type": "hotel",
                "day": 1,
                "payload": {
                    "title": stay.get("name") or "Stay",
                    "sub": stay.get("sub") or "",
                    "price": stay.get("price"),
                    "currency": stay.get("currency") or currency,
                    "nights": stay.get("nights"),
                    "stars": stay.get("stars"),
                    "rating": stay.get("rating"),
                    "priced_at": priced_at,
                    "_rate": (state.get("stay") or {}).get("rate"),
                },
            }
        )
    for n, day in enumerate(plan.get("days") or [], start=1):
        for it in day.get("items") or []:
            # Flight and hotel lines in the days are the two items above.
            if it.get("type") != "place":
                continue
            items.append(
                {
                    "type": "activity",
                    "day": min(n, 366),
                    "payload": {
                        "title": it.get("title") or "",
                        "sub": it.get("sub") or "",
                        "time": it.get("time") or "",
                        "date": day.get("date") or "",
                        "kind": it.get("kind") or "",
                        "minutes": it.get("minutes"),
                        "lat": it.get("lat"),
                        "lng": it.get("lng"),
                    },
                }
            )
    title = f"{to} trip" if to else "Saved trip"
    if frm and to:
        title = f"{frm} → {to}"
    return {
        "title": title[:200],
        "destination": to[:120],
        "start_date": _iso_date(info.get("start")),
        "end_date": _iso_date(info.get("end")),
        "items": items,
    }


def from_search(job, offer_id: str, priced_at: str) -> dict:
    """{title, destination, start_date, end_date, items} for one /book offer. `job` is a
    web/searches.Search the caller has checked belongs to this user."""
    from traveldesk.web import offers as offer_logic

    if job.status != "ok":
        raise BookingError(409, "This search has no flights to save.", code="no_offers")
    if job.is_split(offer_id):
        card, raw = offer_logic.split_card(job.split), job.split
    else:
        raw = job.offer(offer_id)
        if raw is None:
            raise BookingError(
                404, "That flight isn't in this search any more. Search again.", code="no_offer"
            )
        card = offer_logic.card(raw)
    t = job.route.get("trip") or {}
    start = _iso_date(t.get("depart_date") or t.get("date_from"))
    end = _iso_date(t.get("return_date") or t.get("return_from"))
    origin, dest = card.get("origin") or "", card.get("destination") or ""
    item = {
        "type": "flight",
        "day": 1,
        "payload": {
            "title": card.get("airline") or "Flight",
            "sub": f"{origin} {card.get('dep') or ''} → {dest} {card.get('arr') or ''}".strip()
            + (f" · {card['duration']}" if card.get("duration") else ""),
            "price": card.get("price"),
            "currency": card.get("currency") or "INR",
            "bags": card.get("bags") or "",
            "depart_at": card.get("depart_at"),
            "return_leg": card.get("return_leg"),
            "priced_at": priced_at,
            "_offer": raw,
            "_offer_id": str(offer_id),
            "_search_id": job.search_id,
        },
    }
    return {
        "title": (f"{origin} → {dest}" if origin and dest else "Saved flight")[:200],
        "destination": dest[:120],
        "start_date": start,
        "end_date": end,
        "items": [item],
    }
