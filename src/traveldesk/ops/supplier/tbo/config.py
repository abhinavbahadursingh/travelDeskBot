"""TBO configuration, resolved from OpsSettings (env / .env).

Staging defaults are the hosts named in docs/tbo/TBO_Flight_API_Analysis.pdf, switched to https
(the docs only show http: OPEN_QUESTIONS.md Q2). Production has no defaults: every URL must be set,
and TBO_ALLOW_PROD=true is needed as well, so a stray TBO_ENV=prod can't reach the live API.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo

from traveldesk.ops.settings import OpsSettings, get_settings
from traveldesk.ops.supplier.tbo.errors import TboConfigError
from traveldesk.ops.supplier.tbo.models import UrlGroup

CLIENT_ID = {"staging": "ApiIntegrationNew", "prod": "tboprod"}

# TBO-OPEN-QUESTION Q2: everything after the host is assumed except /extapi/v1 (V11) and the
# service names BookingEngineService_Air / _AirBook. SharedServices is not in the PDF at all.
STAGING_URLS: dict[UrlGroup, str] = {
    UrlGroup.SHARED: "https://api.tektravels.com/SharedServices/SharedData.svc/rest",
    UrlGroup.SEARCH: "https://apiv11.tektravels.com/extapi/v1",
    UrlGroup.AIR: "https://api.tektravels.com/BookingEngineService_Air/AirService.svc/rest",
    UrlGroup.BOOK: "https://api.tektravels.com/BookingEngineService_Air/AirService.svc/rest",
    UrlGroup.SECTORS: "https://tboapi.travelboutiqueonline.com",
}


@dataclass(frozen=True)
class TboConfig:
    env: str  # staging | prod
    client_id: str
    username: str
    password: str = field(repr=False)
    end_user_ip: str
    urls: dict[UrlGroup, str]
    timeout_book_s: float = 300.0
    timeout_default_s: float = 60.0
    token_tz: ZoneInfo = ZoneInfo("Asia/Kolkata")
    trace_max_age_s: int = 720
    duplicate_window: timedelta = timedelta(days=5)
    poll_interval_s: float = 12.0
    reconcile_give_up: timedelta = timedelta(minutes=30)
    hold_release_margin: timedelta = timedelta(hours=2)
    enrich_top_n: int = 10
    enrich_wait_s: float = 8.0
    cutoff_domestic: timedelta = timedelta(hours=2)
    cutoff_international: timedelta = timedelta(hours=4)
    airline_cutoff: timedelta = timedelta(0)
    online_cancel_lcc: frozenset[str] = frozenset({"6E", "IX", "SG", "FZ", "QP"})
    air_amendment_enabled: bool = False
    api_log_max_bytes: int = 2_000_000

    def missing(self) -> list[str]:
        """Settings still empty (credentials or URLs)."""
        out = [
            name
            for name, v in (
                ("TBO_USERNAME", self.username),
                ("TBO_PASSWORD", self.password),
                ("TBO_END_USER_IP", self.end_user_ip),
            )
            if not v
        ]
        out += [f"TBO_URL_{g.value.upper()}" for g in UrlGroup if not self.urls.get(g)]
        return out

    def require_ready(self) -> None:
        missing = self.missing()
        if missing:
            raise TboConfigError(
                "TBO is not configured: set "
                + ", ".join(missing)
                + " in .env (staging credentials from TBO)."
            )


def load(settings: OpsSettings | None = None) -> TboConfig:
    s = settings or get_settings()
    env = "prod" if s.tbo_env in ("prod", "live") else "staging"
    if env == "prod" and not s.tbo_allow_prod:
        raise TboConfigError("TBO_ENV=prod refused: set TBO_ALLOW_PROD=true only on the production server.")
    defaults = STAGING_URLS if env == "staging" else {}
    given = {
        UrlGroup.SHARED: s.tbo_url_shared,
        UrlGroup.SEARCH: s.tbo_url_search,
        UrlGroup.AIR: s.tbo_url_air or s.tbo_air_base_url,
        UrlGroup.BOOK: s.tbo_url_book or s.tbo_air_base_url,
        UrlGroup.SECTORS: s.tbo_url_sectors,
    }
    urls = {g: (given[g] or defaults.get(g, "")).rstrip("/") for g in UrlGroup}
    return TboConfig(
        env=env,
        client_id=s.tbo_client_id or CLIENT_ID[env],
        username=s.tbo_username,
        password=s.tbo_password.get_secret_value(),
        end_user_ip=s.tbo_end_user_ip,
        urls=urls,
        timeout_book_s=s.tbo_timeout_book_s,
        timeout_default_s=s.tbo_timeout_default_s,
        token_tz=ZoneInfo(s.tbo_token_tz),
        trace_max_age_s=s.tbo_trace_max_age_s,
        duplicate_window=s.tbo_duplicate_window,
        poll_interval_s=s.tbo_poll_interval_s,
        reconcile_give_up=s.tbo_reconcile_give_up,
        hold_release_margin=s.tbo_hold_release_margin,
        enrich_top_n=s.tbo_enrich_top_n,
        enrich_wait_s=s.tbo_enrich_wait_s,
        cutoff_domestic=s.tbo_cutoff_domestic,
        cutoff_international=s.tbo_cutoff_international,
        airline_cutoff=s.tbo_airline_cutoff,
        online_cancel_lcc=frozenset(c.upper() for c in s.tbo_online_cancel_lcc),
        air_amendment_enabled=s.tbo_air_amendment_enabled,
        api_log_max_bytes=s.tbo_api_log_max_bytes,
    )
