"""Fare maths: per-passenger fare splitting and the pricing model. Pure functions, no I/O.

Fare splitting (the top certification failure): Book/Ticket carry fares per passenger, taken
from FareQuote's FareBreakdown for each passenger type divided by its PassengerCount
(base 4000 for 2 adults → 2000 each). Rounding (OPEN_QUESTIONS Q13): each share is rounded to
2 dp ROUND_HALF_UP and the remainder (±) goes on the first passenger of that type, so the
per-passenger amounts always add up exactly to FareQuote's total.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from decimal import ROUND_HALF_UP, Decimal

from traveldesk.ops.supplier.flight_provider import FieldError, FieldErrors, PaxKind
from traveldesk.ops.units import to_paise

log = logging.getLogger("traveldesk.ops.supplier.tbo.fares")

CENT = Decimal("0.01")


@dataclass(frozen=True)
class PaxTypeFare:
    """One FareBreakdown row: totals for all passengers of this type."""

    kind: PaxKind
    count: int
    base: Decimal
    tax: Decimal
    yq_tax: Decimal = Decimal(0)
    txn_fee_pub: Decimal = Decimal(0)
    txn_fee_ofrd: Decimal = Decimal(0)


@dataclass(frozen=True)
class PaxFareShare:
    """One passenger's fare, as it goes into Book/Ticket."""

    kind: PaxKind
    base: Decimal
    tax: Decimal
    yq_tax: Decimal = Decimal(0)
    txn_fee_pub: Decimal = Decimal(0)
    txn_fee_ofrd: Decimal = Decimal(0)


_AMOUNTS = ("base", "tax", "yq_tax", "txn_fee_pub", "txn_fee_ofrd")


def split_amount(total: Decimal, count: int) -> list[Decimal]:
    """total ÷ count, each rounded to 2 dp HALF_UP; the remainder on the first share."""
    if count < 1:
        raise ValueError("count must be ≥ 1")
    total = Decimal(total)
    each = (total / count).quantize(CENT, rounding=ROUND_HALF_UP)
    shares = [each] * count
    shares[0] = total - each * (count - 1)
    return shares


def split_fares(breakdown: Sequence[PaxTypeFare], passengers: Sequence[PaxKind]) -> list[PaxFareShare]:
    """Per-passenger fares, in the order of `passengers`. Every passenger type must have a
    breakdown row whose PassengerCount equals the number of such passengers."""
    rows: Mapping[PaxKind, PaxTypeFare] = {r.kind: r for r in breakdown}
    counts = {k: sum(1 for p in passengers if p == k) for k in PaxKind}
    errs = []
    for kind, n in counts.items():
        row = rows.get(kind)
        if n and row is None:
            errs.append(
                FieldError(
                    "fare_breakdown", "missing_type", f"FareQuote has no fare for {kind.value} passengers."
                )
            )
        elif row is not None and row.count != n:
            errs.append(
                FieldError(
                    "fare_breakdown",
                    "count_mismatch",
                    f"FareQuote prices {row.count} {kind.value}, the booking has {n}.",
                )
            )
    if errs:
        raise FieldErrors(errs, "fare split")
    split: dict[PaxKind, dict[str, list[Decimal]]] = {
        kind: {a: split_amount(getattr(row, a), row.count) for a in _AMOUNTS}
        for kind, row in rows.items()
        if counts[kind]
    }
    seen = dict.fromkeys(PaxKind, 0)
    out = []
    for kind in passengers:
        i = seen[kind]
        seen[kind] += 1
        out.append(PaxFareShare(kind, **{a: split[kind][a][i] for a in _AMOUNTS}))
    return out


# --- pricing ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class FareSummary:
    """FareQuote's Fare, in paise."""

    published: int
    offered: int
    commission: int = 0
    plb: int = 0
    incentive: int = 0
    additional_txn_fee: int = 0
    tds: int = 0  # on commission + PLB + incentive
    gst: int = 0
    discount: int = 0

    @property
    def net_payable(self) -> int:
        """PublishedFare − (commission + incentive + PLB + additional txn fee) + TDS on those + GST."""
        return (
            self.published
            - (self.commission + self.incentive + self.plb + self.additional_txn_fee)
            + self.tds
            + self.gst
        )

    def to_json(self) -> dict[str, int]:
        return {f.name: getattr(self, f.name) for f in fields(self)}

    @classmethod
    def from_json(cls, d: Mapping[str, int]) -> FareSummary:
        return cls(**{f.name: int(d.get(f.name) or 0) for f in fields(cls)})


def summary_from_amounts(
    *,
    published: Decimal,
    offered: Decimal,
    commission: Decimal = Decimal(0),
    plb: Decimal = Decimal(0),
    incentive: Decimal = Decimal(0),
    additional_txn_fee: Decimal = Decimal(0),
    tds: Decimal = Decimal(0),
    gst: Decimal = Decimal(0),
    discount: Decimal = Decimal(0),
) -> FareSummary:
    s = FareSummary(
        published=to_paise(published),
        offered=to_paise(offered),
        commission=to_paise(commission),
        plb=to_paise(plb),
        incentive=to_paise(incentive),
        additional_txn_fee=to_paise(additional_txn_fee),
        tds=to_paise(tds),
        gst=to_paise(gst),
        discount=to_paise(discount),
    )
    if s.discount:
        log.warning("TBO returned Discount=%s; it should always be 0 for API customers", discount)
    return s


@dataclass(frozen=True)
class Markup:
    pct: Decimal = Decimal(0)
    flat_paise: int = 0

    def on(self, published_paise: int) -> int:
        pct_part = (Decimal(published_paise) * self.pct / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        return int(pct_part) + self.flat_paise

    @classmethod
    def for_org(cls, table: Mapping[str, Mapping[str, float]], org_id: int | None) -> Markup:
        """FLIGHT_MARKUP: {"<org id>": {"pct": .., "flat_paise": ..}, "default": {...}}; else 0."""
        row = table.get(str(org_id)) if org_id is not None else None
        row = row or table.get("default") or {}
        return cls(pct=Decimal(str(row.get("pct", 0))), flat_paise=int(row.get("flat_paise", 0)))


@dataclass(frozen=True)
class Price:
    published: int
    ssr_total: int
    markup: int
    net_payable: int

    @property
    def customer_price(self) -> int:
        """What the customer pays: PublishedFare + SSRs + our markup."""
        return self.published + self.ssr_total + self.markup

    @property
    def wallet_deduction(self) -> int:
        """At most what TBO takes from the wallet at Ticket (Q11: published, not net)."""
        return self.published + self.ssr_total

    @property
    def margin(self) -> int:
        """Customer price − what TBO keeps (net payable + SSRs, which pass straight through)."""
        return self.customer_price - (self.net_payable + self.ssr_total)


def price(summary: FareSummary, *, ssr_total_paise: int = 0, markup: Markup = Markup()) -> Price:
    return Price(
        published=summary.published,
        ssr_total=ssr_total_paise,
        markup=markup.on(summary.published),
        net_payable=summary.net_payable,
    )
