"""Round trip: one combined fare, or two one-way tickets?

LetsFG can't hold a fare, so two one-way tickets are booked one after the other
and the return can fail after the outbound is paid for. The combined fare wins
unless the split saves at least SPLIT_MIN_SAVINGS: SPLIT_MIN_SAVINGS_INR (₹1,000)
or SPLIT_MIN_SAVINGS_PCT (10 %) of the combined fare, whichever is higher.
Both prices are logged either way.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import date

from traveldesk import config
from traveldesk.booking import flight_scope, trip

log = logging.getLogger("traveldesk.fare_choice")

ROUND_TRIP, SPLIT = "round_trip", "split"

# LetsFG said no more searches for now (HTTP 402/429): until this time, round
# trips use the combined fare only and run no extra one-way searches.
_ALLOWANCE_STATUSES = (402, 429)
_allowance_low_until = 0.0
_lock = threading.Lock()


def allowance_low() -> bool:
    return time.time() < _allowance_low_until


def note_search(result: dict) -> None:
    """Call with each LetsFG search result: a quota answer pauses split searches."""
    global _allowance_low_until
    if result.get("http_status") in _ALLOWANCE_STATUSES:
        with _lock:
            _allowance_low_until = time.time() + config.SPLIT_PAUSE_MINUTES * 60
        log.warning(
            "LetsFG search allowance low (HTTP %s): split fares off for %s min",
            result.get("http_status"),
            config.SPLIT_PAUSE_MINUTES,
        )


def _first_departure(offer: dict, leg: str) -> str | None:
    """Local departure time of a leg's first flight. `leg` is outbound or inbound;
    a one-way offer has only outbound (or flat segments)."""
    part = offer.get(leg)
    if isinstance(part, dict):
        segs = [s for s in (part.get("segments") or []) if isinstance(s, dict)]
        if segs:
            return segs[0].get("departure")
    if leg == "outbound":
        segs = flight_scope.segments(offer)
        return segs[0].get("departure") if segs else None
    return None


def fits(offer: dict, pref: str, leg: str) -> bool:
    return trip.fits_time(_first_departure(offer, leg), pref)


def filter_time(offers: list[dict], pref: str, leg: str) -> list[dict]:
    """Offers whose `leg` leaves in the preferred part of the day."""
    return [o for o in offers if fits(o, pref, leg)]


def _price(offer: dict | None) -> float | None:
    return flight_scope.offer_price(offer) if offer else None


def threshold(round_trip_price: float, currency: str, *, on: date | None = None) -> float | None:
    """The saving a split needs, in `currency`. None if ₹ can't be converted (then
    the combined fare wins)."""
    pct = round_trip_price * config.SPLIT_MIN_SAVINGS_PCT / 100
    floor_inr = config.SPLIT_MIN_SAVINGS_INR
    if currency.upper() == "INR":
        return max(floor_inr, pct)
    try:
        from traveldesk.ops import fx

        rate, _ = fx.inr_rate(currency.upper(), on or trip.today())  # INR per 1 unit
    except Exception as e:  # noqa: BLE001 — no rate: play safe, keep the combined fare
        log.warning("no %s→INR rate for the split threshold: %s", currency, e)
        return None
    return max(float(floor_inr) / float(rate), pct)


@dataclass(frozen=True)
class Choice:
    winner: str  # round_trip | split
    reason: str
    round_trip_price: float | None
    split_price: float | None
    saving: float | None
    threshold: float | None
    currency: str

    def to_json(self) -> dict:
        return {
            "winner": self.winner,
            "reason": self.reason,
            "round_trip_price": self.round_trip_price,
            "split_price": self.split_price,
            "saving": self.saving,
            "threshold": self.threshold,
            "currency": self.currency,
        }


def choose(rt: dict | None, out: dict | None, ret: dict | None, currency: str) -> Choice:
    """rt = the picked combined offer; out / ret = the picked one-way offers (or None)."""
    rt_p, out_p, ret_p = _price(rt), _price(out), _price(ret)
    split_p = out_p + ret_p if out_p is not None and ret_p is not None else None

    def done(winner, reason, saving=None, need=None) -> Choice:
        c = Choice(winner, reason, rt_p, split_p, saving, need, currency)
        log.info(
            "fare_choice winner=%s rt=%s split=%s saving=%s threshold=%s currency=%s reason=%s",
            winner,
            _fmt(rt_p),
            _fmt(split_p),
            _fmt(saving),
            _fmt(need),
            currency,
            reason,
        )
        return c

    if split_p is None:
        return done(ROUND_TRIP, "no_split_pair" if rt_p is not None else "nothing_found")
    if rt_p is None:
        return done(SPLIT, "no_round_trip_fare")
    saving = rt_p - split_p
    need = threshold(rt_p, currency)
    if need is None:
        return done(ROUND_TRIP, "no_fx_rate", saving)
    if saving >= need:
        return done(SPLIT, "saves_enough", saving, need)
    return done(ROUND_TRIP, "below_threshold", saving, need)


def _fmt(v) -> str:
    return "-" if v is None else f"{v:.0f}"
