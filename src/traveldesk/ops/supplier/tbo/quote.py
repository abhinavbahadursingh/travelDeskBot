"""FareQuote: the validation gate before Book/Ticket.

FareQuote re-prices the itinerary and returns the flags that decide what Book/Ticket must carry.
Book/Ticket payloads are built from the Quote (its fare breakdown and Requirements), never from
the Search result.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from datetime import datetime
from decimal import Decimal
from typing import Any

from traveldesk.ops.supplier.flight_provider import FlightOption, PaxKind
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.apilog import CallContext
from traveldesk.ops.supplier.tbo.client import TboClient
from traveldesk.ops.supplier.tbo.errors import TboError
from traveldesk.ops.supplier.tbo.fares import FareSummary, PaxTypeFare, summary_from_amounts
from traveldesk.ops.supplier.tbo.search import option_from_result

PAX_KIND = {m.PaxType.ADULT: PaxKind.ADULT, m.PaxType.CHILD: PaxKind.CHILD, m.PaxType.INFANT: PaxKind.INFANT}
PAX_TYPE = {v: k for k, v in PAX_KIND.items()}


@dataclass(frozen=True)
class Requirements:
    """FareQuote's flags, supplier-neutral."""

    gst_mandatory: bool = False
    gst_allowed: bool = False
    passport_at_book: bool = False
    passport_at_ticket: bool = False
    passport_full_detail_at_book: bool = False
    pan_at_book: bool = False
    pan_at_ticket: bool = False
    hold_allowed: bool = False
    hold_allowed_with_ssr: bool = False
    hold_mandatory_with_ssr: bool = False
    seat_mandatory: bool = False
    meal_mandatory: bool = False
    bookable_if_seat_not_available: bool = False
    first_name_format: str | None = None
    last_name_format: str | None = None

    def passport_needed(self, stage: str) -> bool:
        return self.passport_at_book if stage == "book" else self.passport_at_ticket or self.passport_at_book

    def pan_needed(self, stage: str) -> bool:
        return self.pan_at_book if stage == "book" else self.pan_at_ticket or self.pan_at_book

    @classmethod
    def from_result(cls, r: m.FareQuoteResult) -> Requirements:
        return cls(
            gst_mandatory=r.is_gst_mandatory,
            gst_allowed=r.gst_allowed,
            passport_at_book=r.is_passport_required_at_book,
            passport_at_ticket=r.is_passport_required_at_ticket,
            passport_full_detail_at_book=r.is_passport_full_detail_required_at_book,
            pan_at_book=r.is_pan_required_at_book,
            pan_at_ticket=r.is_pan_required_at_ticket,
            hold_allowed=r.is_hold_allowed,
            hold_allowed_with_ssr=r.is_hold_allowed_with_ssr,
            hold_mandatory_with_ssr=r.is_hold_mandatory_with_ssr,
            seat_mandatory=r.is_seat_mandatory,
            meal_mandatory=r.is_meal_mandatory,
            bookable_if_seat_not_available=r.is_bookable_if_seat_not_available,
            first_name_format=r.first_name_format,
            last_name_format=r.last_name_format,
        )


def summary_from_fare(f: m.Fare) -> FareSummary:
    return summary_from_amounts(
        published=f.published_fare,
        offered=f.offered_fare,
        commission=f.commission_earned,
        plb=f.plb_earned,
        incentive=f.incentive_earned,
        additional_txn_fee=f.additional_txn_fee_ofrd,  # Ofrd vs Pub: OPEN_QUESTIONS Q16
        tds=f.tds_on_commission + f.tds_on_plb + f.tds_on_incentive,
        gst=f.gst,
        discount=f.discount,
    )


def breakdown_from(rows: list[m.FareBreakdown]) -> tuple[PaxTypeFare, ...]:
    return tuple(
        PaxTypeFare(
            kind=PAX_KIND[r.passenger_type],
            count=r.passenger_count,
            base=r.base_fare,
            tax=r.tax,
            yq_tax=r.yq_tax,
            txn_fee_pub=r.additional_txn_fee_pub,
            txn_fee_ofrd=r.additional_txn_fee_ofrd,
        )
        for r in rows
    )


@dataclass(frozen=True)
class Quote:
    trace_id: str
    quote_index: str
    option: FlightOption
    fares: FareSummary
    breakdown: tuple[PaxTypeFare, ...]
    requirements: Requirements
    price_changed: bool
    detail_change: str | None  # FlightDetailChangeInfo: time or baggage changed
    previous_published_paise: int | None
    airline_remark: str | None
    quoted_at: datetime

    @property
    def needs_confirmation(self) -> bool:
        """The user must see and accept this quote before we book (price or details moved)."""
        moved = (
            self.previous_published_paise is not None
            and self.previous_published_paise != self.fares.published
        )
        return self.price_changed or moved or bool(self.detail_change)

    def to_json(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "quote_index": self.quote_index,
            "fares": self.fares.to_json(),
            "breakdown": [
                {
                    **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(b).items()},
                    "kind": b.kind.value,
                }
                for b in self.breakdown
            ],
            "requirements": asdict(self.requirements),
            "price_changed": self.price_changed,
            "detail_change": self.detail_change,
            "previous_published_paise": self.previous_published_paise,
            "airline_remark": self.airline_remark,
            "quoted_at": self.quoted_at.isoformat(),
            "option_raw": _jsonable(self.option.raw),
        }

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Quote:
        raw = m.FareQuoteResult.model_validate(d["option_raw"])
        return cls(
            trace_id=d["trace_id"],
            quote_index=d["quote_index"],
            option=option_from_result(raw, d["trace_id"]),
            fares=FareSummary.from_json(d["fares"]),
            breakdown=tuple(
                PaxTypeFare(
                    kind=PaxKind(b["kind"]),
                    count=int(b["count"]),
                    **{k: Decimal(b[k]) for k in ("base", "tax", "yq_tax", "txn_fee_pub", "txn_fee_ofrd")},
                )
                for b in d["breakdown"]
            ),
            requirements=Requirements(
                **{f.name: d["requirements"].get(f.name, f.default) for f in fields(Requirements)}
            ),
            price_changed=bool(d["price_changed"]),
            detail_change=d.get("detail_change"),
            previous_published_paise=d.get("previous_published_paise"),
            airline_remark=d.get("airline_remark"),
            quoted_at=datetime.fromisoformat(d["quoted_at"]),
        )


def _jsonable(v: Any) -> Any:
    """Decimals → exact strings (the model parses them back), so the quote fits a JSON column."""
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_jsonable(x) for x in v]
    if isinstance(v, Decimal):
        return str(v)
    return v


def parse_quote(
    resp: m.FareQuoteResponse, *, quote_index: str, previous_published_paise: int | None, quoted_at: datetime
) -> Quote:
    r = resp.result
    if r is None:
        raise TboError(
            f"TBO FareQuote returned no result: {resp.error.error_message}",
            method="FareQuote",
            error_code=resp.error.error_code or None,
        )
    trace = resp.trace_id or ""
    return Quote(
        trace_id=trace,
        quote_index=quote_index,
        option=option_from_result(r, trace),
        fares=summary_from_fare(r.fare),
        breakdown=breakdown_from(r.fare_breakdown),
        requirements=Requirements.from_result(r),
        price_changed=resp.is_price_changed,
        detail_change=r.flight_detail_change_info or None,
        previous_published_paise=previous_published_paise,
        airline_remark=r.airline_remark,
        quoted_at=quoted_at,
    )


def fare_quote(
    client: TboClient,
    trace_id: str,
    quote_index: str,
    *,
    previous_published_paise: int | None,
    now: datetime,
    ctx: CallContext | None = None,
) -> Quote:
    reply = client.call_ok(
        m.Method.FARE_QUOTE,
        m.FareQuoteRequest(trace_id=trace_id, result_index=quote_index),
        ctx=ctx or CallContext(trace_id=trace_id),
    )
    resp = m.FareQuoteResponse.parse(reply.payload)
    if not resp.trace_id:
        resp = resp.model_copy(update={"trace_id": trace_id})
    return parse_quote(
        resp, quote_index=quote_index, previous_published_paise=previous_published_paise, quoted_at=now
    )
