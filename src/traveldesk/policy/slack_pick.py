"""Slack's automatic pick under the travel policy.

The agent picks by the company rule (BOOKING_RULE). Then:
  * its pick is in policy                 → keep it (and it may auto-book)
  * another offer is in policy            → switch to the best in-policy one (the /book page's
                                            "best value" among them), saying why on the card
  * nothing is in policy                  → no card: the top 3 options with their violations,
                                            and the traveller picks one (status policy_choice)
Deterministic: no model is asked again.
"""

from __future__ import annotations

from traveldesk.policy import picks, service
from traveldesk.web import offers as offer_logic

MAX_OPTIONS = 3


def _pick_for(offer: dict, route: dict, picked: dict, n_offers: int) -> dict | None:
    """A pick record for `offer` from the combined search the agent saw, or None without its id."""
    if not route.get("search_id") or not route.get("origin"):
        return None
    rec = offer_logic.pick_record(
        {
            "origin": route["origin"],
            "destination": route["destination"],
            "date_from": route.get("depart_date"),
            "return_from": route.get("return_from"),
            "passengers": picked.get("passengers_requested") or route.get("passengers") or 1,
            "trip": route.get("trip") or picked.get("trip") or {},
        },
        route["search_id"],
        offer,
        offers_found=picked.get("offers_found") or n_offers,
    )
    keep = {k: picked[k] for k in ("provider", "model", "offers_shown", "overridden") if k in picked}
    return {**rec, **keep, "currency": offer.get("currency") or route.get("currency") or rec["currency"]}


def _why(ev: dict | None) -> str:
    if not ev:
        return ""
    msgs = [v["message"] for v in ev.get("violations") or []] or [
        u["message"] for u in ev.get("unchecked") or []
    ]
    return "; ".join(msgs)


def choose(picked: dict, offers: list[dict], route: dict, user: str) -> dict:
    """{"action": "keep" | "switch" | "ask", "picked": pick (keep/switch), "options": [pick] (ask)}.
    Every pick returned carries `policy` (its evaluation)."""
    ev = picks.evaluate(picked, user)
    if ev is None:
        return {"action": "keep", "picked": picked}
    picked = {**picked, "policy": ev}
    if ev["status"] == "in":
        return {"action": "keep", "picked": picked}
    rated = [(o, service.flight(o, user, pax=service.FARE_PAX)) for o in offers if isinstance(o, dict)]
    inside = [o for o, e in rated if e and e["status"] == "in"]
    if inside:
        best = offer_logic.rank(inside)[0][1]
        new = _pick_for(best, route, picked, len(offers))
        if new is not None:
            new["policy"] = next(e for o, e in rated if o is best)
            new["notice"] = (
                ":white_check_mark: *In policy:* switched to the best in-policy flight. "
                f"The first pick ({picks.summary(picked)}) is out of the travel policy: {_why(ev)}."
            )
            return {"action": "switch", "picked": new}
    # Nothing in policy: the agent's pick first, then the top offers, up to 3.
    options = [picked]
    by_id = {str(picked.get("offer_id"))} if picked.get("offer_id") else set()
    for _, o in offer_logic.top_offers(offers, MAX_OPTIONS + 1):
        if len(options) >= MAX_OPTIONS:
            break
        if str(o.get("id")) in by_id:
            continue
        rec = _pick_for(o, route, picked, len(offers))
        if rec is None:
            break
        rec["policy"] = service.flight(o, user, pax=service.FARE_PAX)
        options.append(rec)
        by_id.add(str(o.get("id")))
    return {"action": "ask", "options": options}


def option_lines(options: list[dict], money) -> list[str]:
    """One mrkdwn line per option: summary, price, badge and reasons."""
    out = []
    for i, o in enumerate(options, 1):
        ev = o.get("policy") or {}
        badge = {"in": "In policy", "out": "Out of policy", "unknown": "Can't check"}.get(
            ev.get("status"), ""
        )
        why = _why(ev)
        out.append(
            f"*{i}.* {picks.summary(o)} · {money(o.get('price'), o.get('currency'))}"
            + (f"\n      _{badge}{': ' + why if why else ''}_" if badge else "")
        )
    return out
