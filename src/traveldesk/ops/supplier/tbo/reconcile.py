"""Reading GetBookingDetails: what state is a booking really in?

Used after every unclear Book/Ticket outcome: a timeout or network error, TicketStatus
0/2/3/5/6/9, or BookingId 0. The meaning of FlightItinerary.Status is not documented yet (Q12),
so the reading is conservative:
- "ticketed": a PNR and a ticket number on every passenger (or BOOKING_STATUS says so)
- "held": a PNR with no ticket numbers
- "in_process": TBO says the booking is under process
- "not_found": TBO answered with an error and no itinerary
- "unknown": anything else (keep polling, then hand to ops)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.client import Reply

Reading = Literal["ticketed", "held", "in_process", "cancelled", "failed", "not_found", "unknown"]


@dataclass(frozen=True)
class Details:
    reading: Reading
    itinerary: m.FlightItinerary | None
    message: str = ""

    @property
    def ticket_numbers(self) -> list[str]:
        it = self.itinerary
        if it is None:
            return []
        return [p.ticket.ticket_number for p in it.passengers if p.ticket and p.ticket.ticket_number]


def read(reply: Reply) -> Details:
    resp = m.BookingDetailsResponse.parse(reply.payload)
    msg = reply.error.error_message or ""
    if m.UNDER_PROCESS_TEXT in msg.lower():
        return Details("in_process", resp.itinerary, msg)
    it = resp.itinerary
    if it is None:
        return Details("not_found" if reply.error.error_code else "unknown", None, msg)
    if it.status is not None and it.status in m.BOOKING_STATUS:
        return Details(m.BOOKING_STATUS[it.status], it, msg)  # type: ignore[arg-type]
    pax = it.passengers
    if it.pnr and pax and all(p.ticket and p.ticket.ticket_number for p in pax):
        return Details("ticketed", it, msg)
    if it.pnr:
        return Details("held", it, msg)
    return Details("unknown", it, msg)


def details_request(
    *,
    booking_id: int | None,
    trace_id: str | None,
    pnr: str | None,
    lead_first: str | None,
    lead_last: str | None,
) -> m.BookingDetailsRequest:
    """BookingId when we have one (0 counts as none); else TraceId; else PNR + lead passenger name."""
    if booking_id:
        return m.BookingDetailsRequest(booking_id=booking_id)
    if trace_id:
        return m.BookingDetailsRequest(trace_id=trace_id)
    if pnr and lead_first and lead_last:
        return m.BookingDetailsRequest(pnr=pnr, first_name=lead_first, last_name=lead_last)
    raise ValueError("nothing to look the booking up by (no BookingId, TraceId or PNR + lead name)")
