"""Activity log (/activity page): outgoing calls, model calls and log lines are recorded
without query strings or bodies, read back newest first, and only for signed-in admins."""

from __future__ import annotations

import logging

import httpx
import pytest

from traveldesk import activity, config
from traveldesk.storage import db
from traveldesk.web import server


@pytest.fixture
def act(monkeypatch):
    monkeypatch.setattr(activity, "_installed", True)
    monkeypatch.setattr(activity, "_process", "test")
    activity.flush()
    activity.ensure_tables()
    with db._conn() as c:
        c.execute("DELETE FROM activity_log")
    yield activity
    activity.flush()
    with db._conn() as c:
        c.execute("DELETE FROM activity_log")


def events(**q):
    activity.flush()
    return activity.read(q)["events"]


def test_nothing_is_recorded_before_install(monkeypatch):
    monkeypatch.setattr(activity, "_installed", False)
    activity.record("log", message="x")
    assert activity._q.empty()


@pytest.mark.parametrize(
    "url, name",
    [
        ("https://api.anthropic.com/v1/messages", "Claude (Anthropic)"),
        ("https://slack.com/api/chat.postMessage", "Slack"),
        ("https://api.open-meteo.com/v1/forecast?lat=1", "Open-Meteo"),
        ("https://en.wikipedia.org/api/rest_v1/page/summary/Goa", "Wikipedia"),
        ("https://digilocker.meripehchaan.gov.in/public/oauth2/1/token", "DigiLocker"),
    ],
)
def test_services_are_named(url, name):
    assert activity.service_of(url) == name


def test_local_model_is_recognised_by_its_configured_address(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    assert activity.service_of("http://127.0.0.1:8080/v1/chat/completions") == "Local model"
    assert activity.service_of("http://127.0.0.1:9999/x") == "Local service :9999"


def test_outgoing_httpx_calls_are_recorded_without_the_query(act, monkeypatch):
    monkeypatch.setattr(httpx.Client, "send", httpx.Client.send)  # restored after the test
    monkeypatch.setattr(httpx.AsyncClient, "send", httpx.AsyncClient.send)
    activity._patch_httpx()
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503, json={})))
    client.get("https://api.open-meteo.com/v1/forecast?latitude=1&secret=abc")
    [e] = events(kind="http_out")
    assert e["service"] == "Open-Meteo" and e["status"] == 503 and e["level"] == "ERROR"
    assert e["target"] == "api.open-meteo.com/v1/forecast" and "secret" not in str(e)


def test_failed_calls_are_recorded_and_still_raise(act, monkeypatch):
    monkeypatch.setattr(httpx.Client, "send", httpx.Client.send)
    activity._patch_httpx()

    def boom(_r):
        raise httpx.ConnectError("down")

    with pytest.raises(httpx.ConnectError):
        httpx.Client(transport=httpx.MockTransport(boom)).post("https://api.anthropic.com/v1/messages")
    [e] = events()
    assert e["service"] == "Claude (Anthropic)" and "failed: ConnectError" in e["message"]


def test_model_calls_come_from_ai_usage(act):
    db.record_ai_usage(
        booking_id=None,
        provider="local",
        model="qwen",
        task_kind="extract",
        input_tokens=300,
        output_tokens=40,
        duration_ms=812,
        fallback_reason="invalid_json",
    )
    [e] = events(kind="ai")
    assert e["service"] == "Local model" and e["ms"] == 812 and e["level"] == "WARNING"
    assert "extract" in e["message"] and "300→40" in e["message"] and "invalid_json" in e["message"]


def test_log_lines_are_captured_but_request_lines_are_not(act):
    handler = activity._LogHandler(level=logging.INFO)
    lg = logging.getLogger("traveldesk.test_activity")
    lg.addHandler(handler)
    lg.setLevel(logging.INFO)
    try:
        lg.info("search started for %s", "DEL→BOM")
        handler.handle(
            logging.LogRecord(
                "traveldesk.timing", logging.INFO, __file__, 1, "http method=%s", ("GET",), None
            )
        )
    finally:
        lg.removeHandler(handler)
    msgs = [e["message"] for e in events(kind="log")]
    assert msgs == ["search started for DEL→BOM"]


def test_read_filters_and_pages(act):
    for i in range(5):
        activity.record(
            "http_out", service="LetsFG", message=f"call {i}", level="WARNING" if i == 3 else "INFO"
        )
    activity.record("log", message="hello")
    allv = events()
    assert [e["message"] for e in allv][:2] == ["hello", "call 4"]  # newest first
    assert [e["message"] for e in events(level="warning")] == ["call 3"]
    assert len(events(service="LetsFG")) == 5
    assert [e["message"] for e in events(q="hell")] == ["hello"]
    newest = allv[0]["id"]
    assert events(after=newest) == [] and len(events(before=newest)) == 5


def test_each_call_says_whether_it_went_to_anthropic_another_api_or_stayed_local(act, monkeypatch):
    monkeypatch.setattr(config, "LOCAL_LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    assert activity.service_of("http://192.168.1.20:11434/api/chat") == "Local service 192.168.1.20:11434"
    assert activity.service_of("http://gpu-box.local/v1") == "Local service gpu-box.local"
    activity.record("http_out", service="Claude (Anthropic)", message="claude")
    activity.record("ai", service="Claude (Anthropic)", message="claude model")
    activity.record("http_out", service="LetsFG", message="letsfg")
    activity.record("ai", service="Local model", message="local model")
    activity.record("http_out", service="Local service :9999", message="local svc")
    activity.record("http_in", message="incoming")
    activity.record("log", message="step")
    got = {e["message"]: e["origin"] for e in events()}
    assert got == {
        "claude": "anthropic",
        "claude model": "anthropic",
        "letsfg": "external",
        "local model": "local",
        "local svc": "local",
        "incoming": "local",
        "step": "local",
    }
    for origin in activity.ORIGINS:  # the SQL filter agrees with origin_of
        assert {e["message"] for e in events(origin=origin)} == {m for m, o in got.items() if o == origin}
    hour = {s["service"]: s["origin"] for s in activity.read({})["last_hour"]}
    assert hour == {
        "Claude (Anthropic)": "anthropic",
        "LetsFG": "external",
        "Local model": "local",
        "Local service :9999": "local",
    }


def test_only_signed_in_admins_can_read_it(act):
    api = server.Api()
    assert api.handle("GET", "/api/admin/activity", {}, {})[0] == 401
    _, out = api.handle("POST", "/api/admin/login", {"username": "admin", "password": "admin"})
    status, body = api.handle(
        "GET", "/api/admin/activity", {"limit": "5"}, {"X-Admin-Session": out["session"]}
    )
    assert status == 200 and {"events", "latest", "last_hour", "processes"} <= set(body)


def test_urllib_calls_are_recorded(act, monkeypatch):
    """The Slack SDK talks to Slack through urllib."""
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.handle_request, daemon=True).start()
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", urllib.request.OpenerDirector.open)
    activity._patch_urllib()
    urllib.request.urlopen(
        f"http://127.0.0.1:{srv.server_port}/api/chat.postMessage?token=x", data=b"{}"
    ).read()
    srv.server_close()
    [e] = events(kind="http_out")
    assert e["method"] == "POST" and e["status"] == 200 and e["target"].endswith("/api/chat.postMessage")


# --- tokens and cost ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "model, tin, tout, usd",
    [
        ("claude-haiku-5-5", 100_000, 100_000, (100_000 * 0.10 + 100_000 * 0.50) / 1e6),  # at the 100K limit
        ("claude-haiku-5-5", 200_000, 0, 200_000 * 0.50 / 1e6),  # over 100K: the long-prompt rate card
        ("claude-sonnet-5-5", 1_000_000, 1_000_000, 2.00 + 10.00),
        ("claude-sonnet-5", 1_000_000, 0, 2.00),  # not mistaken for sonnet-5-5 or the reverse
        ("claude-opus-5-5", 1_000_000, 1_000_000, 4.00 + 20.00),
        ("claude-fable-5-2", 1_000_000, 1_000_000, 8.00 + 40.00),
        ("anthropic.claude-haiku-5-5", 100_000, 0, 0.01),  # Bedrock id
    ],
)
def test_list_prices(model, tin, tout, usd):
    assert db.estimate_cost_usd(model, tin, tout) == pytest.approx(usd)


def test_cache_tokens_are_priced():
    # Sonnet 5.5: cache reads $0.10/M, 5-minute writes $2.50/M
    assert db.estimate_cost_usd("claude-sonnet-5-5", 0, 0, 1_000_000, 1_000_000) == pytest.approx(2.60)


def test_model_calls_carry_tokens_and_cost(act):
    db.record_ai_usage(
        booking_id=None,
        provider="claude",
        model="claude-sonnet-5-5",
        task_kind="pick",
        input_tokens=1000,
        output_tokens=500,
        cache_read_tokens=2000,
    )
    [e] = events(kind="ai")
    assert e["service"] == "Claude (Anthropic)"
    assert (e["tokens_in"], e["tokens_out"], e["cache_read"], e["cache_write"]) == (1000, 500, 2000, None)
    assert e["cost_usd"] == pytest.approx(0.002 + 0.005 + 0.0002)


def test_an_unknown_model_has_no_cost_not_a_zero_one(act):
    db.record_ai_usage(
        booking_id=None, provider="claude", model="claude-future-9", task_kind="x", input_tokens=10
    )
    db.record_ai_usage(booking_id=None, provider="local", model="qwen", task_kind="x", input_tokens=10)
    unknown, local = sorted(events(kind="ai"), key=lambda e: e["service"])
    assert unknown["cost_usd"] is None and local["cost_usd"] == 0
    hour = {s["service"]: s for s in activity.read({})["last_hour"]}
    assert hour["Claude (Anthropic)"]["unpriced"] == 1 and hour["Local model"]["unpriced"] == 0


def test_last_hour_adds_up_tokens_and_cost(act):
    for _ in range(3):
        db.record_ai_usage(
            booking_id=None,
            provider="claude",
            model="claude-haiku-5-5",
            task_kind="extract",
            input_tokens=1000,
            output_tokens=100,
        )
    activity.flush()
    [s] = activity.read({})["last_hour"]
    assert (s["calls"], s["tokens_in"], s["tokens_out"]) == (3, 3000, 300)
    assert s["cost_usd"] == pytest.approx(3 * (1000 * 0.10 + 100 * 0.50) / 1e6)


def test_an_older_table_gets_the_new_columns():
    with db._conn() as c:
        c.execute("DROP TABLE IF EXISTS activity_log")
        c.execute(
            "CREATE TABLE activity_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, process TEXT, "
            "pid INTEGER, kind TEXT NOT NULL, service TEXT, method TEXT, target TEXT, status INTEGER, ms INTEGER, "
            "size INTEGER, level TEXT, source TEXT, message TEXT, detail TEXT)"
        )
    activity.ensure_tables()
    with db._conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(activity_log)")}
    assert {"tokens_in", "tokens_out", "cache_read", "cache_write", "cost_usd"} <= cols


@pytest.fixture
def fx_state(monkeypatch):
    monkeypatch.setattr(activity, "_fx_mem", None)
    monkeypatch.setattr(activity, "_fx_retry_at", 0.0)
    activity.ensure_tables()
    with db._conn() as c:
        c.execute("DELETE FROM activity_fx")
    yield
    with db._conn() as c:
        c.execute("DELETE FROM activity_fx")


def test_usd_inr_is_fetched_once_a_day(fx_state, monkeypatch):
    from datetime import date
    from decimal import Decimal

    from traveldesk.ops import fx

    calls = []
    monkeypatch.setattr(
        fx, "_fetch", lambda cur, on: calls.append(cur) or (Decimal("92.98"), date(2026, 12, 4))
    )
    r = activity.usd_inr()
    assert r["rate"] == 92.98 and r["rate_date"] == "2026-12-04" and not r["stale"]
    activity.usd_inr()
    assert calls == ["USD"]


def test_usd_inr_falls_back_to_the_last_rate_and_never_invents_one(fx_state, monkeypatch):
    from traveldesk.ops import fx

    def down(*_a):
        raise fx.FxUnavailable("offline")

    monkeypatch.setattr(fx, "_fetch", down)
    assert activity.usd_inr() is None
    with db._conn() as c:
        c.execute("INSERT INTO activity_fx VALUES ('2026-12-01', 92.5, '2026-11-30', 'ECB via Frankfurter')")
    monkeypatch.setattr(activity, "_fx_retry_at", 0.0)
    r = activity.usd_inr()
    assert r["rate"] == 92.5 and r["stale"] is True and r["rate_date"] == "2026-11-30"
