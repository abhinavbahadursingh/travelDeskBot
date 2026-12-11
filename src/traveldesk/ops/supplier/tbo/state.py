"""The flight booking state machine. Every change is a logged transition; the risky ones
(starting a Book or Ticket call) are atomic claims, so a call can never start twice.

SEARCHED → QUOTED → (HOLDING → HELD) → PAYMENT_CAPTURED → TICKETING → TICKETED
                                                                    ↘ FAILED | NEEDS_MANUAL_REVIEW
plus PRICE_CHANGED (TBO moved the price at Book/Ticket), RELEASED, CANCEL_REQUESTED, CANCELLED,
REISSUED.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from traveldesk.ops import db as ops_db
from traveldesk.ops.supplier.tbo.store import FlightSession, FlightState, FlightTransition
from traveldesk.ops.units import utcnow

S = FlightState

ALLOWED: dict[FlightState, frozenset[FlightState]] = {
    S.SEARCHED: frozenset({S.QUOTED, S.FAILED}),
    S.QUOTED: frozenset({S.QUOTED, S.HOLDING, S.PAYMENT_CAPTURED, S.FAILED, S.NEEDS_MANUAL_REVIEW}),
    S.HOLDING: frozenset({S.HELD, S.PRICE_CHANGED, S.FAILED, S.NEEDS_MANUAL_REVIEW}),
    S.HELD: frozenset({S.HELD, S.PAYMENT_CAPTURED, S.RELEASED, S.FAILED, S.NEEDS_MANUAL_REVIEW}),
    S.PAYMENT_CAPTURED: frozenset({S.TICKETING, S.PRICE_CHANGED, S.NEEDS_MANUAL_REVIEW, S.FAILED, S.HELD}),
    S.TICKETING: frozenset({S.TICKETED, S.FAILED, S.HELD, S.PRICE_CHANGED, S.NEEDS_MANUAL_REVIEW}),
    S.PRICE_CHANGED: frozenset({S.PAYMENT_CAPTURED, S.FAILED, S.RELEASED, S.NEEDS_MANUAL_REVIEW}),
    S.TICKETED: frozenset({S.CANCEL_REQUESTED, S.REISSUED, S.NEEDS_MANUAL_REVIEW}),
    S.CANCEL_REQUESTED: frozenset({S.CANCELLED, S.TICKETED, S.NEEDS_MANUAL_REVIEW}),
    S.NEEDS_MANUAL_REVIEW: frozenset({S.TICKETED, S.HELD, S.FAILED, S.RELEASED, S.CANCELLED}),
    S.FAILED: frozenset(),
    S.RELEASED: frozenset(),
    S.CANCELLED: frozenset(),
    S.REISSUED: frozenset(),
}

# Sessions that count for the duplicate-booking check (a seat is, or may be, taken).
ACTIVE = frozenset(
    {S.HOLDING, S.HELD, S.PAYMENT_CAPTURED, S.TICKETING, S.PRICE_CHANGED, S.TICKETED, S.NEEDS_MANUAL_REVIEW}
)


class IllegalTransition(RuntimeError):
    pass


def log_transition(
    s: Session,
    session_id: int,
    frm: FlightState | None,
    to: FlightState,
    reason: str,
    detail: dict[str, Any] | None = None,
) -> None:
    s.add(
        FlightTransition(
            session_id=session_id,
            from_state=frm.value if frm else None,
            to_state=to.value,
            reason=reason[:300],
            detail=detail,
        )
    )


def transition(
    s: Session,
    fs: FlightSession,
    to: FlightState,
    reason: str,
    *,
    detail: dict[str, Any] | None = None,
    now: datetime | None = None,
    **values: Any,
) -> None:
    """Move a loaded session (in an open DB session) and log it. Raises on an illegal move."""
    frm = fs.state
    if to not in ALLOWED[frm]:
        raise IllegalTransition(f"flight session {fs.id}: {frm.value} → {to.value} is not allowed ({reason})")
    for k, v in values.items():
        setattr(fs, k, v)
    if frm != to:
        fs.state = to
        fs.state_changed_at = now or utcnow()
    log_transition(s, fs.id, frm, to, reason, detail)


def claim(
    session_id: int,
    frm: FlightState | tuple[FlightState, ...],
    to: FlightState,
    reason: str,
    *,
    now: datetime | None = None,
    **values: Any,
) -> bool:
    """Atomic: move only if the row is still in `frm`. Committed before returning, so the caller can
    start a Book/Ticket call knowing no other worker will. True = this caller owns the move."""
    froms = (frm,) if isinstance(frm, FlightState) else frm
    for f in froms:
        if to not in ALLOWED[f]:
            raise IllegalTransition(f"{f.value} → {to.value} is not allowed")
    now = now or utcnow()
    with ops_db.session_scope() as s:
        current = s.get(FlightSession, session_id)
        if current is None:
            raise LookupError(f"flight session {session_id} not found")
        before = current.state
        s.expire(current)
        n = s.execute(
            update(FlightSession)
            .where(FlightSession.id == session_id, FlightSession.state.in_(froms))
            .values(state=to, state_changed_at=now, updated_at=now, **values)
            .execution_options(synchronize_session=False)
        ).rowcount
        if n != 1:
            return False
        log_transition(s, session_id, before, to, reason)
    return True
