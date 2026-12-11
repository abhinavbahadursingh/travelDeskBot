"""TboClient: the thin HTTP layer. One POST per method, JSON in and out.

- Base URL per method group (config), method name as the last path element.
- Accept-Encoding: gzip, deflate; EndUserIp on every call; TokenId on every call but Authenticate.
- Timeouts: Book/Ticket/Reissue 300 s, everything else 60 s.
- ErrorCode 6 (expired token, by code, never by message): re-authenticate once, retry once.
  That is the only retry here. A timeout or network error is raised as TboTransportError and
  is never retried: for Book/Ticket the caller reconciles with GetBookingDetails instead.
- JSON numbers are parsed as Decimal (money never touches float).
- Every exchange goes to the API log (redacted) and its observers (raw).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

import httpx

from traveldesk.ops.supplier.tbo.apilog import ApiLog, CallContext, Exchange, dumps
from traveldesk.ops.supplier.tbo.auth import Token, TokenStore
from traveldesk.ops.supplier.tbo.config import TboConfig
from traveldesk.ops.supplier.tbo.errors import TboError, TboTransportError
from traveldesk.ops.supplier.tbo.models import (
    ERROR_TOKEN_EXPIRED,
    LONG_RUNNING,
    METHOD_GROUP,
    AuthenticateRequest,
    AuthenticateResponse,
    Error,
    Method,
    Wire,
    envelope,
    error_of,
)
from traveldesk.ops.units import utcnow

log = logging.getLogger("traveldesk.ops.supplier")


@dataclass(frozen=True)
class Reply:
    """A TBO answer. `error.error_code` ≠ 0 means TBO refused; the payload is still there
    (Book/Ticket can carry a TicketStatus alongside an Error)."""

    method: Method
    payload: dict[str, Any]
    error: Error = field(default_factory=Error)
    http_status: int = 200

    @property
    def ok(self) -> bool:
        return not self.error.error_code


class TboClient:
    def __init__(
        self,
        cfg: TboConfig,
        *,
        http: httpx.Client | None = None,
        api_log: ApiLog | None = None,
        token_store: TokenStore | None = None,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.cfg = cfg
        self.http = http or httpx.Client(follow_redirects=False)
        self.api_log = api_log or ApiLog(max_bytes=cfg.api_log_max_bytes)
        self.tokens = token_store or TokenStore(cfg, self._authenticate, clock=clock)

    # --- public -------------------------------------------------------------------------------

    def call(self, method: Method, request: Wire | None = None, *, ctx: CallContext | None = None) -> Reply:
        """One authenticated call. Raises TboTransportError on timeout/network, TboError on an
        unusable answer (non-JSON, HTTP error without a TBO Error, ErrorCode 6 twice)."""
        self.cfg.require_ready()
        ctx = ctx or CallContext()
        body = request.to_wire() if request is not None else {}
        token = self.tokens.get()
        reply = self._post(
            method,
            envelope(
                self._with_ids(method, body, token), end_user_ip=self.cfg.end_user_ip, token_id=token.token_id
            ),
            ctx,
        )
        if reply.error.error_code == ERROR_TOKEN_EXPIRED:
            self.tokens.invalidate(token.token_id)
            token = self.tokens.get()
            reply = self._post(
                method,
                envelope(
                    self._with_ids(method, body, token),
                    end_user_ip=self.cfg.end_user_ip,
                    token_id=token.token_id,
                ),
                ctx,
            )
            if reply.error.error_code == ERROR_TOKEN_EXPIRED:
                raise TboError(
                    "TBO rejected a fresh TokenId (ErrorCode 6 twice)", method=method, error_code=6
                )
        return reply

    def call_ok(
        self, method: Method, request: Wire | None = None, *, ctx: CallContext | None = None
    ) -> Reply:
        """call(), raising TboError when TBO answered with an Error."""
        reply = self.call(method, request, ctx=ctx)
        if not reply.ok:
            raise TboError(
                f"TBO {method}: {reply.error.error_message or 'error'} (ErrorCode {reply.error.error_code})",
                method=method,
                error_code=reply.error.error_code,
            )
        return reply

    def token(self) -> Token:
        return self.tokens.get()

    # --- internals ----------------------------------------------------------------------------

    def _with_ids(self, method: Method, body: dict[str, Any], token: Token) -> dict[str, Any]:
        if method == Method.AGENCY_BALANCE:  # needs the agency/member ids Authenticate returned
            from traveldesk.ops.supplier.tbo.models import AgencyBalanceRequest

            ids = AgencyBalanceRequest(
                client_id=self.cfg.client_id, token_agency_id=token.agency_id, token_member_id=token.member_id
            ).to_wire()
            return {**ids, **body}
        return body

    def _authenticate(self) -> AuthenticateResponse:
        self.cfg.require_ready()
        req = AuthenticateRequest(
            client_id=self.cfg.client_id,
            user_name=self.cfg.username,
            password=self.cfg.password,
            end_user_ip=self.cfg.end_user_ip,
        )
        reply = self._post(
            Method.AUTHENTICATE,
            envelope(req.to_wire(), end_user_ip=self.cfg.end_user_ip, token_id=None),
            CallContext(),
        )
        return AuthenticateResponse.model_validate(reply.payload)

    def _url(self, method: Method) -> str:
        return f"{self.cfg.urls[METHOD_GROUP[method]]}/{method.value}"

    def _timeout(self, method: Method) -> float:
        return self.cfg.timeout_book_s if method in LONG_RUNNING else self.cfg.timeout_default_s

    def _post(self, method: Method, body: dict[str, Any], ctx: CallContext) -> Reply:
        start = time.monotonic()
        status: int | None = None
        payload: dict[str, Any] | None = None
        outcome = "ok"
        error = Error()
        try:
            resp = self.http.post(
                self._url(method),
                content=dumps(body).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "Accept-Encoding": "gzip, deflate",
                },
                timeout=self._timeout(method),
            )
            status = resp.status_code
            try:
                parsed = json.loads(resp.text, parse_float=Decimal)
            except ValueError as e:
                outcome = "error"
                raise TboError(f"TBO {method}: HTTP {status}, body is not JSON", method=method) from e
            payload = parsed if isinstance(parsed, dict) else {"_": parsed}
            error = error_of(payload)
            if error.error_code:
                outcome = "error"
            elif status >= 400:
                outcome = "error"
                raise TboError(f"TBO {method}: HTTP {status}", method=method)
            return Reply(method, payload, error, status)
        except httpx.TimeoutException as e:
            outcome = "timeout"
            raise TboTransportError(
                f"TBO {method} timed out after {self._timeout(method):.0f} s", method=method, timeout=True
            ) from e
        except httpx.TransportError as e:
            outcome = "network"
            raise TboTransportError(f"TBO {method}: network error ({type(e).__name__})", method=method) from e
        finally:
            ms = int((time.monotonic() - start) * 1000)
            log.log(
                logging.INFO if outcome == "ok" else logging.WARNING,
                "supplier=tbo op=%s trace_id=%s outcome=%s ms=%d session=%s error_code=%s",
                method.value,
                ctx.trace_id,
                outcome,
                ms,
                ctx.session_id,
                error.error_code or None,
            )
            self.api_log.record(
                Exchange(
                    method=method.value,
                    request=body,
                    response=payload,
                    ctx=ctx,
                    http_status=status,
                    error_code=error.error_code or None,
                    outcome=outcome,
                    duration_ms=ms,
                )
            )
