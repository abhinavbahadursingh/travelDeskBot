"""Convert a non-INR booking amount to INR paise at the booking date's rate.

Rates are the ECB daily reference rates, fetched from the Frankfurter API
(FX_API_BASE, no key). Only a currency code and a date are sent. On a weekend
or holiday Frankfurter answers with the last published rate; its own date is
kept as `rate_date`. Each (currency, day) is fetched once and cached in
ops_fx_rates, so a booking always converts the same way.

If the API can't be reached the caller gets FxUnavailable and the booking is
left for the ledger catch-up job (ops.legacy.catch_up) to record later.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import httpx
from sqlalchemy import select

from traveldesk.ops import db as ops_db
from traveldesk.ops.models import FxRate
from traveldesk.ops.settings import get_settings

log = logging.getLogger("traveldesk.ops.fx")

SOURCE = "ECB via Frankfurter"


class FxUnavailable(Exception):
    """No INR rate for this currency and day (API down, unknown currency, bad answer)."""


@dataclass(frozen=True)
class Conversion:
    paise: int  # INR, what the ledger records
    currency: str  # original
    amount: Decimal  # original
    rate: Decimal  # INR per 1 unit of `currency`
    rate_date: date


def _fetch(currency: str, on: date) -> tuple[Decimal, date]:
    base = get_settings().fx_api_base.rstrip("/")
    try:
        resp = httpx.get(f"{base}/{on.isoformat()}", params={"from": currency, "to": "INR"}, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        rate = Decimal(str(data["rates"]["INR"]))
        rate_date = date.fromisoformat(str(data.get("date") or on.isoformat()))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, InvalidOperation) as e:
        raise FxUnavailable(f"no {currency}→INR rate for {on}: {type(e).__name__}") from e
    if not rate.is_finite() or rate <= 0:
        raise FxUnavailable(f"bad {currency}→INR rate for {on}: {rate}")
    return rate, rate_date


def inr_rate(currency: str, on: date) -> tuple[Decimal, date]:
    """(INR per 1 unit of `currency`, the rate's published date) for day `on`. Cached."""
    currency = currency.upper()
    if currency == "INR":
        return Decimal(1), on
    with ops_db.session_scope() as s:
        hit = s.scalar(select(FxRate).where(FxRate.currency == currency, FxRate.on_date == on))
        if hit is not None:
            return Decimal(hit.rate), hit.rate_date
    rate, rate_date = _fetch(currency, on)
    with ops_db.session_scope() as s:
        # Another process may have cached it meanwhile: keep the first one.
        if s.scalar(select(FxRate).where(FxRate.currency == currency, FxRate.on_date == on)) is None:
            s.add(FxRate(currency=currency, on_date=on, rate=rate, rate_date=rate_date, source=SOURCE))
    log.info("fx: 1 %s = %s INR (%s, for %s)", currency, rate, rate_date, on)
    return rate, rate_date


def to_inr(amount, currency: str, on: date) -> Conversion:
    """Original amount → INR paise (half-up at the paisa) at day `on`'s rate."""
    try:
        original = Decimal(str(amount))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"not a money amount: {amount!r}") from e
    if not original.is_finite():
        raise ValueError(f"not a money amount: {amount!r}")
    rate, rate_date = inr_rate(currency, on)
    paise = int((original * rate * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return Conversion(paise=paise, currency=currency.upper(), amount=original, rate=rate, rate_date=rate_date)
