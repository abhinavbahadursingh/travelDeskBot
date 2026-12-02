"""Traveller sign-in for the /book page: who the page books as.

* Username: the traveller's Slack name (real name or display name, looked up
  with users:read). Their travellers.json name and their Slack member ID are
  accepted too. Case and extra spaces don't matter.
* Password: DEFAULT_PASSWORD ("0000") for everyone until one is set with
  `python -m traveldesk.web.user_auth <slack id>`. Set passwords are stored in
  the `traveller_logins` table (PBKDF2-SHA256, per-user salt).
* A successful sign-in returns a session token. The page sends it back in the
  `X-User-Session` header, and every /api/book call then acts as that traveller.
  Sessions are kept in memory (a web-service restart signs everyone out) and
  expire after SESSION_HOURS.
* Repeated wrong passwords for one username lock it for LOCK_SECONDS.
* WEB_LOGIN_REQUIRED=false turns the check off (the old behaviour: the page
  picks any traveller). The tests run that way, except the sign-in tests.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime

from traveldesk import config
from traveldesk.storage import db
from traveldesk.web.admin_auth import _hash
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.web.login")

DEFAULT_PASSWORD = "0000"
SESSION_HOURS = 12
MAX_FAILURES, LOCK_SECONDS = 5, 300
NAME_CACHE_SECONDS = 3600
HEADER = "X-User-Session"

REQUIRED = os.environ.get("WEB_LOGIN_REQUIRED", "true").strip().lower() not in ("0", "false", "no", "off")

_sessions: dict[str, tuple[str, float]] = {}  # token -> (slack id, expires_at)
_failures: dict[str, tuple[int, float]] = {}  # typed username -> (count, first_failure_at)
_names: dict[str, tuple[tuple[str, ...], float]] = {}  # slack id -> (slack names, fetched_at)
_mem_lock = threading.Lock()


# --- names --------------------------------------------------------------------------


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def _fetch_slack_names(user: str) -> tuple[str, ...]:
    """The Slack account's real and display names; () without users:read or Slack."""
    try:
        from traveldesk.web import slack_out

        u = slack_out.client().users_info(user=user)["user"]
    except Exception:  # noqa: BLE001 — no scope / no network: fall back to travellers.json
        log.info("no Slack name for %s; using the travellers.json name", user)
        return ()
    p = u.get("profile") or {}
    names = (p.get("real_name"), u.get("real_name"), p.get("display_name"))
    return tuple(dict.fromkeys(str(n).strip() for n in names if n and str(n).strip()))


def slack_names(user: str) -> tuple[str, ...]:
    now = time.time()
    with _mem_lock:
        hit = _names.get(user)
    if hit and now - hit[1] < NAME_CACHE_SECONDS:
        return hit[0]
    names = _fetch_slack_names(user)
    with _mem_lock:
        _names[user] = (names, now)
    return names


def _profile_name(base: dict) -> str:
    return " ".join(p for p in (base.get("given_name"), base.get("family_name")) if p)


def username(user: str, base: dict | None = None) -> str:
    """The name the sign-in box is filled with: Slack name, else the travellers.json name."""
    names = slack_names(user)
    if names:
        return names[0]
    base = base if base is not None else config.refresh_travellers().get(user) or {}
    return _profile_name(base) or user


def _resolve(typed: str) -> list[str]:
    """Slack IDs whose names match what was typed."""
    want = _norm(typed)
    out = []
    for user, base in list(config.refresh_travellers().items()):
        if not isinstance(base, dict):
            continue
        accepted = {_norm(user), _norm(_profile_name(base)), *(_norm(n) for n in slack_names(user))}
        if want in accepted - {""}:
            out.append(user)
    return out


# --- passwords ----------------------------------------------------------------------


def _ensure_table(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS traveller_logins ("
        "user_id TEXT PRIMARY KEY, salt BLOB NOT NULL, pw_hash BLOB NOT NULL, updated_at TEXT)"
    )


def set_password(user: str, password: str) -> None:
    if not user or not password:
        raise ValueError("Slack ID and password are required")
    salt = secrets.token_bytes(16)
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute(
            "INSERT INTO traveller_logins (user_id, salt, pw_hash, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET salt=excluded.salt, pw_hash=excluded.pw_hash, "
            "updated_at=excluded.updated_at",
            (user, salt, _hash(password, salt), datetime.now().isoformat(timespec="seconds")),
        )


def _verify(user: str, password: str) -> bool:
    with db._lock, db._conn() as c:
        _ensure_table(c)
        row = c.execute("SELECT salt, pw_hash FROM traveller_logins WHERE user_id=?", (user,)).fetchone()
    if not row:  # no password set yet: the default
        return hmac.compare_digest(password.encode(), DEFAULT_PASSWORD.encode())
    return hmac.compare_digest(_hash(password, row[0]), row[1])


# --- sessions -----------------------------------------------------------------------


def login(body: dict) -> dict:
    typed = str(body.get("username") or "")
    password = str(body.get("password") or "")
    key = _norm(typed)
    if not key or not password:
        raise BookingError(400, "Enter your name and password.")
    now = time.time()
    with _mem_lock:
        count, since = _failures.get(key, (0, now))
        if count >= MAX_FAILURES and now - since < LOCK_SECONDS:
            raise BookingError(429, "Too many wrong passwords. Try again in a few minutes.")
    # A name two travellers share must be told apart: the page sends the Slack ID it meant.
    matches = _resolve(typed)
    wanted = str(body.get("user") or "")
    if wanted and wanted in matches:
        matches = [wanted]
    user = matches[0] if len(matches) == 1 else None
    if not user or not _verify(user, password):
        with _mem_lock:
            count, since = _failures.get(key, (0, now))
            if now - since >= LOCK_SECONDS:
                count, since = 0, now
            _failures[key] = (count + 1, since)
        log.info("traveller sign-in failed for %r", typed)
        raise BookingError(401, "Wrong name or password.")
    token = secrets.token_urlsafe(32)
    with _mem_lock:
        _failures.pop(key, None)
        _sessions[token] = (user, now + SESSION_HOURS * 3600)
    log.info("traveller %s signed in on the web page", user)
    return {"session": token, "user": user, "username": username(user), "expires_in": SESSION_HOURS * 3600}


def _token(headers) -> str:
    return str((headers or {}).get(HEADER) or "").strip()


def current(headers) -> str | None:
    token = _token(headers)
    with _mem_lock:
        hit = _sessions.get(token) if token else None
        if hit and hit[1] < time.time():
            _sessions.pop(token, None)
            hit = None
    return hit[0] if hit else None


def require(headers) -> str:
    """The signed-in traveller's Slack ID, or 401."""
    user = current(headers)
    if not user:
        raise BookingError(401, "Please sign in.", sign_in=True)
    return user


def logout(headers) -> dict:
    with _mem_lock:
        _sessions.pop(_token(headers), None)
    return {"ok": True}


def main() -> None:
    """Set a traveller's /book password: python -m traveldesk.web.user_auth <slack id>"""
    import getpass
    import sys

    if len(sys.argv) < 2:
        raise SystemExit("Usage: python -m traveldesk.web.user_auth <slack member id>")
    user = sys.argv[1].strip()
    if user not in config.refresh_travellers():
        raise SystemExit(f"{user} isn't in travellers.json.")
    pw = getpass.getpass(f"New /book password for {user}: ")
    if len(pw) < 4 or pw != getpass.getpass("Again: "):
        raise SystemExit("Passwords must match and be at least 4 characters.")
    set_password(user, pw)
    print(f"Password set for {user}.")


if __name__ == "__main__":
    main()
