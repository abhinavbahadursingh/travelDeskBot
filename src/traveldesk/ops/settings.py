"""Ops settings from the environment (and the project's .env), via pydantic-settings.

Same project root rule as traveldesk.config: TRAVELDESK_HOME, else the cwd.
"""

from __future__ import annotations

import os
import re
from datetime import timedelta
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_duration(value: object) -> timedelta:
    """'5d', '2h', '90m', '1h30m', '45' (minutes), or a timedelta → timedelta."""
    if isinstance(value, timedelta):
        return value
    s = str(value).strip().lower()
    if re.fullmatch(r"\d+", s):
        return timedelta(minutes=int(s))
    m = re.fullmatch(r"(?:(\d+)d)?\s*(?:(\d+)h)?\s*(?:(\d+)m)?", s)
    if not s or not m or not any(m.groups()):
        raise ValueError(f"not a duration: {value!r} (use e.g. 5d, 2h, 90m, 1h30m)")
    return timedelta(days=int(m.group(1) or 0), hours=int(m.group(2) or 0), minutes=int(m.group(3) or 0))


def project_root() -> Path:
    return Path(os.getenv("TRAVELDESK_HOME") or Path.cwd()).resolve()


class OpsSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(project_root() / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # SQLAlchemy URL. Empty = the bot's SQLite file (DATABASE_PATH, relative to the project root),
    # so ops_* tables sit next to the legacy tables. Postgres: postgresql+psycopg://user@host/db
    ops_database_url: str = ""
    database_path: str = "traveldesk.db"

    display_tz: str = "Asia/Kolkata"
    supplier: str = "letsfg"  # letsfg | tbo
    hotel_supplier: str = ""  # letsfg | tbo; empty = the same as `supplier`

    # TBO. Flights: ops/supplier/tbo/ (config resolved in tbo/config.py); hotels: tbo_hotels.py (stub).
    # "live" is the old spelling of "prod" and still accepted.
    tbo_env: Literal["staging", "prod", "live"] = "staging"
    # Production calls are refused unless this is also true (a guard against a stray TBO_ENV=prod).
    tbo_allow_prod: bool = False
    tbo_air_base_url: str = ""  # legacy single URL; per-group URLs below take precedence
    tbo_hotel_base_url: str = ""
    tbo_client_id: str = ""  # empty = ApiIntegrationNew (staging) / tboprod (prod)
    tbo_username: str = ""
    tbo_password: SecretStr = SecretStr("")
    tbo_agency_id: str = ""
    tbo_end_user_ip: str = ""  # the IP TBO has on file for this agency's server
    # One base URL per method group (they differ per method; see docs/tbo/OPEN_QUESTIONS.md Q2).
    # Empty = the staging default from tbo/config.py. Production has no defaults: set all five.
    tbo_url_shared: str = ""  # Authenticate, GetAgencyBalance, Logout
    tbo_url_search: str = ""  # V11 Search, FareUpsell
    tbo_url_air: str = ""  # FareRule, FareQuote, SSR, cancellation/change requests
    tbo_url_book: str = ""  # Book, Ticket, GetBookingDetails, ReleasePNRRequest
    tbo_url_sectors: str = ""  # GetAirlineSectorList
    tbo_timeout_book_s: float = 300.0  # Book and Ticket
    tbo_timeout_default_s: float = 60.0
    tbo_token_tz: str = "Asia/Kolkata"  # the "calendar day" a TokenId lives for
    # TraceId lives 15 min; re-search before FareQuote/Book/Ticket once it is older than this.
    tbo_trace_max_age_s: int = 12 * 60
    # Our own duplicate check (same route, date, airline, flight, passengers) looks back this far.
    tbo_duplicate_window: timedelta = timedelta(days=5)
    # Poll GetBookingDetails this often after a Book/Ticket timeout or an unclear TicketStatus.
    tbo_poll_interval_s: float = 12.0
    # …and hand the session to ops (NEEDS_MANUAL_REVIEW) if it is still unclear after this long.
    tbo_reconcile_give_up: timedelta = timedelta(minutes=30)
    # Unpaid holds are released this long before LastTicketDate.
    tbo_hold_release_margin: timedelta = timedelta(hours=2)
    # FareUpsell/FareRule enrichment: how many top results, and how long the first answer waits.
    tbo_enrich_top_n: int = 10
    tbo_enrich_wait_s: float = 8.0
    # Cut-offs: a cancel/reissue must reach TBO this long before the airline's own cut-off,
    # which is taken as departure minus tbo_airline_cutoff (unknown per airline: Q10).
    tbo_cutoff_domestic: timedelta = timedelta(hours=2)
    tbo_cutoff_international: timedelta = timedelta(hours=4)
    tbo_airline_cutoff: timedelta = timedelta(0)
    # LCC airlines TBO cancels online (GDS and NDC bookings are always online).
    tbo_online_cancel_lcc: list[str] = ["6E", "IX", "SG", "FZ", "QP"]
    tbo_air_amendment_enabled: bool = False  # post-ticket SSR (endpoint unconfirmed: Q5)
    tbo_api_log_max_bytes: int = 2_000_000  # a logged body above this is cut (search responses)
    # Markup on the customer price, per org id (JSON in .env): {"1": {"pct": 0, "flat_paise": 0}}.
    # Orgs not listed get "default", then 0. Our own team is 0.
    flight_markup: dict[str, dict[str, float]] = {}
    # The Hotel API has its own login, separate from Air.
    tbo_hotel_username: str = ""
    tbo_hotel_password: SecretStr = SecretStr("")
    # Alert when the prepaid agency wallet falls below this (₹50,000).
    tbo_low_balance_alert_paise: int = 5_000_000

    # Slack (the scheduler posts with the bot's token; the bot itself handles button clicks)
    slack_bot_token: str = ""
    ops_slack_channel: str = ""  # e.g. #travel-ops or its channel ID (C…)

    # Non-INR bookings are converted at the booking date's ECB rate from this API (ops.fx).
    # FX_API_BASE in .env; the UI's dashboard (server/api.ts) reads the same setting from this .env.
    # (api.frankfurter.app now only redirects here, and httpx doesn't follow redirects.)
    fx_api_base: str = "https://api.frankfurter.dev/v1"
    # The ledger catch-up job records completed bookings that couldn't be recorded at the time
    # (e.g. no FX rate yet), looking back this many days.
    ledger_catchup_days: int = 30

    # Phase 2 — watchdog
    watchdog_interval_hours: float = 3.0
    fare_drop_threshold_paise: int = 50_000  # ₹500
    schedule_drift_minutes: int = 20
    # Skip a booking re-checked more recently than this (restarted / overlapping runs).
    watchdog_min_recheck_minutes: int = 150

    # Phase 3 — end-of-day leakage digest
    digest_time_ist: str = "19:00"  # HH:MM, Asia/Kolkata
    refund_pending_max_days: int = 7
    company_gstin: str = ""  # invoices must be billed to this GSTIN; empty = only check it's valid
    # GST details sent on the lead passenger of our own company bookings (for ITC).
    company_name: str = ""
    company_email: str = ""
    company_phone: str = ""
    company_address: str = ""
    # GST: company's state code (e.g. "27"); empty = the GSTIN's first two digits. Same state as the
    # supplier → CGST+SGST, else IGST. No COMPANY_GSTIN → GST still computed, ITC status "na".
    company_state_code: str = ""
    digest_max_items_per_bucket: int = 10  # upper bound; lowered automatically to fit Slack's 50 blocks
    # e.g. http://mac-mini.local:5173 → [Open booking] links to /dashboard?booking=<id>
    dashboard_url: str = ""

    # Ledger: a booking-time (pending) debit with no ticket after this → "Charged, no ticket".
    # Also when a pending group traveller is moved to "needs action".
    ticket_timeout: timedelta = timedelta(hours=2)
    # An unpaid supplier pay link older than this → digest "Awaiting payment".
    awaiting_payment_alert: timedelta = timedelta(minutes=30)

    # Phase 4 — group booking
    # per_traveller: re-search the same flight before each traveller and book a fresh offer.
    # shared: book the one picked offer for everyone (only if the supplier allows offer reuse).
    group_offer_mode: Literal["per_traveller", "shared"] = "per_traveller"
    # A re-priced fare may rise this much (and stay ≤ MAX_PRICE) and still book without asking.
    price_tolerance_pct: float = 5.0

    @field_validator(
        "ticket_timeout",
        "awaiting_payment_alert",
        "tbo_duplicate_window",
        "tbo_reconcile_give_up",
        "tbo_hold_release_margin",
        "tbo_cutoff_domestic",
        "tbo_cutoff_international",
        "tbo_airline_cutoff",
        mode="before",
    )
    @classmethod
    def _duration(cls, v: object) -> timedelta:
        return parse_duration(v)

    @property
    def database_url(self) -> str:
        if self.ops_database_url:
            return self.ops_database_url
        path = Path(self.database_path)
        if not path.is_absolute():
            path = project_root() / path
        return f"sqlite:///{path}"


@lru_cache(maxsize=1)
def get_settings() -> OpsSettings:
    return OpsSettings()
