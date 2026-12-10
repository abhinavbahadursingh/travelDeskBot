"""Loads settings from .env and travellers.json.

Everything is read from one project root:
  TRAVELDESK_HOME (environment variable; not read from .env) if set,
  otherwise the current working directory.
That folder holds .env, travellers.json and, by default, traveldesk.db.
"""

import json
import os
from pathlib import Path

from dotenv import load_dotenv

BASE = Path(os.getenv("TRAVELDESK_HOME") or Path.cwd()).resolve()
load_dotenv(BASE / ".env")


def _req(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Missing {name} in .env")
    return value


def _opt(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


SLACK_BOT_TOKEN = _req("SLACK_BOT_TOKEN")
SLACK_APP_TOKEN = _req("SLACK_APP_TOKEN")

# The AI provider is Claude (recorded on each request and in ai_usage).
AI_PROVIDER = "claude"
_req("ANTHROPIC_API_KEY")  # read by the anthropic SDK itself

# Intelligent model routing. Haiku handles routine/fast tasks (intent, airport
# lookup, data extraction, formatting); Sonnet handles complex itineraries,
# multi-city, ambiguous requests and recovery. Both IDs are configurable so a
# newer Anthropic release can be rolled in without a code change.
CLAUDE_HAIKU_MODEL = _opt("CLAUDE_HAIKU_MODEL", "claude-haiku-5-5")
CLAUDE_SONNET_MODEL = _opt("CLAUDE_SONNET_MODEL", "claude-sonnet-5-5")

# Local model (mlx_lm.server, OpenAI-compatible API) tried first for the task kinds in
# LOCAL_LLM_TASKS; any timeout, error or answer that fails Python's checks falls back to
# the Anthropic model for that call. Off by default. LOCAL_LLM_MODEL must be the name
# the server was started with. LOCAL_LLM_TIMEOUT_S covers the queue wait (one call at a
# time) and the request.
LOCAL_LLM_ENABLED = _opt("LOCAL_LLM_ENABLED", "false").lower() in ("1", "true", "yes")
LOCAL_LLM_BASE_URL = _opt("LOCAL_LLM_BASE_URL", "http://127.0.0.1:8080/v1").rstrip("/")
LOCAL_LLM_MODEL = _opt("LOCAL_LLM_MODEL", "mlx-community/Qwen3-30B-A3B-4bit")
LOCAL_LLM_TASKS = frozenset(
    t.strip() for t in _opt("LOCAL_LLM_TASKS", "extract,pick").split(",") if t.strip()
)
LOCAL_LLM_TIMEOUT_S = float(_opt("LOCAL_LLM_TIMEOUT_S", "20"))

# LetsFG Developer REST API (search + book with X-API-Key).
# LETSFG_TOKEN is still accepted as the key for existing .env files.
LETSFG_API_BASE = _opt("LETSFG_API_BASE", "https://letsfg.co/developers/api/v1").rstrip("/")
LETSFG_API_KEY = _opt("LETSFG_API_KEY") or _opt("LETSFG_TOKEN")


def letsfg_required(env=os.environ) -> bool:
    """LetsFG is a supplier here: SUPPLIER (default letsfg) or HOTEL_SUPPLIER (default: SUPPLIER)
    names it. Only then is LETSFG_API_KEY required (ops/settings.py reads the same two)."""
    flights = (env.get("SUPPLIER") or "").strip().lower() or "letsfg"
    hotels = (env.get("HOTEL_SUPPLIER") or "").strip().lower() or flights
    return "letsfg" in (flights, hotels)


if not LETSFG_API_KEY and letsfg_required():
    raise SystemExit(
        "Missing LETSFG_API_KEY (or LETSFG_TOKEN) in .env (SUPPLIER or HOTEL_SUPPLIER is letsfg)"
    )

CURRENCY = _opt("CURRENCY", "INR")
BOOKING_RULE = _opt(
    "BOOKING_RULE",
    "Pick the cheapest nonstop economy flight inside the requested time window.",
)
_cap = _opt("MAX_PRICE")
MAX_PRICE = float(_cap) if _cap else None
DRY_RUN = _opt("DRY_RUN", "true").lower() in ("1", "true", "yes")

# Slack member IDs (comma-separated) told when a booking needs a human:
# e.g. LetsFG still refuses after passport details were added.
TRAVEL_ADMINS = [u.strip() for u in _opt("TRAVEL_ADMIN_SLACK_IDS").split(",") if u.strip()]
# Slack member IDs (comma-separated) who get "Pay now" links when a card is
# declined and LetsFG offers a secure payment page. Empty = the traveller.
PAYMENT_APPROVERS = [u.strip() for u in _opt("PAYMENT_APPROVER_SLACK_IDS").split(",") if u.strip()]
# How long a pay link is followed when LetsFG gives no valid_until.
PAY_LINK_TIMEOUT_MINUTES = int(_opt("PAY_LINK_TIMEOUT_MINUTES", "60"))
# Still unpaid at this share of the link's lifetime (after the reminder at half):
# the link also goes to these Slack IDs (empty = TRAVEL_ADMIN_SLACK_IDS) and the
# ops channel. 0 = off.
PAYMENT_BACKUP_APPROVERS = [
    u.strip() for u in _opt("PAYMENT_BACKUP_APPROVER_SLACK_IDS").split(",") if u.strip()
]
PAY_ESCALATE_AT = float(_opt("PAY_ESCALATE_AT", "0.8"))
# "I don't have a passport": alternatives departing within ± this many hours.
ALT_WINDOW_HOURS = float(_opt("ALT_WINDOW_HOURS", "3"))

POLL_SECONDS = int(_opt("POLL_SECONDS", "45"))
POLL_MAX_MINUTES = int(_opt("POLL_MAX_MINUTES", "30"))
# A booking still not ticketed after POLL_MAX_MINUTES ('timeout') is re-checked
# every TIMEOUT_RECHECK_MINUTES for TIMEOUT_RECHECK_HOURS after the request (0 = off).
TIMEOUT_RECHECK_MINUTES = float(_opt("TIMEOUT_RECHECK_MINUTES", "15"))
TIMEOUT_RECHECK_HOURS = float(_opt("TIMEOUT_RECHECK_HOURS", "72"))
# A confirmation card older than this re-prices the fare on Confirm instead of
# booking it (0 = cards never go stale).
CONFIRM_CARD_MINUTES = float(_opt("CONFIRM_CARD_MINUTES", "20"))
# Slack: book this many seconds after the confirmation card unless the traveller
# clicks Edit or Cancel. 0 = off (always wait for Confirm). Only ever runs with
# DRY_RUN off, a complete profile and a fare under MAX_PRICE.
AUTO_BOOK_SECONDS = max(0, int(_opt("AUTO_BOOK_SECONDS", "0")))
# Round trips: also search the two one-way legs and book them as two tickets
# when that saves at least SPLIT_MIN_SAVINGS_INR or SPLIT_MIN_SAVINGS_PCT % of
# the combined fare, whichever is higher. LetsFG has no holds, so the combined
# fare is preferred. SPLIT_SEARCH=false searches the combined fare only.
SPLIT_SEARCH = _opt("SPLIT_SEARCH", "true").lower() in ("1", "true", "yes")
SPLIT_MIN_SAVINGS_INR = float(_opt("SPLIT_MIN_SAVINGS_INR", "1000"))
SPLIT_MIN_SAVINGS_PCT = float(_opt("SPLIT_MIN_SAVINGS_PCT", "10"))
# After LetsFG answers a search with 402/429 (allowance used up), round trips
# use the combined fare only for this long.
SPLIT_PAUSE_MINUTES = float(_opt("SPLIT_PAUSE_MINUTES", "60"))
# Testing only, and only while DRY_RUN is on: the return leg of a split round
# trip "fails", so the partial-failure choices can be tried without real money.
DRY_RUN_FAIL_RETURN = DRY_RUN and _opt("DRY_RUN_FAIL_RETURN", "false").lower() in ("1", "true", "yes")
# Health signal: one "heartbeat" log line this often (0 = off).
HEARTBEAT_SECONDS = int(_opt("HEARTBEAT_SECONDS", "300"))
# Web /book searches that can run at once (each mostly waits on LetsFG); more queue.
SEARCH_WORKERS = max(1, int(_opt("SEARCH_WORKERS", "16")))

# Trip planner (/plan, traveldesk.plan).
# How often a held trip's flight price is searched again (each check is one LetsFG search).
PLAN_WATCH_HOURS = float(_opt("PLAN_WATCH_HOURS", "6"))
# A re-check must be at least this much cheaper (INR) before the traveller is told.
PLAN_DROP_MIN_INR = float(_opt("PLAN_DROP_MIN_INR", "300"))
# LetsFG sells a traveller a flight and a stay at least 24 hours apart: the stay is booked this
# long after the flight is ticketed (or when LetsFG's `available_from` says).
PLAN_HOTEL_GAP_HOURS = float(_opt("PLAN_HOTEL_GAP_HOURS", "24"))
# Seconds each planning step (flights, stays, destination) may take before it is reported as failed.
PLAN_STEP_TIMEOUT = float(_opt("PLAN_STEP_TIMEOUT", "150"))

# Most travellers one group booking may cover: /book (a travel admin picks people) and
# Slack (`/traveldesk … for @asha @ravi`). Each traveller gets their own one-passenger
# booking; the cap keeps what one click can set off small. The /book page asks the web
# service for it (GET /api/book/limits), so it is only set here.
GROUP_MAX = int(_opt("GROUP_MAX", "12"))
if GROUP_MAX < 1:
    raise SystemExit("GROUP_MAX in .env must be 1 or more")

# A relative DATABASE_PATH is relative to the project root.
DATABASE_PATH = str(BASE / _opt("DATABASE_PATH", "traveldesk.db"))

# Channel for ops alerts (same setting as the ops layer), e.g. #travel-ops or C…
OPS_SLACK_CHANNEL = _opt("OPS_SLACK_CHANNEL")

_travellers_file = BASE / "travellers.json"


def _read_travellers() -> dict:
    data = json.loads(_travellers_file.read_text())
    if not isinstance(data, dict):
        raise ValueError("the top level must be a JSON object keyed by Slack ID")
    return {k: v for k, v in data.items() if not k.startswith("_")}


def _travellers_problem(e: Exception) -> str:
    if isinstance(e, FileNotFoundError):
        return f"{_travellers_file} is missing (copy travellers.example.json)"
    if isinstance(e, json.JSONDecodeError):
        return f"{_travellers_file} is not valid JSON (line {e.lineno}, column {e.colno}: {e.msg})"
    return f"{_travellers_file} can't be read: {e}"


# A missing or broken travellers.json must not stop the process (launchd would
# restart it in a loop): start with nobody listed, keep the reason in
# TRAVELLERS_ERROR, and pick the file up as soon as it's fixed (refresh_travellers).
TRAVELLERS_ERROR: str | None = None
try:
    TRAVELLERS: dict = _read_travellers()
    _travellers_mtime: int | None = _travellers_file.stat().st_mtime_ns
except (OSError, ValueError) as _e:
    TRAVELLERS = {}
    _travellers_mtime = None
    TRAVELLERS_ERROR = _travellers_problem(_e)


def refresh_travellers() -> dict:
    """Re-read travellers.json when it changed on disk (e.g. edited in the admin
    panel), updating TRAVELLERS in place so every process sees the edit without a
    restart. A file that fails to parse keeps the last good copy (none, if it was
    already broken at startup); TRAVELLERS_ERROR says why until it's fixed."""
    global _travellers_mtime, TRAVELLERS_ERROR
    try:
        mtime = _travellers_file.stat().st_mtime_ns
    except OSError as e:
        if TRAVELLERS_ERROR:
            TRAVELLERS_ERROR = _travellers_problem(e)
        return TRAVELLERS
    if mtime != _travellers_mtime:
        try:
            data = _read_travellers()
        except (OSError, ValueError) as e:
            if TRAVELLERS_ERROR:  # still broken: report the latest problem
                TRAVELLERS_ERROR = _travellers_problem(e)
            return TRAVELLERS
        TRAVELLERS.clear()
        TRAVELLERS.update(data)
        _travellers_mtime = mtime
        TRAVELLERS_ERROR = None
    return TRAVELLERS
