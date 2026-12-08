"""The travel policy for a pick record (the dict a booking row's `details` keeps).

A pick keeps its raw LetsFG offer in `policy_offer` (web/offers.pick_record and the Slack
agent's pick), and two tickets keep one per leg, so the check at Confirm works from the
server's own copy of the offer, never from what a page or card showed.
"""

from __future__ import annotations

from traveldesk.policy import service


def raw_offer(picked: dict) -> dict | None:
    legs = picked.get("legs") or []
    if len(legs) == 2 and all(isinstance(leg.get("policy_offer"), dict) for leg in legs):
        return {"id": "split", "outbound": legs[0]["policy_offer"], "return": legs[1]["policy_offer"]}
    raw = picked.get("policy_offer")
    return raw if isinstance(raw, dict) else None


def evaluate(picked: dict, user: str | None) -> dict | None:
    """None when no policy applies. A pick without its offer is "unknown", never "in"."""
    raw = raw_offer(picked)
    pax = service.FARE_PAX  # a LetsFG fare is for one adult, whatever was asked for
    price = None
    if raw and not picked.get("legs") and isinstance(picked.get("price"), (int, float)):
        kept = raw.get("price_total", raw.get("price"))
        if isinstance(kept, (int, float)) and abs(float(kept) - float(picked["price"])) > 0.5:
            price = float(picked["price"])  # re-priced after the search: check the new fare
    return service.flight(raw or {}, user, pax=pax, price=price)


def summary(picked: dict) -> str:
    return str(picked.get("summary") or "").replace("\n", " · ")[:300]
