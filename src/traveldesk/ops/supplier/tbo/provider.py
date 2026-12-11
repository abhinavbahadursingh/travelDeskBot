"""TboFlightProvider: the FlightProvider for TBO, wiring client → search → booking → post-booking.

provider = build()                       # from settings (.env)
result = provider.search(FlightSearch(...))
units = provider.booking_units(result, picked_ob, picked_ib)
s = provider.booking.open(idempotency_key=..., result=result, unit=units[0])
provider.booking.quote(s.id); provider.booking.set_passengers(s.id, pax)
provider.booking.confirm(s.id, price); provider.booking.book(s.id, background=True)
"""

from __future__ import annotations

from typing import Any

import httpx

from traveldesk.ops.notify import Notifier
from traveldesk.ops.settings import OpsSettings, get_settings
from traveldesk.ops.supplier.base import FareConditions
from traveldesk.ops.supplier.flight_provider import (
    BookingUnit,
    FlightOption,
    FlightSearch,
    FlightSearchResult,
)
from traveldesk.ops.supplier.tbo import config as tbo_config
from traveldesk.ops.supplier.tbo import models as m
from traveldesk.ops.supplier.tbo.apilog import ApiLog
from traveldesk.ops.supplier.tbo.booking import BookingService
from traveldesk.ops.supplier.tbo.client import TboClient
from traveldesk.ops.supplier.tbo.payment import PaymentSource
from traveldesk.ops.supplier.tbo.search import Enricher, SearchService, booking_units, conditions_from_rules


class TboFlightProvider:
    name = "tbo"

    def __init__(
        self,
        client: TboClient,
        *,
        settings: OpsSettings | None = None,
        notifier: Notifier | None = None,
        payment: PaymentSource | None = None,
    ):
        self.client = client
        self.settings = settings or get_settings()
        self.search_service = SearchService(client)
        self.booking = BookingService(
            client, self.search_service, payment=payment, notifier=notifier, settings=self.settings
        )
        from traveldesk.ops.supplier.tbo.post import PostBooking

        self.post = PostBooking(self.booking)

    @property
    def enricher(self) -> Enricher:
        return self.search_service.enricher

    def search(self, search: FlightSearch, *, enrich: bool = True) -> FlightSearchResult:
        return self.search_service.search(search, enrich=enrich)

    def booking_units(
        self, result: FlightSearchResult, outbound: FlightOption, inbound: FlightOption | None = None
    ) -> list[BookingUnit]:
        return booking_units(result, outbound, inbound)

    def fare_rule(self, trace_id: str, result_index: str) -> FareConditions:
        reply = self.client.call_ok(
            m.Method.FARE_RULE, m.FareRuleRequest(trace_id=trace_id, result_index=result_index)
        )
        return conditions_from_rules(m.FareRuleResponse.parse(reply.payload), FareConditions(seller="TBO"))

    def fare_upsell(self, trace_id: str, result_indexes: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i in range(0, len(result_indexes), m.FARE_UPSELL_MAX_INDEXES):
            batch = result_indexes[i : i + m.FARE_UPSELL_MAX_INDEXES]
            reply = self.client.call_ok(
                m.Method.FARE_UPSELL, m.FareUpsellRequest(trace_id=trace_id, result_indexes=batch)
            )
            out.update({u.result_index: u for u in m.FareUpsellResponse.parse(reply.payload).results})
        return out

    def balance_paise(self) -> int:
        return self.booking.balance_paise()


def build(
    settings: OpsSettings | None = None,
    *,
    notifier: Notifier | None = None,
    http: httpx.Client | None = None,
    payment: PaymentSource | None = None,
) -> TboFlightProvider:
    s = settings or get_settings()
    cfg = tbo_config.load(s)
    client = TboClient(cfg, http=http, api_log=ApiLog(max_bytes=cfg.api_log_max_bytes))
    return TboFlightProvider(client, settings=s, notifier=notifier, payment=payment)
