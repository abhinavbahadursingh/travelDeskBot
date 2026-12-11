"""Book/Ticket payloads, built from the FareQuote (fares + flags) and the validated passengers.

- Per-passenger Fare = FareQuote FareBreakdown ÷ PassengerCount (fares.split_fares).
- GST details on the lead passenger when IsGSTMandatory, or when GSTAllowed and the company's GST
  details are configured (our own bookings: input tax credit).
- Passport fields when pax.passport_rule says so; issue date + country only for "full".
- PAN for adults / GuardianDetails for children and infants when the fare needs a PAN.
- LCC: Baggage/MealDynamic/SeatDynamic are arrays, never null (empty when nothing is chosen).
  Non-LCC: Meal/Seat single objects (requests only), no baggage.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from traveldesk.ops.settings import OpsSettings
from traveldesk.ops.supplier.flight_provider import Gender, Passenger, PaxKind
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.fares import PaxFareShare, split_fares
from traveldesk.ops.supplier.tbo.pax import PaxContext, passport_rule
from traveldesk.ops.supplier.tbo.quote import PAX_TYPE, Quote

_GENDER = {Gender.MALE: m.Gender.MALE, Gender.FEMALE: m.Gender.FEMALE}


@dataclass(frozen=True)
class GstDetails:
    number: str
    company_name: str
    email: str
    phone: str
    address: str

    @classmethod
    def from_settings(cls, s: OpsSettings) -> GstDetails | None:
        vals = (s.company_gstin, s.company_name, s.company_email, s.company_phone, s.company_address)
        return cls(*vals) if all(vals) else None


@dataclass(frozen=True)
class PaxSsrWire:
    """One passenger's chosen SSRs, already in wire form (built by ssr.py)."""

    baggage: list[m.SsrOptionWire] = field(default_factory=list)
    meal_dynamic: list[m.SsrOptionWire] = field(default_factory=list)
    seat_dynamic: list[m.SsrOptionWire] = field(default_factory=list)
    meal: m.NonLccPreference | None = None
    seat: m.NonLccPreference | None = None


def _dt(d: date | None) -> datetime | None:
    return datetime(d.year, d.month, d.day) if d else None


def _pax_fare(share: PaxFareShare) -> m.PaxFare:
    return m.PaxFare(
        base_fare=share.base,
        tax=share.tax,
        yq_tax=share.yq_tax,
        additional_txn_fee_pub=share.txn_fee_pub,
        additional_txn_fee_ofrd=share.txn_fee_ofrd,
    )


def build_passengers(
    passengers: Sequence[Passenger],
    quote: Quote,
    ctx: PaxContext,
    *,
    gst: GstDetails | None = None,
    ssr: Sequence[PaxSsrWire] | None = None,
) -> list[m.PassengerWire]:
    """Passengers must already be validated (pax.validate) for ctx.stage."""
    shares = split_fares(quote.breakdown, [p.kind for p in passengers])
    req = quote.requirements
    send_gst = gst is not None and (req.gst_mandatory or req.gst_allowed)
    pan_needed = req.pan_needed(ctx.stage)
    out = []
    for i, (p, share) in enumerate(zip(passengers, shares, strict=True)):
        rule = passport_rule(ctx, p.kind)
        chosen = ssr[i] if ssr is not None else PaxSsrWire()
        wire = m.PassengerWire(
            title=p.title or "",
            first_name=p.first_name or "",
            last_name=p.last_name or "",
            pax_type=PAX_TYPE[p.kind],
            date_of_birth=_dt(p.date_of_birth),
            gender=_GENDER[p.gender] if p.gender else m.Gender.MALE,
            contact_no=p.phone,
            cell_country_code=p.cell_country_code,
            email=p.email,
            is_lead_pax=p.is_lead,
            address_line1=p.address,
            city=p.city,
            country_code=p.country_code,
            nationality=p.nationality if rule else None,
            passport_no=p.passport_no if rule else None,
            passport_expiry=_dt(p.passport_expiry) if rule else None,
            passport_issue_date=_dt(p.passport_issue_date) if rule == "full" else None,
            passport_issue_country=p.passport_issue_country if rule == "full" else None,
            pan=p.pan if (pan_needed and p.kind == PaxKind.ADULT) else None,
            guardian_details=(
                m.GuardianDetails(
                    title=p.guardian.title,
                    first_name=p.guardian.first_name,
                    last_name=p.guardian.last_name,
                    pan=p.guardian.pan,
                    passport_no=p.guardian.passport_no,
                )
                if pan_needed and p.kind != PaxKind.ADULT and p.guardian
                else None
            ),
            fare=_pax_fare(share),
        )
        if send_gst and p.is_lead and gst is not None:
            wire = wire.model_copy(
                update={
                    "gst_number": gst.number,
                    "gst_company_name": gst.company_name,
                    "gst_company_email": gst.email,
                    "gst_company_contact_number": gst.phone,
                    "gst_company_address": gst.address,
                }
            )
        if ctx.is_lcc:
            wire = wire.model_copy(
                update={
                    "baggage": list(chosen.baggage),
                    "meal_dynamic": list(chosen.meal_dynamic),
                    "seat_dynamic": list(chosen.seat_dynamic),
                }
            )
        else:
            wire = wire.model_copy(update={"meal": chosen.meal, "seat": chosen.seat})
        out.append(wire)
    return out


def book_request(
    quote: Quote,
    book_index: str,
    passengers: list[m.PassengerWire],
    *,
    agent_ref: str | None = None,
    allow_without_seat: bool = False,
) -> m.BookRequest:
    return m.BookRequest(
        trace_id=quote.trace_id,
        result_index=book_index,
        passengers=passengers,
        agent_reference_no=agent_ref,
        is_allow_booking_without_seat=True
        if (allow_without_seat and quote.requirements.bookable_if_seat_not_available)
        else None,
    )


def ticket_request_direct(
    quote: Quote,
    book_index: str,
    passengers: list[m.PassengerWire],
    *,
    accept_price_change: bool = False,
    agent_ref: str | None = None,
    allow_without_seat: bool = False,
) -> m.TicketRequest:
    """LCC straight to Ticket: everything (passengers + SSR) goes in this one call."""
    return m.TicketRequest(
        trace_id=quote.trace_id,
        result_index=book_index,
        passengers=passengers,
        is_price_change_accepted=True if accept_price_change else None,
        agent_reference_no=agent_ref,
        is_allow_booking_without_seat=True
        if (allow_without_seat and quote.requirements.bookable_if_seat_not_available)
        else None,
    )


def ticket_request_held(
    trace_id: str,
    pnr: str,
    booking_id: int,
    *,
    passports: list[m.TicketPassport] | None = None,
    accept_price_change: bool = False,
) -> m.TicketRequest:
    """Ticket a held booking (non-LCC, or an LCC held with Book first: Q14): PNR + BookingId."""
    return m.TicketRequest(
        trace_id=trace_id,
        pnr=pnr,
        booking_id=booking_id,
        passport=passports or None,
        is_price_change_accepted=True if accept_price_change else None,
    )
