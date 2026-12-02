"""Each ops test gets a fresh SQLite file built by the real Alembic migration."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from traveldesk.ops import db as ops_db

ROOT = Path(__file__).resolve().parents[2]


def alembic_cfg(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    return cfg


@pytest.fixture
def db_url(tmp_path) -> str:
    return f"sqlite:///{tmp_path / 'ops.db'}"


@pytest.fixture
def ops_session(db_url):
    """Migrated DB bound to traveldesk.ops.db; yields session_scope."""
    command.upgrade(alembic_cfg(db_url), "head")
    ops_db.configure(db_url)
    yield ops_db.session_scope
    ops_db.engine().dispose()


@pytest.fixture
def fx_api(monkeypatch):
    """Stand-in for the Frankfurter API: set ["rate"] (INR per unit) or ["fail"]; ["calls"] records
    (date, currency) asked. The rate's date echoes the day asked for."""
    import httpx

    from traveldesk.ops import fx

    state = {"rate": 90.0, "fail": False, "calls": []}

    def get(url, params=None, timeout=None):
        day = url.rstrip("/").rsplit("/", 1)[-1]
        state["calls"].append((day, params["from"]))
        if state["fail"]:
            raise httpx.ConnectError("offline")
        req = httpx.Request("GET", url)
        body = {"amount": 1.0, "base": params["from"], "date": day, "rates": {"INR": state["rate"]}}
        return httpx.Response(200, json=body, request=req)

    monkeypatch.setattr(fx.httpx, "get", get)
    return state
