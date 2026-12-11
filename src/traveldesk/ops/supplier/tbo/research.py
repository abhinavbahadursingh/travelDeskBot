"""Stale TraceId → re-search and re-match.

A TraceId lives 15 minutes and must be the same from Search to Ticket. Chat users (Slack, web,
later WhatsApp) take minutes to decide, so before FareQuote/Book/Ticket a trace older than
`trace_max_age_s` (12 min) is replaced: the same search runs again and the chosen flights are
found again by airline + flight number(s) + departure time(s). An old ResultIndex is never used
after a new search. Channel-agnostic: callers get a Rematch and decide what to ask the user.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from traveldesk.ops.supplier.flight_provider import FlightOption

Signature = tuple[tuple[str, str, str, str, str], ...]


@dataclass(frozen=True)
class Rematch:
    status: Literal["same", "price_changed", "not_found"]
    option: FlightOption | None = None
    old_price_paise: int | None = None
    new_price_paise: int | None = None

    @property
    def needs_user(self) -> bool:
        return self.status != "same"


def is_stale(trace_created_at: datetime | None, now: datetime, max_age_s: int) -> bool:
    return trace_created_at is None or now - trace_created_at >= timedelta(seconds=max_age_s)


def as_signature(value: object) -> Signature:
    """Signatures go through JSON (lists) in the DB; compare them as tuples."""
    return tuple(tuple(str(x) for x in seg) for seg in (value or ()))  # type: ignore[union-attr,return-value]


def rematch(
    chosen: Signature, old_price_paise: int, options: tuple[FlightOption, ...] | list[FlightOption]
) -> Rematch:
    """Find the same flights. Same price → "same"; only other prices → "price_changed" (cheapest
    of them); nothing → "not_found"."""
    want = as_signature(chosen)
    hits = [o for o in options if as_signature(o.signature()) == want]
    if not hits:
        return Rematch("not_found", None, old_price_paise, None)
    same = [o for o in hits if o.fare.published_paise == old_price_paise]
    if same:
        return Rematch("same", same[0], old_price_paise, old_price_paise)
    best = min(hits, key=lambda o: o.fare.published_paise)
    return Rematch("price_changed", best, old_price_paise, best.fare.published_paise)
