"""Payment sources: who pays for a ticket, and when the money counts as captured.

Order (non-negotiable): capture the customer's payment → GetAgencyBalance → Ticket. TBO has no
payment gateway and deducts from our prepaid wallet only at Ticket.

CompanyFunded (the only source today): PAYMENT_CAPTURED means
  1. the request is authorised: auto-approved for now; the `authorise` hook is where the travel
     policy check / manager approval goes;
  2. and GetAgencyBalance covers what Ticket will deduct (fare + SSR).
A short balance → NEEDS_MANUAL_REVIEW + an ops alert, and no Ticket call.

A gateway source (Razorpay etc.) slots in later as a second PaymentSource.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from traveldesk.ops.units import format_inr


@dataclass(frozen=True)
class PaymentRequest:
    session_id: int
    org_id: int | None
    user_ref: str | None
    customer_price_paise: int  # what the customer is charged
    wallet_amount_paise: int  # what TBO will deduct at Ticket (fare + SSR)
    already_captured_paise: int = 0  # a price-change top-up captures only the difference


@dataclass(frozen=True)
class PaymentDecision:
    captured: bool
    reason: str
    manual_review: bool = False  # True: stop and alert ops (e.g. wallet short)
    ref: str | None = None


@runtime_checkable
class PaymentSource(Protocol):
    name: str

    def capture(self, req: PaymentRequest) -> PaymentDecision: ...


Authoriser = Callable[[PaymentRequest], tuple[bool, str]]


def auto_approve(_req: PaymentRequest) -> tuple[bool, str]:
    # HOOK: travel policy check / manager approval goes here (traveldesk.policy).
    return True, "auto-approved (no approval step yet)"


class CompanyFunded:
    name = "company_funded"

    def __init__(self, balance_paise: Callable[[], int], authorise: Authoriser = auto_approve):
        self._balance = balance_paise
        self._authorise = authorise

    def capture(self, req: PaymentRequest) -> PaymentDecision:
        ok, why = self._authorise(req)
        if not ok:
            return PaymentDecision(False, f"not authorised: {why}")
        balance = self._balance()
        if balance < req.wallet_amount_paise:
            return PaymentDecision(
                False,
                f"TBO wallet balance {format_inr(balance)} is below the {format_inr(req.wallet_amount_paise)} this ticket needs",
                manual_review=True,
            )
        return PaymentDecision(True, why, ref=f"company:{req.session_id}")
