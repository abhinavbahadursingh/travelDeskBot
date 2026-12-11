"""Booking sessions: quote → passengers → SSR → confirm → (Book) → pay → Ticket → reconcile.

Money-safety rules this module enforces:
- A session row with a unique idempotency key exists before any booking call.
- Book and Ticket start only through an atomic state claim (QUOTED→HOLDING, PAYMENT_CAPTURED→
  TICKETING), committed before the call: two workers can never both call.
- A Book/Ticket that times out or fails on the network is NEVER retried. The session stays in
  HOLDING/TICKETING with outcome_unknown=True and GetBookingDetails is polled every
  `poll_interval_s` until it's clear; after `reconcile_give_up` it goes to NEEDS_MANUAL_REVIEW
  and ops are alerted. The scheduler's tbo_reconcile job picks up sessions whose worker died.
- TicketStatus 0/2/3/5 → GetBookingDetails before anything else; 6 (already created) →
  reconcile, never rebook; 8 (price changed) → PRICE_CHANGED, the user must accept, then Ticket
  again with IsPriceChangeAccepted. BookingId 0 → look up by TraceId (or PNR + lead name).
- Payment order: PaymentSource.capture → GetAgencyBalance → Ticket. A short wallet stops
  before Ticket (NEEDS_MANUAL_REVIEW + alert).
- A TraceId older than `trace_max_age_s` is replaced by re-searching and re-matching before
  FareQuote/Book/Ticket; an old ResultIndex is never reused.
- With SSRs, SSR is called again as the last call before the call that carries them.
- Our own duplicate check (route, date, airline, flight, passengers) runs before any booking.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from traveldesk.ops import db as ops_db
from traveldesk.ops.notify import LogNotifier, Notifier
from traveldesk.ops.settings import OpsSettings, get_settings
from traveldesk.ops.supplier.flight_provider import (
    BookingUnit,
    FieldError,
    FieldErrors,
    FlightSearch,
    FlightSearchResult,
    Passenger,
    TripShape,
)
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo import pax as pax_rules
from traveldesk.ops.supplier.tbo import payload as P
from traveldesk.ops.supplier.tbo import reconcile as R
from traveldesk.ops.supplier.tbo.apilog import CallContext
from traveldesk.ops.supplier.tbo.client import Reply, TboClient
from traveldesk.ops.supplier.tbo.errors import TboTransportError
from traveldesk.ops.supplier.tbo.fares import Markup, price
from traveldesk.ops.supplier.tbo.payment import CompanyFunded, PaymentRequest, PaymentSource
from traveldesk.ops.supplier.tbo.quote import Quote, fare_quote
from traveldesk.ops.supplier.tbo.research import Rematch, as_signature, is_stale, rematch
from traveldesk.ops.supplier.tbo.search import SearchService
from traveldesk.ops.supplier.tbo.ssr import PaxChoice, SsrOffer, fetch_offer, plan_flow
from traveldesk.ops.supplier.tbo.ssr import select as select_ssr
from traveldesk.ops.supplier.tbo.state import ACTIVE, claim, transition
from traveldesk.ops.supplier.tbo.store import FlightSession, FlightState, decrypt_json, encrypt_json
from traveldesk.ops.units import IST, format_inr, to_paise, utcnow

log = logging.getLogger("traveldesk.ops.supplier.tbo.booking")
S = FlightState

_JOURNEY_TYPE = {
    TripShape.ONE_WAY: int(m.JourneyType.ONE_WAY),
    TripShape.RETURN: int(m.JourneyType.RETURN),
    TripShape.MULTI_CITY: int(m.JourneyType.MULTI_CITY),
    TripShape.SPECIAL_RETURN: int(m.JourneyType.SPECIAL_RETURN),
}


@dataclass(frozen=True)
class SessionView:
    """What the agent layer gets back from every call: state, price, and what to ask next."""

    id: int
    state: str
    route: str
    customer_price_paise: int | None = None
    authorised_paise: int | None = None
    pending_price_paise: int | None = None
    pnr: str | None = None
    tbo_booking_id: int | None = None
    last_ticket_date: datetime | None = None
    needs_confirmation: bool = False  # show the price/details and ask the user to confirm
    message: str = ""
    errors: tuple[FieldError, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


def pax_key(passengers: Sequence[Passenger]) -> str:
    names = sorted(
        f"{p.kind.value}:{(p.first_name or '').lower()}:{(p.last_name or '').lower()}" for p in passengers
    )
    return hashlib.sha256("|".join(names).encode()).hexdigest()[:32]


class BookingService:
    def __init__(
        self,
        client: TboClient,
        search: SearchService,
        *,
        payment: PaymentSource | None = None,
        notifier: Notifier | None = None,
        settings: OpsSettings | None = None,
        clock: Callable[[], datetime] = utcnow,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.client = client
        self.cfg = client.cfg
        self.search_service = search
        self.settings = settings or get_settings()
        self.payment = payment or CompanyFunded(self.balance_paise)
        self.notifier = notifier or LogNotifier()
        self.clock = clock
        self.sleep = sleep
        self.gst = P.GstDetails.from_settings(self.settings)

    # --- balance -------------------------------------------------------------------------------

    def balance_paise(self) -> int:
        reply = self.client.call_ok(m.Method.AGENCY_BALANCE)
        return to_paise(m.AgencyBalanceResponse.model_validate(reply.payload).available())

    # --- open / view -------------------------------------------------------------------------

    def open(
        self,
        *,
        idempotency_key: str,
        result: FlightSearchResult,
        unit: BookingUnit,
        trip_key: str | None = None,
        org_id: int | None = None,
        user_ref: str | None = None,
        channel: str | None = None,
        request_id: int | None = None,
    ) -> SessionView:
        """Create the session (idempotent on the key) before any booking call."""
        with ops_db.session_scope() as s:
            existing = s.scalars(
                select(FlightSession).where(FlightSession.idempotency_key == idempotency_key)
            ).first()
            if existing is not None:
                return self._view(existing)
            parts = unit.parts()
            first = unit.option.segments[0] if unit.option.segments else None
            last = parts[-1].segments[-1] if parts[-1].segments else None
            fs = FlightSession(
                idempotency_key=idempotency_key,
                trip_key=trip_key or idempotency_key,
                direction=unit.direction,
                request_id=request_id,
                org_id=org_id,
                user_ref=user_ref,
                channel=channel,
                state=S.SEARCHED,
                state_changed_at=self.clock(),
                journey_type=_JOURNEY_TYPE[result.search.shape],
                is_lcc=unit.option.is_lcc,
                is_ndc=unit.option.is_ndc,
                is_international=result.is_international,
                airline_code=unit.option.airline_code,
                route=f"{first.origin}-{last.destination}" if first and last else "",
                depart_at=first.depart_at if first else None,
                search_json=result.search.to_json(),
                signature_json=[[list(seg) for seg in o.signature()] for o in parts],
                pax_key="",
                trace_id=result.trace_id,
                trace_created_at=result.created_at,
                result_index=unit.quote_index,
                published_fare_paise=sum(o.fare.published_paise for o in parts)
                if unit.inbound is None
                else unit.option.fare.published_paise,
                quote_json={"part_prices": [o.fare.published_paise for o in parts]},
            )
            s.add(fs)
            s.flush()
            from traveldesk.ops.supplier.tbo.state import log_transition

            log_transition(
                s, fs.id, None, S.SEARCHED, "session opened", {"key": idempotency_key, "unit": unit.direction}
            )
            return self._view(fs)

    def view(self, session_id: int, **extra: Any) -> SessionView:
        with ops_db.session_scope() as s:
            return self._view(self._get(s, session_id), **extra)

    def _get(self, s, session_id: int) -> FlightSession:
        fs = s.get(FlightSession, session_id)
        if fs is None:
            raise LookupError(f"flight session {session_id} not found")
        return fs

    def _view(self, fs: FlightSession, **extra: Any) -> SessionView:
        base = dict(
            id=fs.id,
            state=fs.state.value,
            route=fs.route,
            customer_price_paise=fs.customer_price_paise,
            authorised_paise=fs.authorised_paise,
            pending_price_paise=fs.pending_price_paise,
            pnr=fs.pnr,
            tbo_booking_id=fs.tbo_booking_id,
            last_ticket_date=fs.last_ticket_date,
            needs_confirmation=fs.state == S.PRICE_CHANGED
            or (fs.state == S.QUOTED and fs.authorised_paise != fs.customer_price_paise),
            message=fs.review_reason if fs.state == S.NEEDS_MANUAL_REVIEW else (fs.last_error or ""),
        )
        base.update(extra)
        return SessionView(**base)

    # --- trace freshness ----------------------------------------------------------------------

    def _refresh_trace(self, session_id: int) -> Rematch | None:
        """Re-search and re-match if the TraceId is too old. None = still fresh."""
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if not is_stale(fs.trace_created_at, self.clock(), self.cfg.trace_max_age_s):
                return None
            search = FlightSearch.from_json(fs.search_json)
            parts = [as_signature(sig) for sig in fs.signature_json]
            prices = list(
                (fs.quote_json or {}).get("part_prices") or [fs.published_fare_paise or 0] * len(parts)
            )
            direction = fs.direction
        result = self.search_service.search(search, enrich=False, ctx=CallContext(session_id=session_id))
        pools = [result.inbound if direction == "IB" else result.outbound, result.inbound]
        matches = [rematch(sig, prices[i] if i < len(prices) else 0, pools[i]) for i, sig in enumerate(parts)]
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            fs.trace_id = result.trace_id
            fs.trace_created_at = result.created_at
            if any(r.status == "not_found" for r in matches):
                fs.result_index = None  # never reuse the old index with the new trace
                fs.last_error = "The chosen flight is no longer available."
                return next(r for r in matches if r.status == "not_found")
            new = [r.option for r in matches]
            fs.result_index = ",".join(o.result_index for o in new if o)
            fs.quote_json = {
                **(fs.quote_json or {}),
                "part_prices": [o.fare.published_paise for o in new if o],
            }
        changed = [r for r in matches if r.status == "price_changed"]
        if changed:
            return Rematch(
                "price_changed",
                new[0],
                sum(r.old_price_paise or 0 for r in matches),
                sum(o.fare.published_paise for o in new if o),
            )
        return matches[0]

    # --- FareQuote ------------------------------------------------------------------------------

    def quote(self, session_id: int) -> SessionView:
        """FareQuote (after a re-search if the trace is stale). The price the user must confirm is
        customer_price_paise; any change since they last saw it sets needs_confirmation."""
        rm = self._refresh_trace(session_id)
        if rm is not None and rm.status == "not_found":
            return self.view(
                session_id,
                needs_confirmation=True,
                errors=(
                    FieldError("flight", "not_found", "That flight is no longer available. Pick another."),
                ),
            )
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state not in (S.SEARCHED, S.QUOTED):
                return self._view(fs, message=f"Can't re-quote a booking in state {fs.state.value}.")
            trace, index, previous = fs.trace_id, fs.result_index, fs.published_fare_paise
        q = fare_quote(
            self.client,
            trace or "",
            index or "",
            previous_published_paise=previous,
            now=self.clock(),
            ctx=CallContext(session_id=session_id, trace_id=trace),
        )
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            self._store_quote(fs, q)
            moved = q.needs_confirmation or (rm is not None and rm.status == "price_changed")
            if moved or fs.authorised_paise != fs.customer_price_paise:
                fs.authorised_paise = None
            transition(
                s,
                fs,
                S.QUOTED,
                "fare quoted" + (" (price/details changed)" if moved else ""),
                detail={"published": q.fares.published, "changed": moved},
            )
            notes = (f"Details changed: {q.detail_change}",) if q.detail_change else ()
            return self._view(
                fs, needs_confirmation=True if moved else fs.authorised_paise is None, notes=notes
            )

    def _store_quote(self, fs: FlightSession, q: Quote) -> None:
        markup = Markup.for_org(self.settings.flight_markup, fs.org_id)
        p = price(q.fares, ssr_total_paise=fs.ssr_total_paise or 0, markup=markup)
        keep = {k: v for k, v in (fs.quote_json or {}).items() if k in ("part_prices", "book_pax_ids")}
        fs.quote_json = {**q.to_json(), **keep}
        fs.is_lcc = q.option.is_lcc
        fs.airline_remark = q.airline_remark
        fs.last_ticket_date = q.option.last_ticket_date
        fs.published_fare_paise = q.fares.published
        fs.offered_fare_paise = q.fares.offered
        fs.commission_paise = q.fares.commission
        fs.plb_paise = q.fares.plb
        fs.incentive_paise = q.fares.incentive
        fs.additional_txn_fee_paise = q.fares.additional_txn_fee
        fs.tds_paise = q.fares.tds
        fs.gst_paise = q.fares.gst
        fs.net_payable_paise = q.fares.net_payable
        fs.markup_paise = p.markup
        fs.customer_price_paise = p.customer_price
        fs.margin_paise = p.margin

    def _quote_of(self, fs: FlightSession) -> Quote:
        if not fs.quote_json or "requirements" not in fs.quote_json:
            raise FieldErrors([FieldError("quote", "missing", "Quote the fare first.")], "booking")
        return Quote.from_json(fs.quote_json)

    # --- passengers ---------------------------------------------------------------------------

    def _pax_ctx(self, fs: FlightSession, q: Quote, stage: str) -> pax_rules.PaxContext:
        search = FlightSearch.from_json(fs.search_json)
        segs = q.option.segments
        return pax_rules.PaxContext(
            is_international=fs.is_international,
            is_lcc=bool(fs.is_lcc),
            airline_code=fs.airline_code,
            destinations=frozenset(s.destination for s in segs)
            or frozenset(leg.destination for leg in search.legs),
            first_travel_date=search.legs[0].depart_date,
            last_travel_date=search.legs[-1].depart_date,
            requirements=q.requirements,
            stage=stage,
            is_ndc=bool(fs.is_ndc),
            expected=search.pax,
            gst_configured=self.gst is not None,
            staging=self.cfg.env == "staging",
        )

    def set_passengers(
        self, session_id: int, passengers: Sequence[Passenger], *, allow_duplicate: bool = False
    ) -> SessionView:
        """Validate (for Ticket, which needs everything Book does and more) and store, encrypted.
        Field errors come back in the view for the agent to ask about."""
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            q = self._quote_of(fs)
            v = pax_rules.validate(list(passengers), self._pax_ctx(fs, q, "ticket"))
            if not v.ok:
                return self._view(fs, errors=v.errors)
            key = pax_key(v.passengers)
            dup = self._duplicate(s, fs, key)
            if dup is not None and not allow_duplicate:
                return self._view(
                    fs,
                    errors=(
                        FieldError(
                            "booking",
                            "duplicate",
                            f"These passengers already have this flight booked or in progress (#{dup.id}, {dup.state.value}{', PNR ' + dup.pnr if dup.pnr else ''}).",
                        ),
                    ),
                )
            fs.pax_enc = encrypt_json([p.to_json() for p in v.passengers])
            fs.pax_key = key
            return self._view(fs)

    def _duplicate(self, s, fs: FlightSession, key: str) -> FlightSession | None:
        since = self.clock() - self.cfg.duplicate_window  # Q1: 24 h vs 5 days
        rows = s.scalars(
            select(FlightSession).where(
                FlightSession.id != fs.id,
                FlightSession.pax_key == key,
                FlightSession.route == fs.route,
                FlightSession.state.in_(ACTIVE),
                FlightSession.created_at >= since,
            )
        )
        mine = json.dumps(fs.signature_json)
        return next((r for r in rows if json.dumps(r.signature_json) == mine), None)

    def _passengers(self, fs: FlightSession) -> list[Passenger]:
        data = decrypt_json(fs.pax_enc)
        if not data:
            raise FieldErrors(
                [FieldError("passengers", "missing", "Passenger details are needed.")], "booking"
            )
        return [Passenger.from_json(d) for d in data]

    # --- SSR -------------------------------------------------------------------------------------

    def ssr_options(self, session_id: int) -> SsrOffer:
        rm = self._refresh_trace(session_id)
        if rm is not None and rm.status == "not_found":
            raise FieldErrors(
                [FieldError("flight", "not_found", "That flight is no longer available.")], "SSR"
            )
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            trace, index, lcc = fs.trace_id, (fs.result_index or "").split(",")[0], bool(fs.is_lcc)
        return fetch_offer(
            self.client,
            trace or "",
            index,
            is_lcc=lcc,
            ctx=CallContext(session_id=session_id, trace_id=trace),
        )

    def select_ssr(self, session_id: int, choices: Sequence[PaxChoice]) -> SessionView:
        offer = self.ssr_options(session_id)
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            q = self._quote_of(fs)
            pax = self._passengers(fs)
            try:
                sel = select_ssr(
                    pax, offer, choices, requirements=q.requirements, is_international=fs.is_international
                )
            except FieldErrors as e:
                return self._view(fs, errors=tuple(e.errors))
            fs.ssr_json = {
                "choices": [asdict(c) for c in choices],
                "chosen": list(sel.chosen),
                "notes": list(sel.auto_added),
            }
            fs.ssr_total_paise = sel.total_paise
            before = fs.customer_price_paise
            self._store_quote(fs, q)
            if fs.customer_price_paise != before:
                fs.authorised_paise = None
            return self._view(fs, notes=sel.auto_added)

    def _ssr_selection(self, fs: FlightSession, q: Quote, pax: list[Passenger]):
        """Re-fetch SSR now (the last call before Book/Ticket) and rebuild the selection from the
        stored choices. Returns (selection, price_moved)."""
        choices = [PaxChoice(**c) for c in (fs.ssr_json or {}).get("choices") or []] or None
        offer = fetch_offer(
            self.client,
            fs.trace_id or "",
            (fs.result_index or "").split(",")[0],
            is_lcc=bool(fs.is_lcc),
            ctx=CallContext(session_id=fs.id, trace_id=fs.trace_id),
        )
        sel = select_ssr(
            pax, offer, choices, requirements=q.requirements, is_international=fs.is_international
        )
        return sel, sel.total_paise != (fs.ssr_total_paise or 0)

    def _needs_ssr_call(self, fs: FlightSession, q: Quote) -> bool:
        """SSR goes in the payload when chosen, mandatory, or the zero-price bag applies."""
        r = q.requirements
        chosen = bool((fs.ssr_json or {}).get("choices"))
        return chosen or (bool(fs.is_lcc) and (fs.is_international or r.seat_mandatory or r.meal_mandatory))

    # --- confirmation ---------------------------------------------------------------------------

    def confirm(self, session_id: int, customer_price_paise: int) -> SessionView:
        """The user accepted this exact price. Booking needs it."""
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.customer_price_paise is None or customer_price_paise != fs.customer_price_paise:
                return self._view(
                    fs,
                    needs_confirmation=True,
                    errors=(
                        FieldError(
                            "price",
                            "changed",
                            f"The price is now {format_inr(fs.customer_price_paise or 0)}; confirm that amount.",
                        ),
                    ),
                )
            fs.authorised_paise = customer_price_paise
            return self._view(fs, needs_confirmation=False)

    # --- the booking job ------------------------------------------------------------------------

    def book(self, session_id: int, *, want_hold: bool = False, background: bool = False) -> SessionView:
        """Run the booking: (Book if the flow needs it) → pay → Ticket. want_hold: stop at HELD.
        background=True runs it in a worker thread and returns at once (the agent polls view())."""
        if background:
            threading.Thread(
                target=self._run_safely,
                args=(session_id, want_hold),
                name=f"tbo-book-{session_id}",
                daemon=True,
            ).start()
            return self.view(session_id, message="Booking started.")
        return self._run(session_id, want_hold)

    def _run_safely(self, session_id: int, want_hold: bool) -> None:
        try:
            self._run(session_id, want_hold)
        except Exception:  # noqa: BLE001 — a background job must report, not vanish
            log.exception("tbo booking job failed: session %s", session_id)
            self._manual_review(
                session_id,
                "The booking job crashed; check the session before doing anything.",
                only_from=(S.QUOTED, S.HELD, S.PAYMENT_CAPTURED, S.HOLDING, S.TICKETING),
            )

    def _run(self, session_id: int, want_hold: bool) -> SessionView:
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state in (
                S.TICKETED,
                S.TICKETING,
                S.HOLDING,
                S.NEEDS_MANUAL_REVIEW,
                S.FAILED,
                S.RELEASED,
                S.CANCELLED,
            ):
                return self._view(fs)
            if fs.state == S.QUOTED and (
                fs.authorised_paise is None or fs.authorised_paise != fs.customer_price_paise
            ):
                return self._view(
                    fs,
                    needs_confirmation=True,
                    errors=(FieldError("price", "unconfirmed", "Confirm the price first."),),
                )
            q = self._quote_of(fs)
            self._passengers(fs)
            has_ssr = bool((fs.ssr_json or {}).get("chosen") and any((fs.ssr_json or {}).get("chosen")))
            flow = plan_flow(
                is_lcc=bool(fs.is_lcc), requirements=q.requirements, has_ssr=has_ssr, want_hold=want_hold
            )
            state = fs.state
        if flow == "book_then_ticket" and state == S.QUOTED:
            v = self._book(session_id)
            if v.state != S.HELD.value or want_hold:
                return v
        elif want_hold and state == S.QUOTED:
            return self.view(
                session_id,
                errors=(
                    FieldError("hold", "not_allowed", "This fare can't be held; it has to be ticketed now."),
                ),
            )
        return self._pay_and_ticket(session_id)

    # --- Book (hold) --------------------------------------------------------------------------

    def _book(self, session_id: int) -> SessionView:
        rm = self._refresh_trace(session_id)
        if rm is not None and rm.status == "not_found":
            return self.view(
                session_id, errors=(FieldError("flight", "not_found", "That flight is no longer available."),)
            )
        if rm is not None:
            v = self.quote(session_id)  # new trace → new FareQuote before Book
            if v.needs_confirmation or not v.ok:
                return v
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            q = self._quote_of(fs)
            pax = self._passengers(fs)
            ssr = None
            if self._needs_ssr_call(fs, q):
                sel, moved = self._ssr_selection(fs, q, pax)
                if moved:
                    fs.ssr_total_paise = sel.total_paise
                    self._store_quote(fs, q)
                    fs.authorised_paise = None
                    return self._view(
                        fs, needs_confirmation=True, message="Extras (bags/meals/seats) changed price."
                    )
                ssr = list(sel.per_pax)
            ctx = self._pax_ctx(fs, q, "book")
            wires = P.build_passengers(pax, q, ctx, gst=self.gst, ssr=ssr)
            req = P.book_request(
                q,
                (fs.result_index or "").split(",")[0],
                wires,
                agent_ref=fs.idempotency_key[:50],
                allow_without_seat=True,
            )
            trace = fs.trace_id
        if not claim(
            session_id,
            S.QUOTED,
            S.HOLDING,
            "Book started",
            now=self.clock(),
            book_calls=FlightSession.book_calls + 1,
            call_started_at=self.clock(),
            outcome_unknown=True,
        ):
            return self.view(session_id, message="Another worker is already booking this.")
        try:
            reply = self.client.call(
                m.Method.BOOK, req, ctx=CallContext(session_id=session_id, trace_id=trace)
            )
        except TboTransportError as e:
            self._note_error(session_id, f"Book: {e}")
            return self._reconcile_until_clear(session_id, definitive=False)
        return self._handle_book_reply(session_id, reply)

    def _handle_book_reply(self, session_id: int, reply: Reply) -> SessionView:
        o = m.BookingCallResponse.parse(reply.payload).outcome
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if o.booking_id and o.pnr and reply.ok:
                values = dict(
                    tbo_booking_id=o.booking_id, pnr=o.pnr, outcome_unknown=False, call_started_at=None
                )
                if o.itinerary:
                    values["last_ticket_date"] = _ltd(o.itinerary.last_ticket_date) or fs.last_ticket_date
                    fs.quote_json = {
                        **(fs.quote_json or {}),
                        "book_pax_ids": [p.pax_id for p in o.itinerary.passengers],
                    }
                if o.is_price_changed:
                    new = _published(o.itinerary)
                    transition(
                        s, fs, S.PRICE_CHANGED, "price changed at Book", pending_price_paise=new, **values
                    )
                    return self._view(fs, needs_confirmation=True)
                transition(s, fs, S.HELD, "held (Book)", **values)
                return self._view(fs)
            fs.last_error = f"Book: {reply.error.error_message or 'no PNR'}"
        # An error without a BookingId may still have created a PNR: check before calling it failed.
        return self._reconcile_until_clear(session_id, definitive=True)

    # --- pay → Ticket ---------------------------------------------------------------------------

    def _pay_and_ticket(self, session_id: int) -> SessionView:
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state not in (S.QUOTED, S.HELD, S.PAYMENT_CAPTURED):
                return self._view(fs)
            if fs.state in (S.QUOTED, S.HELD) and fs.authorised_paise != fs.customer_price_paise:
                return self._view(
                    fs,
                    needs_confirmation=True,
                    errors=(FieldError("price", "unconfirmed", "Confirm the price first."),),
                )
            req = PaymentRequest(
                session_id=fs.id,
                org_id=fs.org_id,
                user_ref=fs.user_ref,
                customer_price_paise=fs.customer_price_paise or 0,
                wallet_amount_paise=(fs.published_fare_paise or 0) + (fs.ssr_total_paise or 0),
            )
            needs_capture = fs.state in (S.QUOTED, S.HELD)
        if needs_capture:
            decision = self.payment.capture(req)
            if not decision.captured:
                if decision.manual_review:
                    return self._manual_review(session_id, decision.reason, only_from=(S.QUOTED, S.HELD))
                return self.view(session_id, errors=(FieldError("payment", "not_captured", decision.reason),))
            if not claim(
                session_id,
                (S.QUOTED, S.HELD),
                S.PAYMENT_CAPTURED,
                f"payment captured ({self.payment.name})",
                now=self.clock(),
                payment_source=self.payment.name,
                payment_ref=decision.ref,
            ):
                return self.view(session_id, message="Another worker is already booking this.")

        # Payment order: GetAgencyBalance right before Ticket.
        balance = self.balance_paise()
        if balance < req.wallet_amount_paise:
            return self._manual_review(
                session_id,
                f"TBO wallet balance {format_inr(balance)} < {format_inr(req.wallet_amount_paise)} needed for this ticket. Not ticketed.",
                only_from=(S.PAYMENT_CAPTURED,),
            )
        if balance - req.wallet_amount_paise < self.settings.tbo_low_balance_alert_paise:
            self._alert(
                f"TBO wallet low: {format_inr(balance)} before ticketing {format_inr(req.wallet_amount_paise)}."
            )

        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            direct = fs.tbo_booking_id is None
        if direct:
            stop = self._fresh_for_direct_ticket(session_id)
            if stop is not None:
                return stop
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            q = self._quote_of(fs)
            accept = fs.price_change_accepted
            if direct:
                pax = self._passengers(fs)
                ssr = None
                if self._needs_ssr_call(fs, q):  # SSR: the last call before Ticket
                    sel, moved = self._ssr_selection(fs, q, pax)
                    if moved:
                        return self._price_changed(
                            s,
                            fs,
                            fs.published_fare_paise,
                            "Extras (bags/meals/seats) changed price before Ticket.",
                            ssr_total=sel.total_paise,
                        )
                    ssr = list(sel.per_pax)
                ctx = self._pax_ctx(fs, q, "ticket")
                wires = P.build_passengers(pax, q, ctx, gst=self.gst, ssr=ssr)
                treq = P.ticket_request_direct(
                    q,
                    (fs.result_index or "").split(",")[0],
                    wires,
                    accept_price_change=accept,
                    agent_ref=fs.idempotency_key[:50],
                    allow_without_seat=True,
                )
            else:
                treq = P.ticket_request_held(
                    fs.trace_id or "",
                    fs.pnr or "",
                    fs.tbo_booking_id or 0,
                    passports=self._ticket_passports(fs, q),
                    accept_price_change=accept,
                )
            ctx_call = CallContext(
                session_id=session_id, trace_id=fs.trace_id, booking_id=fs.tbo_booking_id, pnr=fs.pnr
            )
        now = self.clock()
        if not claim(
            session_id,
            S.PAYMENT_CAPTURED,
            S.TICKETING,
            "Ticket started",
            now=now,
            ticket_calls=FlightSession.ticket_calls + 1,
            call_started_at=now,
            outcome_unknown=True,
        ):
            return self.view(session_id, message="Another worker is already ticketing this.")
        try:
            reply = self.client.call(m.Method.TICKET, treq, ctx=ctx_call)
        except TboTransportError as e:
            self._note_error(session_id, f"Ticket: {e}")
            return self._reconcile_until_clear(session_id, definitive=False)
        return self._handle_ticket_reply(session_id, reply)

    def _fresh_for_direct_ticket(self, session_id: int) -> SessionView | None:
        """A direct (LCC) Ticket needs a live TraceId: re-search + FareQuote if it's stale."""
        rm = self._refresh_trace(session_id)
        if rm is None:
            return None
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if rm.status == "not_found":
                transition(s, fs, S.FAILED, "flight gone after re-search (nothing booked)")
                return self._view(
                    fs,
                    errors=(
                        FieldError(
                            "flight",
                            "not_found",
                            "That flight is no longer available. Nothing was booked or charged.",
                        ),
                    ),
                )
            trace, index, previous = fs.trace_id, fs.result_index, fs.published_fare_paise
        q = fare_quote(
            self.client,
            trace or "",
            index or "",
            previous_published_paise=previous,
            now=self.clock(),
            ctx=CallContext(session_id=session_id, trace_id=trace),
        )
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            old_price = fs.customer_price_paise
            self._store_quote(fs, q)
            if q.needs_confirmation or rm.status == "price_changed" or fs.customer_price_paise != old_price:
                fs.customer_price_paise = old_price  # keep what was paid for; pending holds the new one
                return self._price_changed(
                    s, fs, q.fares.published, "Price/details changed on re-quote before Ticket."
                )
        return None

    def _ticket_passports(self, fs: FlightSession, q: Quote) -> list[m.TicketPassport] | None:
        if not q.requirements.passport_at_ticket or q.requirements.passport_at_book:
            return None
        ids = (fs.quote_json or {}).get("book_pax_ids") or []
        pax = self._passengers(fs)
        out = []
        for pid, p in zip(ids, pax, strict=False):
            if pid is not None and p.passport_no and p.passport_expiry:
                out.append(
                    m.TicketPassport(
                        pax_id=pid,
                        passport_no=p.passport_no,
                        passport_expiry=P._dt(p.passport_expiry),
                        date_of_birth=P._dt(p.date_of_birth),
                    )
                )
        return out or None

    def _handle_ticket_reply(self, session_id: int, reply: Reply) -> SessionView:
        o = m.BookingCallResponse.parse(reply.payload).outcome
        st = o.ticket_status
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if o.booking_id:  # 0 = none: look up by TraceId instead
                fs.tbo_booking_id = o.booking_id
            if o.pnr:
                fs.pnr = o.pnr
            if st == m.TicketStatus.SUCCESS and reply.ok and not o.is_price_changed:
                fs.outcome_unknown = False
                self._ticketed(s, fs, o.itinerary, "ticketed")
                result = self._view(fs)
            elif st == m.TicketStatus.PRICE_CHANGED or (o.is_price_changed and st != m.TicketStatus.SUCCESS):
                fs.outcome_unknown = False
                return self._price_changed(s, fs, _published(o.itinerary), "price changed at Ticket")
            elif st == m.TicketStatus.NOT_ALLOWED:
                fs.outcome_unknown = False
                back = S.HELD if fs.tbo_booking_id and not fs.is_lcc else S.FAILED
                transition(
                    s,
                    fs,
                    back,
                    f"Ticket not allowed: {reply.error.error_message}",
                    last_error=f"Ticket not allowed: {reply.error.error_message}",
                    call_started_at=None,
                )
                return self._view(fs)
            else:
                fs.last_error = f"Ticket: TicketStatus {st if st is None else int(st)} {reply.error.error_message}".strip()
                result = None
        if result is not None:
            self._after_ticketed(session_id)
            return result
        definitive = st in (m.TicketStatus.FAILED, m.TicketStatus.NOT_SAVED, m.TicketStatus.NOT_CREATED)
        return self._reconcile_until_clear(session_id, definitive=definitive)

    def _price_changed(
        self, s, fs: FlightSession, new_published: int | None, reason: str, *, ssr_total: int | None = None
    ) -> SessionView:
        if new_published is None:
            transition(
                s,
                fs,
                S.NEEDS_MANUAL_REVIEW,
                reason + " (no new price given)",
                review_reason=reason + "; TBO gave no new price.",
                call_started_at=None,
            )
            self._alert_later(fs.id, f"Flight session #{fs.id} {fs.route}: {reason}; TBO gave no new price.")
            return self._view(fs)
        markup = Markup.for_org(self.settings.flight_markup, fs.org_id).on(new_published)
        pending_total = (
            new_published + (ssr_total if ssr_total is not None else fs.ssr_total_paise or 0) + markup
        )
        if ssr_total is not None:
            fs.ssr_total_paise = ssr_total
        transition(
            s,
            fs,
            S.PRICE_CHANGED,
            reason,
            detail={"new_published": new_published},
            pending_price_paise=new_published,
            price_change_accepted=False,
            call_started_at=None,
        )
        return self._view(
            fs,
            needs_confirmation=True,
            message=f"The price changed to {format_inr(pending_total)}.",
            customer_price_paise=pending_total,
        )

    def accept_price_change(self, session_id: int, *, accepted: bool) -> SessionView:
        """The user's answer to PRICE_CHANGED. Accepting re-captures any extra amount, then
        Ticket runs (again) with IsPriceChangeAccepted. Declining releases a hold or ends it."""
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state != S.PRICE_CHANGED:
                return self._view(fs, message="No price change is waiting for an answer.")
            if not accepted:
                if fs.tbo_booking_id and not fs.is_lcc:
                    held_id = fs.id
                else:
                    transition(
                        s,
                        fs,
                        S.FAILED,
                        "user declined the new price",
                        last_error="Declined the new price; nothing ticketed.",
                    )
                    return self._view(fs)
            else:
                held_id = None
        if held_id is not None:
            from traveldesk.ops.supplier.tbo.post import PostBooking

            return PostBooking(self).release(held_id, reason="user declined the new price")
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            new_pub = fs.pending_price_paise or fs.published_fare_paise or 0
            markup = Markup.for_org(self.settings.flight_markup, fs.org_id).on(new_pub)
            new_customer = new_pub + (fs.ssr_total_paise or 0) + markup
            req = PaymentRequest(
                session_id=fs.id,
                org_id=fs.org_id,
                user_ref=fs.user_ref,
                customer_price_paise=new_customer,
                wallet_amount_paise=new_pub + (fs.ssr_total_paise or 0),
                already_captured_paise=fs.authorised_paise or 0,
            )
        if new_customer > (req.already_captured_paise or 0):
            decision = self.payment.capture(req)  # the top-up
            if not decision.captured:
                if decision.manual_review:
                    return self._manual_review(session_id, decision.reason, only_from=(S.PRICE_CHANGED,))
                return self.view(session_id, errors=(FieldError("payment", "not_captured", decision.reason),))
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            old_pub = fs.published_fare_paise or new_pub
            net_new = (fs.net_payable_paise if fs.net_payable_paise is not None else old_pub) + (
                new_pub - old_pub
            )
            fs.net_payable_paise = net_new
            fs.published_fare_paise = new_pub
            fs.markup_paise = markup
            fs.customer_price_paise = new_customer
            fs.margin_paise = new_customer - (net_new + (fs.ssr_total_paise or 0))
            transition(
                s,
                fs,
                S.PAYMENT_CAPTURED,
                "user accepted the new price",
                authorised_paise=new_customer,
                price_change_accepted=True,
                pending_price_paise=None,
            )
        return self._pay_and_ticket(session_id)

    # --- reconciliation -------------------------------------------------------------------------

    def _reconcile_until_clear(self, session_id: int, *, definitive: bool) -> SessionView:
        """Poll GetBookingDetails until the outcome is clear, or hand over to ops."""
        while True:
            done = self.reconcile_once(session_id, definitive=definitive)
            if done:
                return self.view(session_id)
            with ops_db.session_scope() as s:
                fs = self._get(s, session_id)
                started = fs.call_started_at or fs.state_changed_at
            if self.clock() - started >= self.cfg.reconcile_give_up:
                return self._manual_review(
                    session_id,
                    "Booking outcome still unclear after polling GetBookingDetails. Do NOT rebook: check TBO first.",
                    only_from=(S.TICKETING, S.HOLDING),
                )
            self.sleep(self.cfg.poll_interval_s)

    def reconcile_once(self, session_id: int, *, definitive: bool = False) -> bool:
        """One GetBookingDetails look. True = the session's outcome is settled."""
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state not in (S.TICKETING, S.HOLDING):
                return True
            lead = next((p for p in (self._passengers(fs) if fs.pax_enc else []) if p.is_lead), None)
            try:
                dreq = R.details_request(
                    booking_id=fs.tbo_booking_id,
                    trace_id=fs.trace_id,
                    pnr=fs.pnr,
                    lead_first=lead.first_name if lead else None,
                    lead_last=lead.last_name if lead else None,
                )
            except ValueError:
                return False
            ctx = CallContext(
                session_id=fs.id, trace_id=fs.trace_id, booking_id=fs.tbo_booking_id, pnr=fs.pnr
            )
            state = fs.state
        try:
            details = R.read(self.client.call(m.Method.BOOKING_DETAILS, dreq, ctx=ctx))
        except TboTransportError:
            return False
        it = details.itinerary
        ticketed = False
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state != state:
                return True  # someone else settled it meanwhile
            if it is not None:
                if it.booking_id:
                    fs.tbo_booking_id = it.booking_id
                if it.pnr:
                    fs.pnr = it.pnr
            r = details.reading
            if state == S.TICKETING:
                if r == "ticketed":
                    fs.outcome_unknown = False
                    self._ticketed(s, fs, it, "ticketed (reconciled with GetBookingDetails)")
                    ticketed = True
                elif r == "held" and definitive:
                    transition(
                        s,
                        fs,
                        S.HELD,
                        "Ticket failed; the PNR is still held",
                        outcome_unknown=False,
                        call_started_at=None,
                    )
                    return True
                elif r in ("not_found", "failed", "cancelled") and definitive:
                    back = S.HELD if fs.pnr and not fs.is_lcc else S.FAILED
                    transition(
                        s,
                        fs,
                        back,
                        f"Ticket failed ({r}); nothing ticketed",
                        outcome_unknown=False,
                        call_started_at=None,
                    )
                    return True
                else:
                    return False
            else:  # HOLDING
                if r in ("held", "ticketed") and fs.pnr:
                    transition(
                        s,
                        fs,
                        S.HELD,
                        f"held (reconciled: {r})",
                        outcome_unknown=False,
                        call_started_at=None,
                        last_ticket_date=_ltd(it.last_ticket_date) if it else fs.last_ticket_date,
                    )
                    return True
                if r in ("not_found", "failed", "cancelled") and definitive:
                    transition(
                        s, fs, S.FAILED, f"Book failed ({r})", outcome_unknown=False, call_started_at=None
                    )
                    return True
                return False
        if ticketed:
            self._after_ticketed(session_id, fetch_details=False)
        return True

    def _ticketed(self, s, fs: FlightSession, it: m.FlightItinerary | None, reason: str) -> None:
        tickets = [
            p.ticket.ticket_number
            for p in (it.passengers if it else [])
            if p.ticket and p.ticket.ticket_number
        ]
        transition(
            s,
            fs,
            S.TICKETED,
            reason,
            ticket_numbers=tickets or fs.ticket_numbers,
            call_started_at=None,
            outcome_unknown=False,
            pending_price_paise=None,
        )

    def _after_ticketed(self, session_id: int, *, fetch_details: bool = True) -> None:
        """GetBookingDetails (ticket numbers) and the ledger. Neither can undo the ticket."""
        if fetch_details:
            try:
                with ops_db.session_scope() as s:
                    fs = self._get(s, session_id)
                    dreq = R.details_request(
                        booking_id=fs.tbo_booking_id,
                        trace_id=fs.trace_id,
                        pnr=None,
                        lead_first=None,
                        lead_last=None,
                    )
                    ctx = CallContext(
                        session_id=fs.id, trace_id=fs.trace_id, booking_id=fs.tbo_booking_id, pnr=fs.pnr
                    )
                details = R.read(self.client.call(m.Method.BOOKING_DETAILS, dreq, ctx=ctx))
                if details.ticket_numbers:
                    with ops_db.session_scope() as s:
                        self._get(s, session_id).ticket_numbers = details.ticket_numbers
            except Exception as e:  # noqa: BLE001 — the ticket exists; details are a bonus
                log.warning("GetBookingDetails after ticketing failed (session %s): %s", session_id, e)
        try:
            self._record_ledger(session_id)
        except Exception:  # noqa: BLE001 — never lose the ticket over bookkeeping
            log.exception("could not record ticketed session %s in the ledger", session_id)
            self._alert(f"Flight session #{session_id} is ticketed but not in the ledger; record it by hand.")

    def _record_ledger(self, session_id: int) -> None:
        from traveldesk.ops.models import Request
        from traveldesk.ops.records import record_booking
        from traveldesk.ops.supplier.base import BookingResult

        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.request_id is None or fs.booking_id is not None:
                return
            req = s.get(Request, fs.request_id)
            if req is None:
                return
            cost = (fs.published_fare_paise or 0) + (fs.ssr_total_paise or 0)
            result = BookingResult(
                state="ticketed",
                supplier_ref=str(fs.tbo_booking_id or fs.pnr),
                pnr=fs.pnr,
                fare_paise=cost,
                depart_at=fs.depart_at,
            )
            b = record_booking(
                s, req, supplier="tbo", result=result, route=fs.route, depart_at=fs.depart_at, fare_paise=cost
            )
            fs.booking_id = b.id

    # --- ops alerts / helpers -------------------------------------------------------------------

    def _manual_review(
        self, session_id: int, reason: str, *, only_from: tuple[FlightState, ...]
    ) -> SessionView:
        with ops_db.session_scope() as s:
            fs = self._get(s, session_id)
            if fs.state in only_from:
                transition(s, fs, S.NEEDS_MANUAL_REVIEW, reason, review_reason=reason)
            view = self._view(fs)
        self._alert(
            f":rotating_light: Flight session #{session_id} {view.route} needs manual review: {reason}"
            + (
                f" (PNR {view.pnr}, TBO booking {view.tbo_booking_id})"
                if view.pnr or view.tbo_booking_id
                else ""
            )
        )
        return view

    def _alert_later(self, session_id: int, text: str) -> None:
        threading.Thread(target=self._alert, args=(text,), daemon=True).start()

    def _alert(self, text: str) -> None:
        try:
            self.notifier.post(self.settings.ops_slack_channel or "#travel-ops", text)
        except Exception:  # noqa: BLE001 — an alert failure is logged, never raised into a booking
            log.exception("ops alert failed: %s", text)

    def _note_error(self, session_id: int, text: str) -> None:
        with ops_db.session_scope() as s:
            self._get(s, session_id).last_error = text[:2000]

    # --- the scheduler's sweep ----------------------------------------------------------------

    def sweep(self) -> dict[str, int]:
        """tbo_reconcile job: settle HOLDING/TICKETING sessions whose worker is gone (its call
        surely ended: started more than the Book/Ticket timeout ago)."""
        cutoff = self.clock() - timedelta(seconds=self.cfg.timeout_book_s + 30)
        with ops_db.session_scope() as s:
            ids = list(
                s.scalars(
                    select(FlightSession.id).where(
                        FlightSession.state.in_((S.HOLDING, S.TICKETING)),
                        FlightSession.call_started_at < cutoff,
                    )
                )
            )
        out = {"checked": 0, "settled": 0, "manual": 0}
        for sid in ids:
            out["checked"] += 1
            if self.reconcile_once(sid):
                out["settled"] += 1
                continue
            with ops_db.session_scope() as s:
                fs = self._get(s, sid)
                started = fs.call_started_at or fs.state_changed_at
            if self.clock() - started >= self.cfg.reconcile_give_up:
                self._manual_review(
                    sid,
                    "Booking outcome still unclear after polling GetBookingDetails. Do NOT rebook: check TBO first.",
                    only_from=(S.TICKETING, S.HOLDING),
                )
                out["manual"] += 1
        return out


def _published(it: m.FlightItinerary | None) -> int | None:
    if it is None or it.fare is None or not it.fare.published_fare:
        return None
    return to_paise(it.fare.published_fare)


def _ltd(v: str | None) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(v[:19])
    except ValueError:
        return None
    from datetime import UTC

    return (dt.replace(tzinfo=IST) if dt.tzinfo is None else dt).astimezone(UTC)
