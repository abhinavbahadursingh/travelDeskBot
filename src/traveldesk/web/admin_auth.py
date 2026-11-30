"""Admin panel login: username + password → session token.

* Accounts live in the `admin_users` table (PBKDF2-SHA256, per-user salt).
  When the table is empty a default account admin / admin is created —
  change that password before the panel is used by anyone else.
  Change it with: python -m traveldesk.web.admin_auth admin
* A successful login returns a random session token; the page sends it back
  in the `X-Admin-Session` header. Sessions are kept in memory (a web-service
  restart signs everyone out) and expire after SESSION_HOURS.
* Repeated wrong passwords for one username lock it for LOCK_SECONDS.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import threading
import time
from datetime import datetime

from traveldesk.storage import db
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.admin")

DEFAULT_USER, DEFAULT_PASSWORD = "admin", "admin"
SESSION_HOURS = 12
MAX_FAILURES, LOCK_SECONDS = 5, 300
_ITERATIONS = 200_000

_sessions: dict[str, tuple[str, float]] = {}  # token -> (username, expires_at)
_failures: dict[str, tuple[int, float]] = {}  # username -> (count, first_failure_at)
_mem_lock = threading.Lock()


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, _ITERATIONS)


def _ensure_table(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS admin_users ("
        "username TEXT PRIMARY KEY, salt BLOB NOT NULL, pw_hash BLOB NOT NULL, created_at TEXT)"
    )
    if c.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0] == 0:
        salt = secrets.token_bytes(16)
        c.execute(
            "INSERT INTO admin_users (username, salt, pw_hash, created_at) VALUES (?,?,?,?)",
            (DEFAULT_USER, salt, _hash(DEFAULT_PASSWORD, salt), datetime.now().isoformat(timespec="seconds")),
        )
        log.warning("created default admin account '%s' — change its password", DEFAULT_USER)


def set_password(username: str, password: str) -> None:
    """Create or update an admin account."""
    username = username.strip().lower()
    if not username or not password:
        raise ValueError("username and password are required")
    salt = secrets.token_bytes(16)
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute(
            "INSERT INTO admin_users (username, salt, pw_hash, created_at) VALUES (?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET salt=excluded.salt, pw_hash=excluded.pw_hash",
            (username, salt, _hash(password, salt), datetime.now().isoformat(timespec="seconds")),
        )


def _verify(username: str, password: str) -> bool:
    with db._lock, db._conn() as c:
        _ensure_table(c)
        row = c.execute("SELECT salt, pw_hash FROM admin_users WHERE username=?", (username,)).fetchone()
    if not row:
        _hash(password, b"\0" * 16)  # same work either way: don't reveal which usernames exist
        return False
    return hmac.compare_digest(_hash(password, row[0]), row[1])


def login(body: dict) -> dict:
    username = str(body.get("username") or "").strip().lower()
    password = str(body.get("password") or "")
    if not username or not password:
        raise BookingError(400, "Enter your admin ID and password.")
    now = time.time()
    with _mem_lock:
        count, since = _failures.get(username, (0, now))
        if count >= MAX_FAILURES and now - since < LOCK_SECONDS:
            raise BookingError(429, "Too many wrong passwords. Try again in a few minutes.")
    if not _verify(username, password):
        with _mem_lock:
            count, since = _failures.get(username, (0, now))
            if now - since >= LOCK_SECONDS:
                count, since = 0, now
            _failures[username] = (count + 1, since)
        log.info("admin login failed for %s", username)
        raise BookingError(401, "Wrong admin ID or password.")
    token = secrets.token_urlsafe(32)
    with _mem_lock:
        _failures.pop(username, None)
        _sessions[token] = (username, now + SESSION_HOURS * 3600)
    log.info("admin %s signed in", username)
    return {"session": token, "username": username, "expires_in": SESSION_HOURS * 3600}


def _token(headers) -> str:
    return str((headers or {}).get("X-Admin-Session") or "").strip()


def require(headers) -> str:
    """The signed-in admin's username, or 401."""
    token = _token(headers)
    with _mem_lock:
        hit = _sessions.get(token) if token else None
        if hit and hit[1] < time.time():
            _sessions.pop(token, None)
            hit = None
    if not hit:
        raise BookingError(401, "Please sign in.")
    return hit[0]


def logout(headers) -> dict:
    with _mem_lock:
        _sessions.pop(_token(headers), None)
    return {"ok": True}


def main() -> None:
    """Set an admin password: python -m traveldesk.web.admin_auth [username]"""
    import getpass
    import sys

    user = (sys.argv[1] if len(sys.argv) > 1 else DEFAULT_USER).strip().lower()
    pw = getpass.getpass(f"New password for {user}: ")
    if len(pw) < 8 or pw != getpass.getpass("Again: "):
        raise SystemExit("Passwords must match and be at least 8 characters.")
    set_password(user, pw)
    print(f"Password set for {user}.")


if __name__ == "__main__":
    main()
