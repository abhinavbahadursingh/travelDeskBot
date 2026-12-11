"""The TBO API log: every request/response, with secrets and passenger PII redacted, linked to the
booking session, TraceId, BookingId and PNR. Observers (the tbo-cert exporter) get the raw bodies.
A failure to write the log never fails the TBO call itself."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from traveldesk.ops import db as ops_db
from traveldesk.ops.supplier.tbo.models import PII_KEYS, SECRET_KEYS
from traveldesk.ops.supplier.tbo.store import TboApiLog

log = logging.getLogger("traveldesk.ops.supplier.tbo.apilog")

REDACTED = "***"


@dataclass(frozen=True)
class CallContext:
    """What a call belongs to (all optional)."""

    session_id: int | None = None
    trace_id: str | None = None
    booking_id: int | None = None
    pnr: str | None = None

    def with_(self, **kw: Any) -> CallContext:
        return replace(self, **{k: v for k, v in kw.items() if v is not None})


@dataclass(frozen=True)
class Exchange:
    method: str
    request: dict[str, Any]
    response: dict[str, Any] | None
    ctx: CallContext
    http_status: int | None
    error_code: int | None
    outcome: str  # ok | error | timeout | network
    duration_ms: int


Observer = Callable[[Exchange], None]


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (REDACTED if (k in SECRET_KEYS or k in PII_KEYS) and v not in (None, "") else redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def dumps(value: Any) -> str:
    return json.dumps(value, default=_json_default, ensure_ascii=False)


def _json_default(v: Any) -> Any:
    if isinstance(v, Decimal):  # amounts are ≤ 2-3 dp: float's shortest repr is the same number
        return float(v)
    raise TypeError(f"not JSON serialisable: {type(v).__name__}")


class ApiLog:
    def __init__(self, *, max_bytes: int = 2_000_000, persist: bool = True):
        self.max_bytes = max_bytes
        self.persist = persist
        self.observers: list[Observer] = []

    def record(self, ex: Exchange) -> None:
        for obs in list(self.observers):
            try:
                obs(ex)
            except Exception:  # noqa: BLE001 — an observer must never break the call
                log.exception("tbo api log observer failed")
        if not self.persist:
            return
        try:
            with ops_db.session_scope() as s:
                s.add(
                    TboApiLog(
                        session_id=ex.ctx.session_id,
                        method=ex.method,
                        trace_id=ex.ctx.trace_id,
                        tbo_booking_id=ex.ctx.booking_id,
                        pnr=ex.ctx.pnr,
                        request_json=self._cut(dumps(redact(ex.request))),
                        response_json=self._cut(dumps(redact(ex.response)))
                        if ex.response is not None
                        else None,
                        http_status=ex.http_status,
                        error_code=ex.error_code,
                        outcome=ex.outcome,
                        duration_ms=ex.duration_ms,
                    )
                )
        except Exception:  # noqa: BLE001 — logging must not fail a booking
            log.exception("could not write the TBO API log (method=%s)", ex.method)

    def _cut(self, text: str) -> str:
        if len(text) <= self.max_bytes:
            return text
        return text[: self.max_bytes] + f"… [cut: {len(text)} chars in all]"
