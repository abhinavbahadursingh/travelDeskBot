"""A fake TBO behind httpx.MockTransport. Responses are built from the wire models (never
inline dicts), so fixing a field name in models.py fixes the mocks too."""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx

from traveldesk.ops.supplier.tbo import models as m

Handler = Callable[[dict[str, Any]], "dict[str, Any] | Exception"]


class FakeTbo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], httpx.Request]] = []
        self._queues: dict[str, list[Any]] = {}
        self._handlers: dict[str, Handler] = {}
        self._auth_n = 0
        self.on(m.Method.AUTHENTICATE, self._authenticate)
        self.on(
            m.Method.AGENCY_BALANCE,
            m.AgencyBalanceResponse(status=1, cash_balance=Decimal("1000000")).to_wire(),
        )

    # programming -----------------------------------------------------------------------------

    def on(self, method: m.Method | str, response: Any) -> FakeTbo:
        """A dict/Wire (every call), an Exception (raised), a callable(body) or a list (one per call)."""
        key = str(method)
        self._queues.pop(key, None)
        self._handlers.pop(key, None)
        if isinstance(response, list):
            self._queues[key] = list(response)
        elif callable(response) and not isinstance(response, Exception | m.Wire):
            self._handlers[key] = response
        else:
            self._handlers[key] = lambda _body, r=response: r
        return self

    def count(self, method: m.Method | str) -> int:
        return sum(1 for name, _, _ in self.calls if name == str(method))

    def bodies(self, method: m.Method | str) -> list[dict[str, Any]]:
        return [b for name, b, _ in self.calls if name == str(method)]

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # internals -------------------------------------------------------------------------------

    def _authenticate(self, _body: dict[str, Any]) -> dict[str, Any]:
        self._auth_n += 1
        return m.AuthenticateResponse(
            status=1, token_id=f"tok-{self._auth_n}", member=m.Member(agency_id=11, member_id=22)
        ).to_wire()

    def _handle(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content, parse_float=Decimal)
        self.calls.append((method, body, request))
        if method in self._queues:
            q = self._queues[method]
            if not q:
                raise AssertionError(f"fake TBO: no more responses queued for {method}")
            result = q.pop(0)
            if callable(result) and not isinstance(result, Exception | m.Wire):
                result = result(body)
        elif method in self._handlers:
            result = self._handlers[method](body)
        else:
            raise AssertionError(f"fake TBO: unexpected call {method}")
        if isinstance(result, Exception):
            raise result
        if isinstance(result, m.Wire):
            result = result.to_wire()
        from traveldesk.ops.supplier.tbo.apilog import dumps

        return httpx.Response(
            200, content=dumps(result).encode(), headers={"Content-Type": "application/json"}
        )


def error_response(code: int, message: str = "error") -> dict[str, Any]:
    return m.SimpleResponse(error=m.Error(error_code=code, error_message=message)).wrap()
