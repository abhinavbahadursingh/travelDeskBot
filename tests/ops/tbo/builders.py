"""Builders for mock TBO payloads, from the wire models only."""

from __future__ import annotations

from decimal import Decimal

from traveldesk.ops.supplier.tbo import models as m


def seg(
    airline="6E",
    number="204",
    origin="DEL",
    dest="BOM",
    dep="2026-12-20T08:00:00",
    arr="2026-12-20T10:10:00",
    *,
    trip=1,
    baggage=None,
    cabin_baggage=None,
):
    return m.FlightSegment(
        airline=m.Airline(code=airline, name=f"{airline} Air", flight_number=number),
        origin=m.SegmentOrigin(airport=m.Airport(code=origin, city_name=origin), dep_time=dep),
        destination=m.SegmentDestination(airport=m.Airport(code=dest, city_name=dest), arr_time=arr),
        trip_indicator=trip,
        baggage=baggage,
        cabin_baggage=cabin_baggage,
    )


def fare(published="5000", offered="4800", base="4000", tax="1000", **kw):
    return m.Fare(
        published_fare=Decimal(published),
        offered_fare=Decimal(offered),
        base_fare=Decimal(base),
        tax=Decimal(tax),
        **{k: Decimal(str(v)) for k, v in kw.items()},
    )


def breakdown(pax_type=m.PaxType.ADULT, count=1, base="4000", tax="1000", **kw):
    return m.FareBreakdown(
        passenger_type=pax_type,
        passenger_count=count,
        base_fare=Decimal(base),
        tax=Decimal(tax),
        **{k: Decimal(str(v)) for k, v in kw.items()},
    )


def result(
    index="OB1",
    *,
    segments=None,
    lcc=True,
    published="5000",
    offered="4800",
    smart=None,
    breakdowns=None,
    **kw,
):
    segs = segments if segments is not None else [[seg()]]
    return m.SearchResult(
        result_index=index,
        is_lcc=lcc,
        fare=fare(published, offered),
        fare_breakdown=breakdowns or [breakdown()],
        segments=segs,
        smart_choice_ranking=smart,
        **kw,
    )


def search_response(*groups, trace="TR-1"):
    return m.SearchResponse(trace_id=trace, results=[list(g) for g in groups]).wrap()


def quote_result(index="OB1", *, lcc=True, breakdowns=None, published="5000", segments=None, **flags):
    base = result(index, lcc=lcc, breakdowns=breakdowns, published=published, segments=segments)
    return m.FareQuoteResult(**{**base.model_dump(by_alias=False), **flags})


def quote_response(index="OB1", *, trace="TR-1", price_changed=False, **kw):
    return m.FareQuoteResponse(
        trace_id=trace, is_price_changed=price_changed, result=quote_result(index, **kw)
    ).wrap()


FAMILY_BREAKDOWN = [
    breakdown(m.PaxType.ADULT, 2, base="8000", tax="2000.01"),
    breakdown(m.PaxType.CHILD, 1, base="3000", tax="700"),
    breakdown(m.PaxType.INFANT, 1, base="1500", tax="200"),
]


def ssr_opt(code, price="0", origin="DEL", dest="DXB", **kw):
    return m.SsrOptionWire(code=code, price=Decimal(price), origin=origin, destination=dest, **kw)


def ssr_response(*, bags=(), meals=(), seats=(), nonlcc_meals=(), nonlcc_seats=()):
    return m.SsrResponse(
        baggage=[list(bags)] if bags else [],
        meal_dynamic=[list(meals)] if meals else [],
        seat_dynamic=[m.SeatDynamicBlock(segment_seats=[m.SegmentSeat(rows=[m.SeatRow(seats=list(seats))])])]
        if seats
        else [],
        meal=list(nonlcc_meals),
        seat_preference=list(nonlcc_seats),
    ).wrap()


def itinerary(
    pnr="PNR001", booking_id=1001, *, tickets=True, published=None, last_ticket_date=None, pax=("Ravi",)
):
    return m.FlightItinerary(
        booking_id=booking_id,
        pnr=pnr,
        last_ticket_date=last_ticket_date,
        fare=fare(published) if published else None,
        passengers=[
            m.ItineraryPassenger(
                pax_id=i + 1,
                first_name=n,
                ticket=m.Ticket(ticket_id=50 + i, ticket_number=f"TKT{i}") if tickets else None,
            )
            for i, n in enumerate(pax)
        ],
    )


def booking_reply(
    status=m.TicketStatus.SUCCESS,
    *,
    pnr="PNR001",
    booking_id=1001,
    price_changed=False,
    published=None,
    tickets=True,
    error=None,
    last_ticket_date=None,
):
    return m.BookingCallResponse(
        trace_id="TR-1",
        error=error or m.Error(),
        outcome=m.BookingOutcome(
            pnr=pnr,
            booking_id=booking_id,
            ticket_status=status,
            is_price_changed=price_changed,
            itinerary=itinerary(
                pnr, booking_id, tickets=tickets, published=published, last_ticket_date=last_ticket_date
            )
            if (pnr or published)
            else None,
        ),
    ).wrap()


def details(reading="ticketed", *, pnr="PNR001", booking_id=1001):
    if reading == "under_process":
        return m.BookingDetailsResponse(
            error=m.Error(error_code=2, error_message="Booking is under process")
        ).wrap()
    if reading == "not_found":
        return m.BookingDetailsResponse(error=m.Error(error_code=3, error_message="No booking found")).wrap()
    return m.BookingDetailsResponse(
        itinerary=itinerary(pnr, booking_id, tickets=reading == "ticketed")
    ).wrap()
