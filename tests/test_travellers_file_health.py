"""A missing or broken travellers.json doesn't stop the bot: it starts with nobody
listed, tells the ops channel (or the travel admins), and recovers without a restart."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from traveldesk import config
from traveldesk.slack import app as bot_app

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def travellers_file(tmp_path, monkeypatch):
    """Point config at a throwaway travellers.json, state restored afterwards."""
    path = tmp_path / "travellers.json"
    monkeypatch.setattr(config, "_travellers_file", path)
    monkeypatch.setattr(config, "TRAVELLERS", {})
    monkeypatch.setattr(config, "_travellers_mtime", None)
    monkeypatch.setattr(config, "TRAVELLERS_ERROR", None)
    monkeypatch.setattr(bot_app, "_travellers_alerted", None)
    return path


@pytest.fixture
def client():
    c = MagicMock()
    c.conversations_open.side_effect = lambda users: {"channel": {"id": f"D-{users}"}}
    return c


def texts(client, channel):
    return [
        c.kwargs.get("text", "")
        for c in client.chat_postMessage.call_args_list
        if c.kwargs["channel"] == channel
    ]


def _import_config(home: Path) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "TRAVELDESK_HOME": str(home),
        "PYTHONPATH": str(ROOT / "src"),
    }
    code = "import traveldesk.config as c; print(repr(c.TRAVELLERS_ERROR)); print(len(c.TRAVELLERS))"
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize(
    "content, expect",
    [
        ('{"U1": {"given_name": "A",}', "not valid JSON (line 1"),
        ('["not", "an", "object"]', "JSON object keyed by Slack ID"),
        (None, "is missing"),
    ],
)
def test_broken_file_at_startup_does_not_crash(tmp_path, content, expect):
    if content is not None:
        (tmp_path / "travellers.json").write_text(content)
    out = _import_config(tmp_path)
    assert out.returncode == 0, out.stderr
    error, count = out.stdout.strip().splitlines()
    assert expect in error and count == "0"


def test_startup_alerts_the_ops_channel_once(travellers_file, client, monkeypatch):
    monkeypatch.setattr(config, "OPS_SLACK_CHANNEL", "#travel-ops")
    travellers_file.write_text("{broken")
    config.TRAVELLERS_ERROR = "travellers.json is not valid JSON"
    bot_app.check_travellers_health(client)
    bot_app.check_travellers_health(client)  # the web sweep runs again: no repeat
    ops = texts(client, "#travel-ops")
    assert len(ops) == 1 and "can't read travellers.json" in ops[0] and "not valid JSON" in ops[0]


def test_alert_goes_to_admins_without_an_ops_channel(travellers_file, client, monkeypatch):
    monkeypatch.setattr(config, "OPS_SLACK_CHANNEL", "")
    monkeypatch.setattr(config, "TRAVEL_ADMINS", ["UADMIN"])
    config.TRAVELLERS_ERROR = "missing"
    bot_app.check_travellers_health(client)
    assert any("can't read travellers.json" in t for t in texts(client, "D-UADMIN"))


def test_fixed_file_is_picked_up_and_reported(travellers_file, client, monkeypatch):
    monkeypatch.setattr(config, "OPS_SLACK_CHANNEL", "#travel-ops")
    travellers_file.write_text("{broken")
    config.TRAVELLERS_ERROR = "broken"
    bot_app.check_travellers_health(client)
    travellers_file.write_text(json.dumps({"U1": {"given_name": "A"}, "_comment": "x"}))
    bot_app.check_travellers_health(client)
    assert config.TRAVELLERS_ERROR is None and list(config.TRAVELLERS) == ["U1"]
    assert "readable again (1 travellers)" in texts(client, "#travel-ops")[-1]


def test_still_broken_after_an_edit_keeps_the_error(travellers_file):
    travellers_file.write_text("{broken")
    config.TRAVELLERS_ERROR = "old reason"
    config.refresh_travellers()
    assert "not valid JSON" in config.TRAVELLERS_ERROR and config.TRAVELLERS == {}


def test_requester_is_told_the_list_is_broken(travellers_file, client):
    config.TRAVELLERS_ERROR = "broken"
    bot_app.start_request(client, "UANY", "DEL to BOM tomorrow", "D-UANY")
    msg = texts(client, "D-UANY")[0]
    assert "can't be read right now" in msg and "not set up" not in msg
