from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from cryptography.fernet import Fernet

from tests.ops.tbo.fake_tbo import FakeTbo
from traveldesk.ops.settings import OpsSettings
from traveldesk.ops.supplier.tbo import config as tbo_config
from traveldesk.ops.supplier.tbo.apilog import ApiLog
from traveldesk.ops.supplier.tbo.client import TboClient


def make_settings(**kw) -> OpsSettings:
    base = dict(
        _env_file=None,
        tbo_env="staging",
        tbo_username="user",
        tbo_password="secret-pw",
        tbo_end_user_ip="203.0.113.7",
    )
    base.update(kw)
    return OpsSettings(**base)


@pytest.fixture
def cfg():
    return tbo_config.load(make_settings())


@pytest.fixture
def fake():
    return FakeTbo()


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock():
    return Clock(datetime(2026, 12, 11, 6, 0, tzinfo=UTC))


@pytest.fixture
def client(ops_session, cfg, fake, clock):
    return TboClient(cfg, http=httpx.Client(transport=fake.transport()), api_log=ApiLog(), clock=clock)


@pytest.fixture(autouse=True)
def data_key(monkeypatch):
    monkeypatch.setenv("TRAVELDESK_DATA_KEY", Fernet.generate_key().decode())
