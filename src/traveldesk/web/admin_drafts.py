"""Unsaved "Add traveller" form, autosaved per admin so nothing typed is lost.

The draft can hold passport details, so it is encrypted with the same key as
the traveller store (TRAVELDESK_DATA_KEY) in the `admin_drafts` table, and is
only ever returned to the admin who typed it. Adding the traveller deletes it.
"""

from __future__ import annotations

import json
from datetime import datetime

from cryptography.fernet import InvalidToken

from traveldesk.storage import db, secure_store
from traveldesk.web import admin
from traveldesk.web.errors import BookingError

_MAX_LEN = 100


def _ensure_table(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS admin_drafts ("
        "username TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, updated_at TEXT)"
    )


def _fernet():
    try:
        return secure_store._fernet()
    except secure_store.SecureStoreUnavailable:
        raise BookingError(409, "Drafts can't be saved: TRAVELDESK_DATA_KEY isn't set.") from None


def _clean(body: dict) -> dict:
    values = body.get("values") if isinstance(body.get("values"), dict) else {}
    out = {
        k: str(v)[:_MAX_LEN]
        for k, v in values.items()
        if k in admin.EDITABLE and isinstance(v, str) and v.strip()
    }
    draft_id = str(body.get("id") or "")[:30]
    return {"id": draft_id, "values": out}


def get(username: str) -> dict:
    f = _fernet()
    with db._lock, db._conn() as c:
        _ensure_table(c)
        row = c.execute(
            "SELECT ciphertext, updated_at FROM admin_drafts WHERE username=?", (username,)
        ).fetchone()
    if not row:
        return {"draft": None}
    try:
        data = json.loads(f.decrypt(row[0]).decode())
    except (InvalidToken, ValueError):
        return {"draft": None}
    return {"draft": {**_clean(data), "updated_at": row[1]}}


def save(username: str, body: dict) -> dict:
    data = _clean(body)
    if not data["id"] and not data["values"]:
        delete(username)
        return {"draft": None}
    token = _fernet().encrypt(json.dumps(data).encode())
    now = datetime.now().isoformat(timespec="seconds")
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute(
            "INSERT INTO admin_drafts (username, ciphertext, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET ciphertext=excluded.ciphertext, updated_at=excluded.updated_at",
            (username, token, now),
        )
    return {"draft": {**data, "updated_at": now}}


def delete(username: str) -> dict:
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute("DELETE FROM admin_drafts WHERE username=?", (username,))
    return {"draft": None}
