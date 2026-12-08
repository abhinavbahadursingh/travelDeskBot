"""Set up a safe environment for all tests.

The project root (TRAVELDESK_HOME) is a fresh temp folder holding a stub
travellers.json and the SQLite file, and every required setting gets a stub
value. The real .env, travellers.json and traveldesk.db are never read or
touched. No real Slack / LetsFG / Claude call is made in any test.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="traveldesk-test-"))
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)

os.environ["TRAVELDESK_HOME"] = str(_TMP)
os.environ.setdefault("SLACK_BOT_TOKEN", "xoxb-test")
os.environ.setdefault("SLACK_APP_TOKEN", "xapp-test")
os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test")
os.environ.setdefault("CLAUDE_HAIKU_MODEL", "claude-haiku-5-5")
os.environ.setdefault("CLAUDE_SONNET_MODEL", "claude-sonnet-5-5")
os.environ.setdefault("LETSFG_API_KEY", "letsfg-test")
os.environ.setdefault("DRY_RUN", "true")
# The /book API's traveller sign-in is tested on its own (test_web_login.py).
os.environ["WEB_LOGIN_REQUIRED"] = "false"
os.environ.setdefault("DATABASE_PATH", str(_TMP / "traveldesk.db"))
# Throwaway key so tests never touch the real encrypted store.
os.environ["TRAVELDESK_DATA_KEY"] = "pR0m9Hn8m5d1G3Wv9h0V4Zr1C3x2s7QnJ6bK8yT5uE0="

(_TMP / "travellers.json").write_text(
    json.dumps(
        {
            "UEMP1": {
                "given_name": "Test",
                "family_name": "User",
                "email": "test@example.com",
                "phone": "+910000000000",
            }
        }
    )
)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _no_slack_name_lookups(monkeypatch):
    """The web sign-in looks up Slack names: never call Slack from a test."""
    from traveldesk.web import user_auth

    monkeypatch.setattr(user_auth, "_fetch_slack_names", lambda user: ())
    user_auth._names.clear()


TEST_TODAY = __import__("datetime").date(2026, 11, 1)


@pytest.fixture(autouse=True)
def _fixed_trip_today(monkeypatch):
    """Requests are checked against "today" (no past departures). Tests use fixed
    dates, so today is pinned to 1 Nov 2026; a test can pin another day itself."""
    from traveldesk.booking import fare_choice, trip

    monkeypatch.setattr(trip, "today", lambda: TEST_TODAY)
    monkeypatch.setattr(fare_choice, "_allowance_low_until", 0.0)


@pytest.fixture(autouse=True)
def _fresh_travel_policy():
    """The live travel policy is cached for 30 s: every test starts without one cached."""
    from traveldesk.policy import service

    service.invalidate()
    service._FX_FAILED.clear()
    yield
    service.invalidate()
