"""INR conversion for non-INR bookings (ECB rates via Frankfurter, cached per day)."""

from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from traveldesk.ops import fx
from traveldesk.ops.models import FxRate


def test_converts_and_rounds_half_up_at_the_paisa(ops_session, fx_api):
    fx_api["rate"] = 83.3333
    conv = fx.to_inr("10.01", "usd", date(2026, 11, 20))
    assert conv.paise == 83_417  # 10.01 × 83.3333 = 834.1663… → ₹834.17
    assert (conv.currency, conv.amount, conv.rate) == ("USD", Decimal("10.01"), Decimal("83.3333"))


def test_each_currency_and_day_is_fetched_once(ops_session, fx_api):
    fx.to_inr(1, "USD", date(2026, 11, 20))
    fx_api["rate"] = 99.0  # a later answer must not change a recorded day's rate
    assert fx.to_inr(1, "USD", date(2026, 11, 20)).paise == 9_000
    fx.to_inr(1, "USD", date(2026, 11, 21))
    assert fx_api["calls"] == [("2026-11-20", "USD"), ("2026-11-21", "USD")]
    with ops_session() as s:
        assert s.scalar(select(func.count()).select_from(FxRate)) == 2


def test_inr_is_never_fetched(ops_session, fx_api):
    assert fx.to_inr("100.5", "INR", date(2026, 11, 20)).paise == 10_050
    assert fx_api["calls"] == []


def test_api_down_raises_and_caches_nothing(ops_session, fx_api):
    fx_api["fail"] = True
    with pytest.raises(fx.FxUnavailable):
        fx.to_inr(1, "EUR", date(2026, 11, 20))
    with ops_session() as s:
        assert s.scalar(select(func.count()).select_from(FxRate)) == 0


def test_bad_rate_is_refused(ops_session, fx_api):
    fx_api["rate"] = 0
    with pytest.raises(fx.FxUnavailable):
        fx.to_inr(1, "EUR", date(2026, 11, 20))


def test_default_api_is_frankfurters_current_address(monkeypatch):
    # api.frankfurter.app only answers 301 now, and httpx doesn't follow redirects.
    from traveldesk.ops.settings import OpsSettings

    monkeypatch.delenv("FX_API_BASE", raising=False)
    assert OpsSettings(_env_file=None).fx_api_base == "https://api.frankfurter.dev/v1"


def test_fx_api_base_setting_is_the_address_used(ops_session, fx_api, monkeypatch):
    from traveldesk.ops.settings import OpsSettings

    seen = []
    real_get = fx.httpx.get
    monkeypatch.setattr(fx.httpx, "get", lambda url, **kw: (seen.append(url), real_get(url, **kw))[1])
    monkeypatch.setenv("FX_API_BASE", "https://rates.example/v9/")
    monkeypatch.setattr(fx, "get_settings", lambda: OpsSettings(_env_file=None))
    fx.to_inr(1, "USD", date(2026, 11, 20))
    assert seen == ["https://rates.example/v9/2026-11-20"]
