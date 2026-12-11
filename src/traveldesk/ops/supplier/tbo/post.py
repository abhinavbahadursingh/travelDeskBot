"""After booking: release holds, cancel, reissue (date change), cut-offs.

- ReleasePNRRequest: cancels an untouched hold; unpaid holds are released automatically
  `hold_release_margin` before LastTicketDate (tbo_reconcile job).
- Cancellation: GetCancellationCharges first (always shown to the user and confirmed), then
  SendChangeRequest; GetChangeRequestStatus later gives the refund. Online only for GDS, NDC and
  the LCCs TBO cancels online (6E, IX, SG, FZ, QP by default). Anything else, and medical,
  checked-in, partial and split-PNR cases → NEEDS_MANUAL_REVIEW + an ops alert.
- Reissue (full bookings only): Search with SearchType=1 + PNR + BookingId → FareQuote →
  TicketReIssue. The old session becomes REISSUED; a new session holds the new BookingId,
  same PNR.
- Cut-offs: a cancel/reissue must reach TBO 2 h (domestic) / 4 h (international) before the
  airline's cut-off; later requests are refused with a clear message.
- SendChangeRequest and TicketReIssue are never retried on a timeout: ops check by hand.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from traveldesk.ops import db as ops_db
from traveldesk.ops.supplier.base import SupplierUnsupported
from traveldesk.ops.supplier.flight_provider import BookingUnit, FieldError, FlightSearch, FlightSearchResult
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.apilog import CallContext
from traveldesk.ops.supplier.tbo.booking import BookingService, SessionView
from traveldesk.ops.supplier.tbo.errors import TboTransportError
from traveldesk.ops.supplier.tbo.payment import PaymentRequest
from traveldesk.ops.supplier.tbo.state import claim, transition
from traveldesk.ops.supplier.tbo.store import FlightSession, FlightState
from traveldesk.ops.units import fmt_ist, format_inr, to_paise

log = logging.getLogger("traveldesk.ops.supplier.tbo.post")
S = FlightState


@dataclass(frozen=True)
class CancelQuote:
    session_id: int
    charge_paise: int | None
    refund_paise: int | None
    remarks: str = ""


class PostBooking:
    def __init__(self, booking: BookingService):
        self.b = booking
        self.client = booking.client
        self.cfg = booking.cfg

    # --- holds ------------------------------------------------------------------------------

    def release(self, session_id: int, *, reason: str = "released") -> SessionView:
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            if fs.state not in (S.HELD, S.PRICE_CHANGED) or not fs.tbo_booking_id:
                return self.b._view(
                    fs,
                    errors=(FieldError("booking", "not_held", "Only an unticketed hold can be released."),),
                )
            raw = (fs.quote_json or {}).get("option_raw")
            source = m.FareQuoteResult.model_validate(raw).source if raw else None
            req = m.ReleasePnrRequest(booking_id=fs.tbo_booking_id, source=source)
            ctx = CallContext(
                session_id=fs.id, trace_id=fs.trace_id, booking_id=fs.tbo_booking_id, pnr=fs.pnr
            )
        try:
            reply = self.client.call(m.Method.RELEASE_PNR, req, ctx=ctx)
        except TboTransportError as e:
            return self.b._manual_review(
                session_id,
                f"ReleasePNRRequest got no answer ({e}); check the hold on TBO.",
                only_from=(S.HELD, S.PRICE_CHANGED),
            )
        if not reply.ok:
            return self.b._manual_review(
                session_id,
                f"ReleasePNRRequest failed: {reply.error.error_message}",
                only_from=(S.HELD, S.PRICE_CHANGED),
            )
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            transition(s, fs, S.RELEASED, f"hold released: {reason}")
            return self.b._view(fs)

    def release_due_holds(self) -> dict[str, int]:
        """Unpaid holds whose LastTicketDate is within the margin → released (never left to lapse
        silently, and never ticketed without payment)."""
        due_by = self.b.clock() + self.cfg.hold_release_margin
        with ops_db.session_scope() as s:
            ids = list(
                s.scalars(
                    select(FlightSession.id).where(
                        FlightSession.state == S.HELD,
                        FlightSession.last_ticket_date.is_not(None),
                        FlightSession.last_ticket_date <= due_by,
                    )
                )
            )
        released = 0
        for sid in ids:
            if self.release(sid, reason="unpaid before LastTicketDate").state == S.RELEASED.value:
                released += 1
        return {"released": released}

    # --- cut-offs / eligibility -------------------------------------------------------------

    def cutoff_error(self, fs: FlightSession, now: datetime) -> FieldError | None:
        if fs.depart_at is None:
            return None
        margin = self.cfg.cutoff_international if fs.is_international else self.cfg.cutoff_domestic
        deadline = fs.depart_at - self.cfg.airline_cutoff - margin
        if now > deadline:
            hours = int(margin.total_seconds() // 3600)
            return FieldError(
                "cutoff",
                "too_late",
                f"Too late to change this booking online: requests must reach the airline at least {hours} h before its cut-off (deadline was {fmt_ist(deadline)} IST). Call the airline or ops.",
            )
        return None

    def online_cancellable(self, fs: FlightSession) -> bool:
        if not fs.is_lcc:
            return True  # GDS and the NDC carriers
        return (fs.airline_code or "").upper() in self.cfg.online_cancel_lcc

    # --- cancellation --------------------------------------------------------------------------

    def cancellation_quote(
        self,
        session_id: int,
        *,
        partial: bool = False,
        medical: bool = False,
        checked_in: bool = False,
        split_pnr: bool = False,
    ) -> CancelQuote | SessionView:
        """Step 1: what cancelling costs. A SessionView back means it can't go online (see errors/state)."""
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            if fs.state != S.TICKETED or not fs.tbo_booking_id:
                return self.b._view(
                    fs,
                    errors=(
                        FieldError("booking", "not_ticketed", "Only a ticketed booking can be cancelled."),
                    ),
                )
            if (err := self.cutoff_error(fs, self.b.clock())) is not None:
                return self.b._view(fs, errors=(err,))
            manual = [
                why
                for flag, why in (
                    (partial, "partial cancellation"),
                    (medical, "medical case"),
                    (checked_in, "passenger already checked in"),
                    (split_pnr, "split PNR"),
                )
                if flag
            ]
            if not self.online_cancellable(fs):
                manual.append(f"{fs.airline_code} can't be cancelled online through TBO")
            booking_id, ctx = (
                fs.tbo_booking_id,
                CallContext(session_id=fs.id, trace_id=fs.trace_id, booking_id=fs.tbo_booking_id, pnr=fs.pnr),
            )
        if manual:
            return self.b._manual_review(
                session_id, "Cancellation needs TBO ops: " + ", ".join(manual) + ".", only_from=(S.TICKETED,)
            )
        reply = self.client.call_ok(
            m.Method.CANCELLATION_CHARGES, m.CancellationChargesRequest(booking_id=booking_id), ctx=ctx
        )
        r = m.CancellationChargesResponse.parse(reply.payload)
        q = CancelQuote(
            session_id,
            to_paise(r.cancellation_charge) if r.cancellation_charge is not None else None,
            to_paise(r.refund_amount) if r.refund_amount is not None else None,
            r.remarks or "",
        )
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            fs.quote_json = {
                **(fs.quote_json or {}),
                "cancel_quote": {
                    "charge": q.charge_paise,
                    "refund": q.refund_paise,
                    "at": self.b.clock().isoformat(),
                },
            }
        return q

    def cancel(self, session_id: int, *, accepted_charge_paise: int | None) -> SessionView:
        """Step 2: the user accepted the charge shown by cancellation_quote → SendChangeRequest."""
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            cq = (fs.quote_json or {}).get("cancel_quote")
            if fs.state != S.TICKETED or cq is None:
                return self.b._view(
                    fs, errors=(FieldError("cancel", "no_quote", "Get the cancellation charges first."),)
                )
            if accepted_charge_paise != cq.get("charge"):
                return self.b._view(
                    fs,
                    errors=(
                        FieldError(
                            "cancel",
                            "charge_mismatch",
                            f"The cancellation charge is {format_inr(cq.get('charge') or 0)}; confirm that amount.",
                        ),
                    ),
                )
            if (err := self.cutoff_error(fs, self.b.clock())) is not None:
                return self.b._view(fs, errors=(err,))
            req = m.SendChangeRequestRequest(
                booking_id=fs.tbo_booking_id or 0,
                request_type=m.ChangeRequestType.FULL_CANCELLATION,
                remarks="Cancelled at the traveller's request",
            )
            ctx = CallContext(
                session_id=fs.id, trace_id=fs.trace_id, booking_id=fs.tbo_booking_id, pnr=fs.pnr
            )
        if not claim(
            session_id,
            S.TICKETED,
            S.CANCEL_REQUESTED,
            "cancellation requested",
            now=self.b.clock(),
            outcome_unknown=True,
        ):
            return self.b.view(session_id, message="A change is already in progress for this booking.")
        try:
            reply = self.client.call(m.Method.SEND_CHANGE_REQUEST, req, ctx=ctx)
        except TboTransportError as e:
            return self.b._manual_review(
                session_id,
                f"SendChangeRequest got no answer ({e}). Do NOT resend: check TBO.",
                only_from=(S.CANCEL_REQUESTED,),
            )
        r = m.SendChangeRequestResponse.parse(reply.payload)
        if not reply.ok or not r.infos:
            with ops_db.session_scope() as s:
                fs = self.b._get(s, session_id)
                transition(
                    s,
                    fs,
                    S.TICKETED,
                    f"cancellation refused: {reply.error.error_message}",
                    last_error=reply.error.error_message,
                    outcome_unknown=False,
                )
                return self.b._view(
                    fs,
                    errors=(
                        FieldError(
                            "cancel", "refused", reply.error.error_message or "TBO refused the cancellation."
                        ),
                    ),
                )
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            fs.change_request_id = r.infos[0].change_request_id
            fs.outcome_unknown = False
            return self.b._view(fs, message="Cancellation requested; the refund follows.")

    def refresh_cancellation(self, session_id: int) -> SessionView:
        """GetChangeRequestStatus: the refund and charges once TBO has processed it."""
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            if fs.state != S.CANCEL_REQUESTED or not fs.change_request_id:
                return self.b._view(fs)
            crid, ctx = (
                fs.change_request_id,
                CallContext(session_id=fs.id, booking_id=fs.tbo_booking_id, pnr=fs.pnr),
            )
        r = m.ChangeRequestStatusResponse.parse(
            self.client.call_ok(
                m.Method.CHANGE_REQUEST_STATUS, m.ChangeRequestStatusRequest(change_request_id=crid), ctx=ctx
            ).payload
        )
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            if r.status in m.CHANGE_REQUEST_DONE:
                transition(
                    s,
                    fs,
                    S.CANCELLED,
                    "cancelled; refund settled",
                    refund_paise=to_paise(r.refunded_amount) if r.refunded_amount is not None else None,
                    cancellation_charge_paise=to_paise(
                        (r.cancellation_charge or 0) + (r.service_tax_on_raf or 0)
                    ),
                )
            return self.b._view(fs)

    # --- reissue --------------------------------------------------------------------------------

    def reissue_search(self, session_id: int, search: FlightSearch) -> FlightSearchResult | SessionView:
        """Search for the new date with SearchType=1 + PNR + BookingId (full bookings only)."""
        with ops_db.session_scope() as s:
            fs = self.b._get(s, session_id)
            if fs.state != S.TICKETED or not fs.tbo_booking_id or not fs.pnr:
                return self.b._view(
                    fs,
                    errors=(
                        FieldError("reissue", "not_ticketed", "Only a ticketed booking can be changed."),
                    ),
                )
            if (err := self.cutoff_error(fs, self.b.clock())) is not None:
                return self.b._view(fs, errors=(err,))
            pnr, bid = fs.pnr, fs.tbo_booking_id
        from dataclasses import replace

        return self.b.search_service.search(
            replace(search, reissue_pnr=pnr, reissue_booking_id=bid), enrich=False
        )

    def reissue_quote(self, session_id: int, result: FlightSearchResult, unit: BookingUnit) -> SessionView:
        """FareQuote the new flight (it carries the supplier's reissue charge) in a new session
        that copies the passengers. The user confirms its price before reissue()."""
        with ops_db.session_scope() as s:
            old = self.b._get(s, session_id)
            n = (
                s.scalar(
                    select(FlightSession.id)
                    .where(FlightSession.reissued_from_id == old.id)
                    .order_by(FlightSession.id.desc())
                )
                or 0
            )
            key = f"{old.idempotency_key}:reissue:{n + 1}"[:128]
            trip, org, user, channel, req_id, pax_enc, pax_key = (
                old.trip_key,
                old.org_id,
                old.user_ref,
                old.channel,
                old.request_id,
                old.pax_enc,
                old.pax_key,
            )
        v = self.b.open(
            idempotency_key=key,
            result=result,
            unit=unit,
            trip_key=trip,
            org_id=org,
            user_ref=user,
            channel=channel,
            request_id=req_id,
        )
        with ops_db.session_scope() as s:
            new = self.b._get(s, v.id)
            new.reissued_from_id = session_id
            new.pax_enc, new.pax_key = pax_enc, pax_key
        return self.b.quote(v.id)

    def reissue(self, new_session_id: int) -> SessionView:
        """TicketReIssue for a confirmed reissue quote: pay → balance → TicketReIssue (never retried)."""
        with ops_db.session_scope() as s:
            new = self.b._get(s, new_session_id)
            if new.reissued_from_id is None or new.state != S.QUOTED:
                return self.b._view(
                    new, errors=(FieldError("reissue", "not_ready", "Quote the new flight first."),)
                )
            if new.authorised_paise is None or new.authorised_paise != new.customer_price_paise:
                return self.b._view(
                    new,
                    needs_confirmation=True,
                    errors=(FieldError("price", "unconfirmed", "Confirm the change fee first."),),
                )
            old = self.b._get(s, new.reissued_from_id)
            if old.state != S.TICKETED or not old.tbo_booking_id or not old.pnr:
                return self.b._view(
                    new,
                    errors=(
                        FieldError(
                            "reissue", "old_not_ticketed", "The original booking is no longer ticketed."
                        ),
                    ),
                )
            if (err := self.cutoff_error(old, self.b.clock())) is not None:
                return self.b._view(new, errors=(err,))
            preq = PaymentRequest(
                new.id,
                new.org_id,
                new.user_ref,
                new.customer_price_paise or 0,
                (new.published_fare_paise or 0) + (new.ssr_total_paise or 0),
            )
            req = m.TicketReissueRequest(
                trace_id=new.trace_id or "",
                result_index=(new.result_index or "").split(",")[0],
                booking_id=old.tbo_booking_id,
                pnr=old.pnr,
            )
            old_id = old.id
            ctx = CallContext(
                session_id=new.id, trace_id=new.trace_id, booking_id=old.tbo_booking_id, pnr=old.pnr
            )
        decision = self.b.payment.capture(preq)
        if not decision.captured:
            if decision.manual_review:
                return self.b._manual_review(new_session_id, decision.reason, only_from=(S.QUOTED,))
            return self.b.view(
                new_session_id, errors=(FieldError("payment", "not_captured", decision.reason),)
            )
        if not claim(
            new_session_id,
            S.QUOTED,
            S.PAYMENT_CAPTURED,
            f"reissue payment captured ({self.b.payment.name})",
            now=self.b.clock(),
        ):
            return self.b.view(new_session_id, message="Another worker is already reissuing this.")
        if self.b.balance_paise() < preq.wallet_amount_paise:
            return self.b._manual_review(
                new_session_id,
                "TBO wallet too low for the reissue. Not reissued.",
                only_from=(S.PAYMENT_CAPTURED,),
            )
        now = self.b.clock()
        if not claim(
            new_session_id,
            S.PAYMENT_CAPTURED,
            S.TICKETING,
            "TicketReIssue started",
            now=now,
            ticket_calls=FlightSession.ticket_calls + 1,
            call_started_at=now,
            outcome_unknown=True,
        ):
            return self.b.view(new_session_id, message="Another worker is already reissuing this.")
        try:
            reply = self.client.call(m.Method.TICKET_REISSUE, req, ctx=ctx)
        except TboTransportError as e:
            return self.b._manual_review(
                new_session_id,
                f"TicketReIssue got no answer ({e}). Do NOT resend: check TBO.",
                only_from=(S.TICKETING,),
            )
        o = m.BookingCallResponse.parse(reply.payload).outcome
        with ops_db.session_scope() as s:
            new = self.b._get(s, new_session_id)
            old = self.b._get(s, old_id)
            if reply.ok and o.booking_id:
                transition(
                    s,
                    new,
                    S.TICKETED,
                    "reissued",
                    tbo_booking_id=o.booking_id,
                    pnr=o.pnr or old.pnr,
                    outcome_unknown=False,
                    call_started_at=None,
                )
                transition(s, old, S.REISSUED, f"reissued as session #{new.id} (BookingId {o.booking_id})")
                return self.b._view(new)
            unclear = reply.ok or o.ticket_status in (
                None,
                m.TicketStatus.IN_PROGRESS,
                m.TicketStatus.OTHER_ERROR,
            )
            if not unclear:  # an explicit refusal: nothing changed on the old ticket
                transition(
                    s,
                    new,
                    S.FAILED,
                    f"reissue refused: {reply.error.error_message}",
                    outcome_unknown=False,
                    last_error=reply.error.error_message,
                )
                return self.b._view(
                    new,
                    errors=(
                        FieldError(
                            "reissue", "refused", reply.error.error_message or "TBO refused the change."
                        ),
                    ),
                )
        return self.b._manual_review(
            new_session_id,
            "TicketReIssue outcome unclear. Do NOT resend: check TBO.",
            only_from=(S.TICKETING,),
        )

    # --- air amendment ----------------------------------------------------------------------------

    def air_amendment(self, session_id: int) -> SessionView:
        """Post-ticket SSR. Behind TBO_AIR_AMENDMENT_ENABLED until TBO confirms the endpoint (Q5)."""
        if not self.cfg.air_amendment_enabled:
            raise SupplierUnsupported(
                "Air Amendment is switched off (TBO_AIR_AMENDMENT_ENABLED); its endpoint is unconfirmed (Q5)."
            )
        raise SupplierUnsupported(
            "Air Amendment is not built yet: waiting for TBO to confirm the endpoint (Q5)."
        )
