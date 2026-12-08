"""Travel policy in Slack: the card's badge line, the check at Confirm (with the reason modal),
and the "nothing is in policy" options message. The handlers live in slack/app.py.

The check at Confirm evaluates the booking row's own copy of the offer (policy/picks.py) against
the live policy, every time: what the card showed is never trusted.
"""

from __future__ import annotations

import json
import logging

from traveldesk.policy import guard, picks, service
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.slack.policy")

REASON_CALLBACK = "policy_reason"
CHOOSE_ACTION = "policy_choose"
_BADGE = {
    "in": ":large_green_circle: In policy",
    "out": ":red_circle: Out of policy",
    "unknown": ":white_circle: Can't check",
}


def badge_text(ev: dict | None) -> str | None:
    """ "🟢 In policy" / "🔴 Out of policy: Fare ₹14,200 > ₹10,000 cap" / None with no policy."""
    if not ev:
        return None
    text = _BADGE.get(ev["status"], "")
    why = [v["message"] for v in ev.get("violations") or []] or [
        u["message"] for u in ev.get("unchecked") or []
    ]
    if ev["status"] != "in" and why:
        text += ": " + "; ".join(why)
    if ev.get("preferred"):
        text += " · Preferred"
    return text


def card_line(picked: dict, user: str) -> str | None:
    """The confirmation card's policy line, worked out now."""
    return badge_text(picks.evaluate(picked, user))


def reason_modal(row_id: int, ev: dict) -> dict:
    why = "\n".join(f"• {m}" for m in guard.messages(ev))
    return {
        "type": "modal",
        "callback_id": REASON_CALLBACK,
        "private_metadata": json.dumps({"row": row_id}),
        "title": {"type": "plain_text", "text": "Out of policy"},
        "submit": {"type": "plain_text", "text": "Continue"},
        "close": {"type": "plain_text", "text": "Back"},
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*This flight is out of the travel policy:*\n{why}"},
            },
            {
                "type": "input",
                "block_id": "reason",
                "element": {
                    "type": "plain_text_input",
                    "action_id": "value",
                    "multiline": True,
                    "min_length": guard.MIN_REASON,
                    "max_length": guard.MAX_REASON,
                },
                "label": {"type": "plain_text", "text": "Why is it needed?"},
                "hint": {
                    "type": "plain_text",
                    "text": f"At least {guard.MIN_REASON} characters. Your admin sees it.",
                },
            },
        ],
    }


def submitted_reason(view: dict) -> str:
    values = ((view.get("state") or {}).get("values") or {}).get("reason") or {}
    return guard.clean_reason((values.get("value") or {}).get("value"))


def check_row(client, row: dict, actor: str, trigger_id: str | None, dm) -> tuple[bool, dict | None]:
    """Before a Confirm goes ahead. (True, evaluation) to book; (False, None) when refused or a
    reason was asked for (the reason modal, or a DM without a trigger)."""
    picked = json.loads(row["details"] or "{}")
    ev = picks.evaluate(picked, actor)
    try:
        warning = guard.check(ev, picked.get("policy_reason"), what="This flight")
    except BookingError as e:
        code = e.extra.get("code")
        if code == guard.BLOCKED:
            dm(client, actor, f":no_entry: {e.message} Search again for an in-policy flight.")
            return False, None
        if trigger_id:
            try:
                client.views_open(trigger_id=trigger_id, view=reason_modal(row["id"], e.extra["policy"]))
                return False, None
            except Exception as ex:  # noqa: BLE001
                log.warning("could not open the policy reason modal: %s", type(ex).__name__)
        dm(client, actor, f":warning: {e.message} Press Confirm again to give the reason.")
        return False, None
    if warning:
        dm(client, actor, f":warning: {warning}")
    return True, ev


def record(row_id: int, actor: str, picked: dict, ev: dict | None) -> None:
    reason = picked.get("policy_reason") if ev and ev["status"] != "in" else None
    service.record(
        ref_type="booking",
        ref_id=row_id,
        kind="flight",
        user=actor,
        evaluation=ev,
        reason=reason,
        summary=picks.summary(picked),
    )


def options_blocks(row_id: int, lines: list[str], mode: str | None) -> list[dict]:
    """Nothing is in policy: the options and a Choose button for each."""
    ask = " You'll be asked why it's needed." if mode == "require_reason" else ""
    if mode == "block":
        ask = " The travel policy blocks out-of-policy flights, so only one that can't be checked may be booked."
    blocks: list[dict] = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": ":warning: *No flight found is inside the travel policy.* Choose one to book." + ask,
            },
        }
    ]
    for i, line in enumerate(lines):
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": line[:2900]},
                "accessory": {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Choose"},
                    "action_id": f"{CHOOSE_ACTION}_{i}",
                    "value": json.dumps({"row": row_id, "option": i}),
                },
            }
        )
    return blocks
