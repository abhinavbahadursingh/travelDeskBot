"""`/traveldesk share <trip>`: a viewer link to one of your saved trips, shown only to you
(ephemeral) so you can copy it to your companions. <trip> is the trip's id or part of its
title or destination; empty = your latest saved trip. Link defaults: viewer, 7 days."""

from __future__ import annotations

import logging

from traveldesk.trips import service
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.slack.share")

_ICON = {"flight": ":airplane:", "hotel": ":hotel:", "activity": ":round_pushpin:", "note": ":memo:"}


def _money(v, currency: str | None) -> str:
    if not isinstance(v, (int, float)):
        return ""
    return f"₹{v:,.0f}" if (currency or "INR") == "INR" else f"{currency} {v:,.0f}"


def summary(trip: dict, link: dict) -> str:
    dates = " – ".join(d for d in (trip.get("start_date"), trip.get("end_date")) if d)
    head = " · ".join(x for x in (f"*{trip['title']}*", trip.get("destination"), dates) if x)
    lines = [head]
    for it in [i for i in trip["items"] if i["type"] in ("flight", "hotel")][:4]:
        p = it["payload"]
        price = _money(p.get("price"), p.get("currency"))
        lines.append(f"{_ICON[it['type']]} {p.get('title') or ''}" + (f" · {price}" if price else ""))
    acts = sum(1 for i in trip["items"] if i["type"] == "activity")
    if acts:
        lines.append(f":round_pushpin: {acts} activities over the days")
    url = link["url"]
    lines.append(f"View-only link, expires {link['expires_at'][:10]}: {url}")
    if url.startswith("/"):
        lines.append("_DASHBOARD_URL isn't set, so add the web page's address in front of the link._")
    lines.append("Copy it to your companions. They can see the trip and join after signing in.")
    return "\n".join(lines)


def reply(user: str, query: str) -> str:
    trips = service.find_owned(user, query)
    if not trips:
        return (
            "No saved trip of yours matches that. Save one first with *Save trip* on the planner or "
            "/book page, then `/traveldesk share <trip>`."
        )
    if len(trips) > 1:
        names = "\n".join(f"• `{t.id}` {t.title}" for t in trips[:5])
        return f"Several of your trips match:\n{names}\nUse `/traveldesk share <id>`."
    try:
        link = service.create_link(trips[0].id, user, {})
        return summary(service.get(trips[0].id, user), link)
    except BookingError as e:
        return f":warning: {e.message}"
