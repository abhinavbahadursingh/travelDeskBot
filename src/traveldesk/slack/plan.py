"""Slack side of the trip planner: `/traveldesk plan <trip>` (or a DM starting
with "plan") creates a trip through the same services as the /plan page;
a reply in that trip's thread answers its question or changes the plan.
Holding and booking happen on the page (the link is in the thread)."""

from __future__ import annotations

import logging

from traveldesk.plan import service, store
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.slack.plan")


def _link(trip_id: str) -> str | None:
    try:
        from traveldesk.ops.settings import get_settings

        base = get_settings().dashboard_url
    except Exception:  # noqa: BLE001 — no ops settings: no link
        base = ""
    return f"{base.rstrip('/')}/plan/{trip_id}" if base else None


def _money(v) -> str:
    return f"₹{v:,.0f}" if isinstance(v, (int, float)) else "—"


def summary(t: dict) -> str:
    """The outcome of a planning run, for the trip's thread: the web page's order
    (summary, heads-up, flight, stay, costs), as compact bullets."""
    plan = t.get("plan") or {}
    if t["status"] == store.QUESTION and plan.get("question"):
        qs = plan.get("questions") or [plan["question"]]
        lines = []
        for q in qs:
            opts = f" _{' · '.join(q['options'])}_" if q.get("options") else ""
            lines.append(f":question: {q['text']}{opts}")
        return "\n".join(lines) + "\nReply in this thread."
    if t["status"] not in (store.PLANNED,) or not plan:
        return ":warning: Couldn't plan this trip. Reply in this thread to try again, or start a new one."
    trip, lines = plan["trip"], []
    pax = trip.get("pax") or 1
    lines.append(
        f"*{trip['from']} → {trip['to']}* · {trip.get('start') or ''} – {trip.get('end') or ''}"
        + (f" · {pax} travellers" if pax > 1 else "")
    )
    for h in plan.get("headsUp") or []:
        lines.append(f":warning: {h}")
    if chosen := plan["flights"].get("chosen"):
        lines.append(f":airplane: {chosen['name']} · {chosen['sub']} · {_money(chosen['price'])}")
    if stay := plan.get("stay"):
        lines.append(f":hotel: {stay['name']} · {stay.get('nights') or '?'} nights · {_money(stay['price'])}")
    costs = plan.get("costs")
    if costs:
        parts = [
            f"{ln['item']} {'~' if ln['estimate'] else ''}{_money(ln['total'])}" for ln in costs["lines"]
        ]
        lines.append("• " + " · ".join(parts) + "  _(~ = estimate)_")
    total = f"Total {_money(plan['total'])}" if plan.get("total") is not None else ""
    if total and costs and pax > 1:
        total += f" ({_money(costs['perPerson'])} each)"
    if plan.get("budget"):
        total += f" · budget {_money(plan['budget'])}"
    if total:
        lines.append(total)
    for e in plan.get("errors") or []:
        lines.append(f":warning: {e['message']}")
    if plan.get("reply"):
        lines.append(f"_{plan['reply']}_")
    link = _link(t["id"])
    lines.append(
        (f"<{link}|Open the plan> to see the days, hold or book. " if link else "")
        + "Reply in this thread to change it (e.g. `cheaper flight`)."
    )
    return "\n".join(lines)


def _poster(client, channel: str, ts: str):
    def post(t: dict) -> None:
        client.chat_postMessage(channel=channel, thread_ts=ts, text=summary(t))

    return post


def start(client, user: str, text: str, dm: str) -> None:
    if not text:
        client.chat_postMessage(
            channel=dm,
            text="Tell me the trip, e.g. `/traveldesk plan 3 days in Goa from Mumbai for two, under 40k`.",
        )
        return
    ts = client.chat_postMessage(channel=dm, text=f":world_map: Planning *{text}*…")["ts"]
    try:
        service.start(user, text, source="slack", slack=(dm, ts), on_done=_poster(client, dm, ts))
    except BookingError as e:
        client.chat_postMessage(channel=dm, thread_ts=ts, text=f":warning: {e.message}")


def reply_in_thread(client, user: str, channel: str, thread_ts: str, text: str) -> bool:
    """A thread reply under a planned trip: answer or refine. False if the thread isn't a trip."""
    t = store.by_slack_thread(user, channel, thread_ts)
    if not t:
        return False
    try:
        service.refine(t["id"], user, text, on_done=_poster(client, channel, thread_ts))
        client.chat_postMessage(
            channel=channel, thread_ts=thread_ts, text=f"Got it: “{text}”. Updating the plan…"
        )
    except BookingError as e:
        client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=f":warning: {e.message}")
    return True
