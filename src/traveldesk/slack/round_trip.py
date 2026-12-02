"""Slack messages for round trips: the "when are you back?" question, the trip line
on the confirmation card, the auto-book countdown, the return-leg failure
choices and the two-ticket message. Text and Block Kit only; slack.app does the
posting and handles the buttons."""

from __future__ import annotations

import json
from datetime import date, timedelta

from traveldesk.booking import trip

# action_ids (handled in slack.app)
ONE_WAY = "trip_one_way"
PLUS_DAYS = "trip_plus_days"
PICK_DATE = "trip_pick_date"
AUTO_EDIT = "auto_book_edit"
RETRY_RETURN = "rt_retry_return"
ALT_RETURN = "rt_alt_return"
CANCEL_OUTBOUND = "rt_cancel_outbound"


def _value(**kw) -> str:
    return json.dumps(kw)


def _day(iso: str | None) -> str:
    try:
        d = date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):
        return str(iso or "?")
    return f"{d.day} {d:%b}"


def return_question_blocks(row_id: int, message: str, depart: str | None) -> list:
    """Round trip asked for, return day unknown: One-way / +2d / +3d / Pick date."""
    picker = {
        "type": "datepicker",
        "action_id": PICK_DATE,
        "placeholder": {"type": "plain_text", "text": "Pick return date"},
    }
    try:
        dep = date.fromisoformat(str(depart)[:10])
        picker["initial_date"] = (dep + timedelta(days=1)).isoformat()
        plus = [
            (2, f"+2 days ({_day((dep + timedelta(days=2)).isoformat())})"),
            (3, f"+3 days ({_day((dep + timedelta(days=3)).isoformat())})"),
        ]
    except (TypeError, ValueError):
        plus = [(2, "+2 days"), (3, "+3 days")]
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": f":leftwards_arrow_with_hook: {message}"}},
        {
            "type": "actions",
            "block_id": f"trip_return_{row_id}",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "One-way"},
                    "action_id": ONE_WAY,
                    "value": _value(row=row_id),
                },
                *[
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": label},
                        "action_id": f"{PLUS_DAYS}_{n}",
                        "value": _value(row=row_id, days=n),
                    }
                    for n, label in plus
                ],
                {**picker, "action_id": PICK_DATE},
            ],
        },
        {
            "type": "context",
            "elements": [
                {"type": "mrkdwn", "text": "Or reply in this thread, e.g. _back on the 15th evening_."}
            ],
        },
    ]


def trip_line(picked: dict) -> str | None:
    """'Round trip DEL⇄BOM 12→15 Dec · back evening' for the card; None for one way."""
    t = picked.get("trip") or {}
    if t.get("trip_type") != trip.ROUND_TRIP or not t.get("return_date"):
        return None
    dep, ret = date.fromisoformat(t["depart_date"]), date.fromisoformat(t["return_date"])
    days = (
        f"{dep.day}→{ret.day} {ret:%b}"
        if dep.month == ret.month
        else f"{_day(t['depart_date'])}→{_day(t['return_date'])}"
    )
    line = f"Round trip {picked.get('origin')}⇄{picked.get('destination')} {days}"
    if t.get("return_time_pref") not in (None, "any"):
        line += f" · back {t['return_time_pref']}"
    return line


def fare_choice_text(picked: dict, money) -> str | None:
    """Why this fare: both prices, so the traveller sees what was compared."""
    fc = picked.get("fare_choice") or {}
    rt, split, cur = fc.get("round_trip_price"), fc.get("split_price"), fc.get("currency")
    if fc.get("winner") == "split":
        return (
            f"Two one-way tickets {money(split, cur)} instead of the round-trip fare "
            f"{money(rt, cur) if rt is not None else '(none found)'}. They are booked one after the other: "
            "the return only once the outbound ticket is issued. If the return can't be booked, "
            "I'll ask you what to do."
        )
    if split is not None and rt is not None:
        return (
            f"Round-trip fare {money(rt, cur)} · two one-way tickets would be {money(split, cur)}. "
            "One ticket kept: the saving is under the minimum for booking two."
        )
    return None


def auto_book_text(seconds: int, line: str | None) -> str:
    what = line or "This booking"
    return f":hourglass_flowing_sand: {what}, booking in {seconds}s — press *Edit* to stop, or *Cancel*."


def auto_book_buttons(row_id: int) -> list:
    v = _value(row=row_id)
    return [
        {
            "type": "button",
            "text": {"type": "plain_text", "text": "Edit"},
            "action_id": AUTO_EDIT,
            "value": v,
        },
        {
            "type": "button",
            "style": "danger",
            "text": {"type": "plain_text", "text": "Cancel"},
            "action_id": "cancel_booking",
            "value": v,
        },
    ]


def return_failed_blocks(ret_row_id: int, outbound: dict, reason: str) -> list:
    """The outbound is ticketed but the return wasn't booked: never a silent success."""
    pnr = outbound.get("pnr") or "?"
    text = (
        f":warning: *Your outbound ticket is booked (PNR {pnr}) but the return flight was not.*\n"
        f"{reason}\nWhat should I do?"
    )
    v = _value(row=ret_row_id)
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}},
        {
            "type": "actions",
            "block_id": f"rt_return_failed_{ret_row_id}",
            "elements": [
                {
                    "type": "button",
                    "style": "primary",
                    "text": {"type": "plain_text", "text": "Retry return"},
                    "action_id": RETRY_RETURN,
                    "value": v,
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Find another return flight"},
                    "action_id": ALT_RETURN,
                    "value": v,
                },
                {
                    "type": "button",
                    "style": "danger",
                    "text": {"type": "plain_text", "text": "Cancel outbound (alerts ops)"},
                    "action_id": CANCEL_OUTBOUND,
                    "value": v,
                    "confirm": {
                        "title": {"type": "plain_text", "text": "Alert ops to cancel?"},
                        "text": {
                            "type": "mrkdwn",
                            "text": f"Nothing is cancelled automatically. The travel desk is asked to cancel PNR {pnr} for you; refund and fees follow the fare rules.",
                        },
                        "confirm": {"type": "plain_text", "text": "Alert ops"},
                        "deny": {"type": "plain_text", "text": "Back"},
                    },
                },
            ],
        },
    ]


def _leg_lines(label: str, row: dict, st: dict, details: dict) -> list[str]:
    lines = [
        f"*{label}* — {details.get('summary') or '?'}",
        f"PNR: *{st.get('pnr') or row.get('pnr') or '?'}*",
    ]
    if st.get("ticket_url"):
        lines.append(f"Ticket: {st['ticket_url']}")
    return lines


def both_tickets_text(
    out_row: dict, out_st: dict, out_details: dict, ret_row: dict, ret_st: dict, ret_details: dict, money
) -> str:
    """One message with both tickets, each leg labelled."""
    total = None
    try:
        total = float(out_row.get("charged_amount") or out_details.get("price") or 0) + float(
            ret_st.get("charged_amount") or ret_st.get("total") or ret_details.get("price") or 0
        )
    except (TypeError, ValueError):
        pass
    cur = ret_st.get("currency") or ret_details.get("currency") or out_details.get("currency")
    parts = [":ticket: *Both tickets issued!*", ""]
    parts += _leg_lines(
        f"Outbound {out_details.get('origin', '')} → {out_details.get('destination', '')}",
        out_row,
        out_st,
        out_details,
    )
    parts.append("")
    parts += _leg_lines(
        f"Return {ret_details.get('origin', '')} → {ret_details.get('destination', '')}",
        ret_row,
        ret_st,
        ret_details,
    )
    if total:
        parts += ["", f"Total for both: {money(total, cur)}"]
    return "\n".join(parts)
