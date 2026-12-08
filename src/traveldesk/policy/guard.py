"""The check made on the server just before a booking call. The badge the page or Slack showed
is never trusted: the offer is evaluated again, now, against the live policy.

  off              nothing is checked (evaluation is None)
  warn             out of policy is booked; the caller shows its confirmation warning
  require_reason   out of policy needs a reason of at least MIN_REASON characters
  block            out of policy is refused with the reasons; "unknown" goes ahead with a warning

"unknown" (a rule the data can't answer) is never treated as in policy: it is recorded as
unknown and the traveller is warned, in every mode, but it is not refused or made to give a
reason, because nothing was found to break a rule.
"""

from __future__ import annotations

from traveldesk.web.errors import BookingError

MIN_REASON = 10
MAX_REASON = 500
REASON_REQUIRED = "policy_reason_required"
BLOCKED = "policy_blocked"


def clean_reason(reason) -> str:
    return " ".join(str(reason or "").split())[:MAX_REASON]


def messages(evaluation: dict) -> list[str]:
    return [v["message"] for v in evaluation.get("violations") or []]


def check(evaluation: dict | None, reason=None, *, what: str = "This booking") -> str | None:
    """Raise BookingError when the booking may not go ahead; else the warning to show (or None).

    409 code=policy_reason_required: out of policy, require_reason mode, no reason (or too short).
    403 code=policy_blocked: out of policy, block mode. Both carry `policy` (the evaluation)."""
    if not evaluation:
        return None
    status, mode = evaluation["status"], evaluation.get("mode")
    if status == "in":
        return None
    if status == "unknown":
        why = "; ".join(u["message"] for u in evaluation.get("unchecked") or [])
        return f"Some travel policy rules couldn't be checked ({why})." if why else None
    why = "; ".join(messages(evaluation))
    if mode == "block":
        raise BookingError(
            403,
            f"{what} is out of the travel policy and can't be booked: {why}.",
            code=BLOCKED,
            policy=evaluation,
        )
    if mode == "require_reason" and len(clean_reason(reason)) < MIN_REASON:
        raise BookingError(
            409,
            f"{what} is out of the travel policy ({why}). Give a reason of at least {MIN_REASON} characters to book it.",
            code=REASON_REQUIRED,
            policy=evaluation,
        )
    return f"Out of the travel policy: {why}."
