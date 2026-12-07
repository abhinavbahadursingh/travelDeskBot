"""/api/ids: a signed-in traveller's own ID documents (the "ID's" page).

  GET    /api/ids            → {ids: [...], types: {...}}   the signed-in traveller's IDs
  POST   /api/ids            {type, number, name_on_id?, country?, issued?, expires?, note?} → 201 {id}
  PUT    /api/ids/<id>       same fields; a blank `number` keeps the stored one
  DELETE /api/ids/<id>

Every call needs the traveller's sign-in (X-User-Session), even when
WEB_LOGIN_REQUIRED is off: these are personal documents, so they are only ever
read or changed by their owner.

Each ID is one row of `user_ids`, encrypted with TRAVELDESK_DATA_KEY (the same
key as the traveller store). The full number is never sent back to the
browser, matching the rest of the web service: the page gets the last 4
characters ("•••• 4821"), and the other fields so it can show expiry.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import date, datetime

from cryptography.fernet import InvalidToken

from traveldesk.storage import db, secure_store
from traveldesk.web import user_auth
from traveldesk.web.errors import BookingError

Response = tuple[int, dict | list]

TYPES = {
    "passport": "Passport",
    "aadhaar": "Aadhaar",
    "pan": "PAN card",
    "driving_licence": "Driving licence",
    "voter_id": "Voter ID",
    "national_id": "National ID",
    "visa": "Visa",
    "frequent_flyer": "Frequent flyer",
    "other": "Other",
}
MAX_IDS = 30
_TEXT_MAX = {"name_on_id": 80, "country": 40, "note": 200, "label": 40}

_ONE = re.compile(r"^/api/ids/([a-z0-9]{12})$")
_LIST = re.compile(r"^/api/ids$")


def routes(require=user_auth.require):
    """(method, pattern, fn(match, body, headers)) — the server signs each call in."""
    return [
        ("GET", _LIST, lambda _m, _b, h: (200, list_ids(require(h)))),
        ("POST", _LIST, lambda _m, b, h: (201, add(require(h), b))),
        ("PUT", _ONE, lambda m, b, h: (200, update(require(h), m.group(1), b))),
        ("DELETE", _ONE, lambda m, _b, h: (200, remove(require(h), m.group(1)))),
    ]


# --- storage ---------------------------------------------------------------------


def _ensure_table(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS user_ids ("
        "id TEXT PRIMARY KEY, user TEXT NOT NULL, ciphertext BLOB NOT NULL, "
        "created_at TEXT, updated_at TEXT)"
    )
    c.execute("CREATE INDEX IF NOT EXISTS user_ids_user ON user_ids (user)")


def _fernet():
    try:
        return secure_store._fernet()
    except secure_store.SecureStoreUnavailable:
        raise BookingError(
            409, "IDs can't be saved: TRAVELDESK_DATA_KEY isn't set on the web service."
        ) from None


def _rows(user: str) -> list[tuple[str, dict, str, str]]:
    f = _fernet()
    with db._lock, db._conn() as c:
        _ensure_table(c)
        rows = c.execute(
            "SELECT id, ciphertext, created_at, updated_at FROM user_ids WHERE user=? ORDER BY created_at",
            (user,),
        ).fetchall()
    out = []
    for rid, blob, created, updated in rows:
        try:
            out.append((rid, json.loads(f.decrypt(blob).decode()), created, updated))
        except (InvalidToken, ValueError):
            continue  # written with another key: skip it rather than fail the page
    return out


def _one(user: str, rid: str) -> dict:
    for r, data, _c, _u in _rows(user):
        if r == rid:
            return data
    raise BookingError(404, "That ID isn't on file.")


def _write(user: str, rid: str, data: dict, created: str | None) -> None:
    blob = _fernet().encrypt(json.dumps(data).encode())
    now = datetime.now().isoformat(timespec="seconds")
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute(
            "INSERT INTO user_ids (id, user, ciphertext, created_at, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET ciphertext=excluded.ciphertext, updated_at=excluded.updated_at "
            "WHERE user_ids.user=excluded.user",
            (rid, user, blob, created or now, now),
        )


# --- checks ----------------------------------------------------------------------


def _number_error(kind: str, number: str) -> str | None:
    if kind == "aadhaar":
        return (
            None
            if re.fullmatch(r"[2-9]\d{11}", number)
            else "An Aadhaar number is 12 digits and doesn't start with 0 or 1."
        )
    if kind == "pan":
        return None if re.fullmatch(r"[A-Z]{5}\d{4}[A-Z]", number) else "A PAN looks like ABCDE1234F."
    if kind == "passport":
        return (
            None if re.fullmatch(r"[A-Z0-9]{6,9}", number) else "A passport number is 6–9 letters and digits."
        )
    if not 3 <= len(number) <= 40:
        return "Enter between 3 and 40 characters."
    return None


def _norm_number(kind: str, raw: str) -> str:
    s = str(raw or "").strip().upper()
    # Spaces and dashes are how people write these, not part of the number.
    return re.sub(r"[\s-]", "", s) if kind in ("aadhaar", "pan", "passport") else re.sub(r"\s+", " ", s)


def _day(raw, field: str, errors: dict) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        errors[field] = "Use a date like 2030-04-21."
        return ""


def _clean(body: dict, existing: dict | None) -> dict:
    errors: dict[str, str] = {}
    kind = str(body.get("type") or (existing or {}).get("type") or "")
    if kind not in TYPES:
        errors["type"] = "Choose the kind of ID."
    number = _norm_number(kind, body.get("number") or "")
    if not number and existing:
        number = existing["number"]  # blank on edit: keep what's stored (it's never sent to the page)
    if not number:
        errors["number"] = "Enter the ID number."
    elif kind in TYPES and (e := _number_error(kind, number)):
        errors["number"] = e
    out = {"type": kind, "number": number}
    for k, n in _TEXT_MAX.items():
        out[k] = re.sub(r"\s+", " ", str(body.get(k) or "")).strip()[:n]
    out["country"] = out["country"].upper()
    if out["country"] and not re.fullmatch(r"[A-Z]{2}", out["country"]):
        errors["country"] = "Use the 2-letter country code, like IN."
    out["issued"] = _day(body.get("issued"), "issued", errors)
    out["expires"] = _day(body.get("expires"), "expires", errors)
    if out["issued"] and out["expires"] and out["expires"] <= out["issued"]:
        errors["expires"] = "The expiry date is before the issue date."
    if errors:
        raise BookingError(422, "Some details need fixing.", field_errors=errors)
    return out


def _view(rid: str, data: dict, created: str, updated: str) -> dict:
    num = data.get("number", "")
    return {
        "id": rid,
        "type": data.get("type", "other"),
        "type_label": TYPES.get(data.get("type", ""), "Other"),
        "label": data.get("label", ""),
        "hint": "•••• " + num[-4:] if len(num) > 4 or (data.get("masked") and num) else "••••",
        "name_on_id": data.get("name_on_id", ""),
        "country": data.get("country", ""),
        "issued": data.get("issued", ""),
        "expires": data.get("expires", ""),
        "note": data.get("note", ""),
        "source": data.get("source", "manual"),  # "digilocker": imported, verified (web/digilocker.py)
        "verified_at": data.get("verified_at", ""),
        "created_at": created,
        "updated_at": updated,
    }


# --- API -------------------------------------------------------------------------


def list_ids(user: str) -> dict:
    from traveldesk.web import user_id_files  # it imports this module

    files = user_id_files.files_for(user)
    return {
        "ids": [{**_view(*r), "files": files.get(r[0], [])} for r in _rows(user)],
        "types": TYPES,
        "max": MAX_IDS,
    }


def add(user: str, body: dict) -> dict:
    data = _clean(body, None)
    if len(_rows(user)) >= MAX_IDS:
        raise BookingError(409, f"You can keep up to {MAX_IDS} IDs. Remove one first.")
    rid = secrets.token_hex(6)
    _write(user, rid, data, None)
    return {"id": rid}


def update(user: str, rid: str, body: dict) -> dict:
    existing = _one(user, rid)
    if existing.get("source") == "digilocker":
        # Editing would make "verified" untrue: fetch it from DigiLocker again instead.
        raise BookingError(
            409, "This ID was verified through DigiLocker and can't be edited. Fetch it again, or remove it."
        )
    data = _clean(body, existing)
    _write(user, rid, data, None)
    return {"id": rid}


def remove(user: str, rid: str) -> dict:
    _one(user, rid)  # 404 when it isn't theirs
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute("DELETE FROM user_ids WHERE id=? AND user=?", (rid, user))
    from traveldesk.web import user_id_files

    user_id_files.delete_all(user, rid)  # uploaded copies go with the ID
    return {"ok": True}
