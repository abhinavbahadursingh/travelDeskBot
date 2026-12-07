"""Local model (LOCAL_LLM_*) for extract and pick, with fallback to Anthropic.

Fakes only: the local server is a stub of local_llm._post and Anthropic a stub
client. No tokens are spent and nothing goes over the network."""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime
from types import SimpleNamespace

import httpx
import pytest

from tests.test_compact_offers import raw_offer
from traveldesk.agents import local_llm
from traveldesk.storage import db

TODAY = date(2026, 12, 5)
LOCAL_MODEL = "mlx-community/Qwen3-30B-A3B-4bit"

GOOD_ROUTE = {
    "origin": "BLR",
    "destination": "DEL",
    "origin_city": "Bengaluru",
    "destination_city": "New Delhi",
    "date_from": "2026-12-18",
    "return_from": None,
    "trip_type": "one_way",
    "return_time_pref": "any",
    "flex_days": 0,
    "passengers": 1,
}
CLAUDE_ROUTE = {
    **GOOD_ROUTE,
    "origin_city": "Bangalore",
    "destination_city": "Delhi",
    "status": "ok",
    "message": "",
}


class _FakeResp:
    def __init__(self, text: str):
        self.content = [SimpleNamespace(type="text", text=text)]
        self.stop_reason = "end_turn"
        self.usage = SimpleNamespace(
            input_tokens=100, output_tokens=20, cache_read_input_tokens=0, cache_creation_input_tokens=0
        )


class FakeLocal:
    """Stands in for mlx_lm.server's /chat/completions."""

    def __init__(self, reply="", exc: Exception | None = None, status=200, delay=0.0):
        self.reply, self.exc, self.status, self.delay = reply, exc, status, delay
        self.calls: list[dict] = []

    def __call__(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        if self.delay:
            time.sleep(self.delay)
        if self.exc:
            raise self.exc
        body = {
            "choices": [{"message": {"role": "assistant", "content": self.reply}}],
            "usage": {"prompt_tokens": 321, "completion_tokens": 12},
        }
        return httpx.Response(self.status, json=body)


@pytest.fixture
def agent(monkeypatch):
    from traveldesk.agents import claude_agent as a

    monkeypatch.setattr(a.config, "LOCAL_LLM_ENABLED", True)
    monkeypatch.setattr(a.config, "LOCAL_LLM_TASKS", frozenset({"extract", "pick"}))
    monkeypatch.setattr(a.config, "LOCAL_LLM_MODEL", LOCAL_MODEL)
    monkeypatch.setattr(a.config, "LOCAL_LLM_BASE_URL", "http://127.0.0.1:8080/v1")
    monkeypatch.setattr(a.config, "LOCAL_LLM_TIMEOUT_S", 2.0)
    monkeypatch.setattr(a.trip, "today", lambda: TODAY)
    monkeypatch.setattr(a, "_now_local", lambda: datetime(2026, 12, 5, 10, 0, tzinfo=a.trip.TZ))
    return a


@pytest.fixture
def claude(agent, monkeypatch):
    """Anthropic stub: answers each task with a fixed JSON and records the calls."""
    calls: list[dict] = []
    answers = {
        "extract": CLAUDE_ROUTE,
        "pick": {"status": "picked", "offer_id": "wo_2", "summary": "Claude's pick", "message": "ok"},
    }

    def create(**kw):
        calls.append(kw)
        kind = "extract" if "Extract the flight search" in kw["system"] else "pick"
        return _FakeResp(json.dumps(answers[kind]))

    monkeypatch.setattr(agent, "_client_singleton", SimpleNamespace(messages=SimpleNamespace(create=create)))
    return calls


def _local(monkeypatch, fake: FakeLocal) -> FakeLocal:
    monkeypatch.setattr(local_llm, "_post", fake)
    return fake


@pytest.fixture
def usage_rows():
    """ai_usage rows written during the test, without booking_rule's (test_booking_rule.py)."""
    with db._lock, db._conn() as c:
        start = c.execute("SELECT COALESCE(MAX(id), 0) FROM ai_usage").fetchone()[0]

    def rows():
        with db._lock, db._conn() as c:
            cur = c.execute(
                "SELECT provider, model, task_kind, input_tokens, output_tokens, est_cost_usd, "
                "fallback_reason, fallback_detail FROM ai_usage WHERE id > ? AND provider != 'rule' "
                "ORDER BY id",
                (start,),
            )
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    return rows


def _offers():
    return [raw_offer("wo_1", 44920.0), raw_offer("wo_2", 39000.0), raw_offer("wo_3", 51000.0)]


# --- success paths -----------------------------------------------------------------


def test_local_extract_is_used(agent, claude, monkeypatch, usage_rows):
    fake = _local(monkeypatch, FakeLocal("<think>\n\n</think>\n" + json.dumps(GOOD_ROUTE)))
    ex = agent._extract_route("Bangalore to Delhi 18 Dec", agent.config.CLAUDE_HAIKU_MODEL, None)
    assert (ex["origin"], ex["destination"], ex["date_from"], ex["status"]) == (
        "BLR",
        "DEL",
        "2026-12-18",
        "ok",
    )
    assert ex["passengers"] == 1 and ex["trip_type"] == "one_way"
    assert claude == []  # no Anthropic call
    sent = fake.calls[0]
    assert sent["url"] == "http://127.0.0.1:8080/v1/chat/completions"
    assert sent["json"]["temperature"] == 0 and sent["json"]["model"] == LOCAL_MODEL
    assert sent["json"]["messages"][0]["content"].startswith("/no_think")
    assert "2026-12-05" in sent["json"]["messages"][0]["content"]
    assert usage_rows() == [
        {
            "provider": "local",
            "model": LOCAL_MODEL,
            "task_kind": "extract",
            "input_tokens": 321,
            "output_tokens": 12,
            "est_cost_usd": 0.0,
            "fallback_reason": None,
            "fallback_detail": None,
        }
    ]


def test_local_extract_round_trip_defaults(agent, claude, monkeypatch):
    route = {**GOOD_ROUTE, "return_from": "2026-12-21", "trip_type": None, "return_time_pref": None}
    route |= {"flex_days": None, "passengers": None}
    _local(monkeypatch, FakeLocal(json.dumps(route)))
    ex = agent._extract_route("BLR to DEL 18 Dec back 21st", agent.config.CLAUDE_HAIKU_MODEL, None)
    assert ex["trip_type"] == "round_trip" and ex["return_from"] == "2026-12-21"
    assert (ex["return_time_pref"], ex["flex_days"], ex["passengers"]) == ("any", 0, 1)
    assert claude == []


def test_local_pick_is_used(agent, claude, monkeypatch, usage_rows):
    fake = _local(monkeypatch, FakeLocal("wo_2<|im_end|>"))  # as mlx_lm.server sends it
    res = agent._choose_one("DEL to DXB 22 Dec back 29 Dec", _offers(), None)
    assert res["status"] == "picked" and res["chosen"]["id"] == "wo_2"
    assert res["model"] == LOCAL_MODEL and res["shown"] == 3
    assert res["choice"]["summary"].startswith(
        "Air India AI 512, AI 933 · 22 Dec 22:55 DEL → 11:35 DXB · 1 stop"
    )
    assert "· back 29 Dec 13:10 DXB → 18:20 DEL · nonstop" in res["choice"]["summary"]
    assert "_local_shown" not in res["choice"]
    assert claude == []
    system, prompt = (m["content"] for m in fake.calls[0]["json"]["messages"])
    assert system.startswith("/no_think") and agent.config.BOOKING_RULE in system
    lines = prompt.split("Offers:\n")[1].splitlines()
    assert lines[0].startswith("wo_2|Air India|DEL 2026-12-22 22:55|DXB 2026-12-23 11:35|1|850|39000 INR|")
    assert [ln.split("|")[0] for ln in lines] == ["wo_2", "wo_1", "wo_3"]  # cheapest first
    assert [r["fallback_reason"] for r in usage_rows()] == [None]


# --- fallbacks ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply, reason",
    [
        ("Sure! Here is the route: origin BLR", "invalid_json"),
        (json.dumps({**GOOD_ROUTE, "origin": "BOM"}), "airport_code"),  # BOM is not in Bengaluru
        (json.dumps({**GOOD_ROUTE, "origin": None}), "no_origin_code"),  # unsure: null + city
        (json.dumps({**GOOD_ROUTE, "date_from": "2026-02-30"}), "bad_date_from"),
        (json.dumps({**GOOD_ROUTE, "date_from": "2026-11-01"}), "past_date"),
        (json.dumps({**GOOD_ROUTE, "passengers": 0.5}), "passengers"),
    ],
)
def test_bad_local_extract_falls_back(agent, claude, monkeypatch, usage_rows, reply, reason):
    _local(monkeypatch, FakeLocal(reply))
    ex = agent._extract_route("Bangalore to Delhi 18 Dec", agent.config.CLAUDE_HAIKU_MODEL, None)
    assert ex["origin"] == "BLR" and ex["origin_city"] == "Bangalore"  # Claude's answer
    assert [c["model"] for c in claude] == [agent.config.CLAUDE_HAIKU_MODEL]
    rows = usage_rows()
    assert [(r["provider"], r["fallback_reason"]) for r in rows] == [("local", reason), ("claude", None)]


@pytest.mark.parametrize("reply, reason", [("wo_999", "unknown_offer_id"), ("NONE", "none"), ("", "empty")])
def test_bad_local_pick_falls_back(agent, claude, monkeypatch, usage_rows, reply, reason):
    _local(monkeypatch, FakeLocal(reply))
    res = agent._choose_one("DEL to DXB 22 Dec", _offers(), None)
    assert res["status"] == "picked" and res["chosen"]["id"] == "wo_2"
    assert res["model"] == agent.config.CLAUDE_SONNET_MODEL and res["choice"][
        "summary"
    ] == agent._offer_summary(res["chosen"])
    assert [c["model"] for c in claude] == [agent.config.CLAUDE_SONNET_MODEL]
    assert [r["fallback_reason"] for r in usage_rows() if r["provider"] == "local"] == [reason]


@pytest.mark.parametrize(
    "fake, reason",
    [
        (FakeLocal(exc=httpx.ReadTimeout("slow")), "timeout"),
        (FakeLocal(exc=httpx.ConnectError("refused")), "connection"),
        (FakeLocal("wo_2", status=500), "http_500"),
        (FakeLocal(exc=RuntimeError("bug")), "error:RuntimeError"),
    ],
)
def test_local_server_problems_fall_back(agent, claude, monkeypatch, usage_rows, fake, reason):
    _local(monkeypatch, fake)
    ex = agent._extract_route("Bangalore to Delhi 18 Dec", agent.config.CLAUDE_HAIKU_MODEL, None)
    res = agent._choose_one("DEL to DXB 22 Dec", _offers(), None)
    assert ex["origin_city"] == "Bangalore" and res["choice"]["summary"] == agent._offer_summary(
        res["chosen"]
    )
    assert len(claude) == 2
    local = [r for r in usage_rows() if r["provider"] == "local"]
    assert [(r["task_kind"], r["fallback_reason"], r["est_cost_usd"]) for r in local] == [
        ("extract", reason, 0.0),
        ("pick", reason, 0.0),
    ]


def test_sonnet_retry_after_wrong_airport_never_goes_local(agent, claude, monkeypatch):
    fake = _local(monkeypatch, FakeLocal(json.dumps(GOOD_ROUTE)))
    wrong = [{"code": "GNY", "letsfg_city": "Sanliurfa", "model_city": "Baku"}]
    agent._extract_route("Delhi to Baku 18 Dec", agent.config.CLAUDE_SONNET_MODEL, None, wrong=wrong)
    assert fake.calls == [] and [c["model"] for c in claude] == [agent.config.CLAUDE_SONNET_MODEL]


def test_only_listed_tasks_go_local(agent, claude, monkeypatch):
    monkeypatch.setattr(agent.config, "LOCAL_LLM_TASKS", frozenset({"extract"}))
    fake = _local(monkeypatch, FakeLocal("wo_1"))
    res = agent._choose_one("DEL to DXB 22 Dec", _offers(), None)
    assert fake.calls == [] and res["model"] == agent.config.CLAUDE_SONNET_MODEL


# --- flag off ----------------------------------------------------------------------


def test_flag_off_is_todays_behaviour(agent, claude, monkeypatch, usage_rows):
    monkeypatch.setattr(agent.config, "LOCAL_LLM_ENABLED", False)

    def never(*_a, **_k):
        raise AssertionError("local server called with LOCAL_LLM_ENABLED=false")

    monkeypatch.setattr(local_llm, "_post", never)
    ex = agent._extract_route("Bangalore to Delhi 18 Dec", agent.config.CLAUDE_HAIKU_MODEL, None)
    res = agent._choose_one("DEL to DXB 22 Dec", _offers(), None)
    assert ex["origin_city"] == "Bangalore"
    assert res["model"] == agent.config.CLAUDE_SONNET_MODEL and res["choice"][
        "summary"
    ] == agent._offer_summary(res["chosen"])
    assert res["choice"] == {
        "status": "picked",
        "offer_id": "wo_2",
        "summary": agent._offer_summary(res["chosen"]),
        "message": "ok",
    }
    assert [c["model"] for c in claude] == [agent.config.CLAUDE_HAIKU_MODEL, agent.config.CLAUDE_SONNET_MODEL]
    assert "output_config" in claude[0] and "output_config" not in claude[1]
    rows = usage_rows()
    assert [r["provider"] for r in rows] == ["claude", "claude"]
    assert all(r["fallback_reason"] is None for r in rows)


# --- one request at a time ---------------------------------------------------------


def test_semaphore_serialises_concurrent_calls(monkeypatch):
    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def post(url, json=None, timeout=None):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.05)
        with lock:
            active["now"] -= 1
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(local_llm, "_post", post)
    results = []

    def call():
        results.append(
            local_llm.chat("s", "p", base_url="http://x/v1", model="m", max_tokens=5, timeout_s=5)[0]
        )

    threads = [threading.Thread(target=call) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results == ["ok"] * 5
    assert active["max"] == 1


def test_queue_wait_counts_toward_the_timeout(monkeypatch):
    monkeypatch.setattr(local_llm, "_post", FakeLocal("ok", delay=0.5))
    first = threading.Thread(
        target=local_llm.chat,
        args=("s", "p"),
        kwargs=dict(base_url="u", model="m", max_tokens=5, timeout_s=5),
    )
    first.start()
    time.sleep(0.05)
    with pytest.raises(local_llm.LocalError) as e:
        local_llm.chat("s", "p", base_url="u", model="m", max_tokens=5, timeout_s=0.1)
    assert e.value.reason == "busy"
    first.join()


# --- day words: the local model must not miscount weekdays (today = Sat 2026-12-05) ---


DAY_CASES = [
    # request, route, wrong date the model gave (2026-12-05 run), right date
    ("ghaziabad to chennai next monday", ("DEL", "Ghaziabad", "MAA", "Chennai"), "2026-12-08", "2026-12-07"),
    ("AMD to BLR next monday", ("AMD", "Ahmedabad", "BLR", "Bengaluru"), "2026-12-08", "2026-12-07"),
    ("DEL to BOM friday evening", ("DEL", "New Delhi", "BOM", "Mumbai"), "2026-12-09", "2026-12-11"),
    ("mujhe delhi se mumbai jana h kl dophar", ("DEL", "Delhi", "BOM", "Mumbai"), "2026-12-05", "2026-12-06"),
]


def _day_route(codes, day):
    o, oc, d, dc = codes
    return {
        **GOOD_ROUTE,
        "origin": o,
        "origin_city": oc,
        "destination": d,
        "destination_city": dc,
        "date_from": day,
    }


@pytest.mark.parametrize("request_, codes, wrong, _right", DAY_CASES)
def test_miscounted_day_falls_back(agent, claude, monkeypatch, usage_rows, request_, codes, wrong, _right):
    _local(monkeypatch, FakeLocal(json.dumps(_day_route(codes, wrong))))
    agent._extract_route(request_, agent.config.CLAUDE_HAIKU_MODEL, None)
    assert [c["model"] for c in claude] == [agent.config.CLAUDE_HAIKU_MODEL]
    rows = usage_rows()
    assert [(r["provider"], r["fallback_reason"], r["fallback_detail"]) for r in rows] == [
        ("local", "date_weekday_mismatch", wrong),  # the model's own date_from, for checking
        ("claude", None, None),
    ]


@pytest.mark.parametrize("request_, codes, _wrong, right", DAY_CASES)
def test_right_day_is_used(agent, claude, monkeypatch, request_, codes, _wrong, right):
    fake = _local(monkeypatch, FakeLocal(json.dumps(_day_route(codes, right))))
    ex = agent._extract_route(request_, agent.config.CLAUDE_HAIKU_MODEL, None)
    assert ex["date_from"] == right and claude == []
    system = fake.calls[0]["json"]["messages"][0]["content"]
    assert "Sat 2026-12-05 (today)\nSun 2026-12-06 (tomorrow)\nMon 2026-12-07\n" in system


@pytest.mark.parametrize(
    "request_, reply, expect",
    [
        (  # round trip with a return date and return time
            "Bangalore to Delhi 18 Dec, back 21 Dec evening",
            {"return_from": "2026-12-21", "trip_type": "round_trip", "return_time_pref": "evening"},
            {"trip_type": "round_trip", "return_from": "2026-12-21", "return_time_pref": "evening"},
        ),
        (  # flexible dates
            "Bangalore to Delhi 18 Dec plus minus 2 days",
            {"flex_days": 2},
            {"flex_days": 2, "trip_type": "one_way"},
        ),
        ("3 tickets Bangalore to Delhi 18 Dec", {"passengers": 3}, {"passengers": 3}),
        (  # Hinglish, "kal" = tomorrow
            "mujhe kal bangalore se delhi jana hai, 2 log",
            {"date_from": "2026-12-06", "passengers": 2},
            {"date_from": "2026-12-06", "passengers": 2},
        ),
    ],
)
def test_more_local_extracts_are_used(agent, claude, monkeypatch, request_, reply, expect):
    _local(monkeypatch, FakeLocal(json.dumps({**GOOD_ROUTE, **reply})))
    ex = agent._extract_route(request_, agent.config.CLAUDE_HAIKU_MODEL, None)
    assert claude == [] and ex["origin"] == "BLR" and ex["destination"] == "DEL"
    assert {k: ex[k] for k in expect} == expect


def test_weekday_for_any_day_word_must_match(agent, claude, monkeypatch):
    """The Hindi कल and आज count too; a word merely containing 'kal' (Kalyan) does not."""
    for request_, day, used in [
        ("बेंगलुरु से दिल्ली कल", "2026-12-06", True),
        ("बेंगलुरु से दिल्ली कल", "2026-12-07", False),
        ("Bangalore to Delhi today", "2026-12-05", True),
        ("Bangalore to Delhi aaj", "2026-12-06", False),
        ("Bangalore to Delhi 9 Dec, near kalyan", "2026-12-09", True),
    ]:
        claude.clear()
        _local(monkeypatch, FakeLocal(json.dumps({**GOOD_ROUTE, "date_from": day})))
        agent._extract_route(request_, agent.config.CLAUDE_HAIKU_MODEL, None)
        assert (claude == []) is used, request_


@pytest.mark.parametrize(
    "request_, hour, right, wrong",
    [
        ("DEL to BOM saturday evening", 10, "2026-12-05", "2026-12-12"),  # the evening is still ahead
        ("DEL to BOM saturday evening", 22, "2026-12-12", "2026-12-05"),  # it has passed
        ("DEL to BOM next saturday", 10, "2026-12-12", "2026-12-05"),
        ("DEL to BOM next saturday evening", 10, "2026-12-12", "2026-12-05"),
        ("DEL to BOM saturday", 10, "2026-12-12", "2026-12-05"),  # no time of day
    ],
)
def test_todays_weekday(agent, claude, monkeypatch, usage_rows, request_, hour, right, wrong):
    """Today is Saturday 2026-12-05."""
    monkeypatch.setattr(agent, "_now_local", lambda: datetime(2026, 12, 5, hour, 0, tzinfo=agent.trip.TZ))
    codes = ("DEL", "New Delhi", "BOM", "Mumbai")
    _local(monkeypatch, FakeLocal(json.dumps(_day_route(codes, right))))
    ex = agent._extract_route(request_, agent.config.CLAUDE_HAIKU_MODEL, None)
    assert ex["date_from"] == right and claude == []

    _local(monkeypatch, FakeLocal(json.dumps(_day_route(codes, wrong))))
    agent._extract_route(request_, agent.config.CLAUDE_HAIKU_MODEL, None)
    assert len(claude) == 1
    local = [r for r in usage_rows() if r["provider"] == "local"]
    assert [(r["fallback_reason"], r["fallback_detail"]) for r in local] == [
        (None, None),
        ("date_weekday_mismatch", wrong),
    ]
