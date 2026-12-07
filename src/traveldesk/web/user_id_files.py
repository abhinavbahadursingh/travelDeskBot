"""Uploaded copies of a traveller's IDs (scans, photos, PDFs) on the ID's page.

  POST   /api/ids/<id>/files          {name, data: base64} → 201 {file}
  GET    /api/ids/<id>/files/<fid>    → {name, mime, size, data: base64}   (owner only)
  DELETE /api/ids/<id>/files/<fid>

Every call needs the traveller's sign-in, and only the ID's owner can upload,
download or delete its files. Files are encrypted with TRAVELDESK_DATA_KEY in
`user_id_files`. The type is decided from the file's own bytes (PDF, JPEG, PNG,
WebP), never from the name or what the browser claims.

Unlike the ID numbers (only the last 4 ever leave the server), an uploaded file
is given back in full to its owner: that is what it is uploaded for. It is
never logged and never sent to anyone else.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from datetime import datetime

from cryptography.fernet import InvalidToken

from traveldesk.storage import db
from traveldesk.web import user_auth, user_ids
from traveldesk.web.errors import BookingError

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_FILES_PER_ID = 5
MAX_BYTES_PER_USER = 50 * 1024 * 1024
# The HTTP body limit for an upload: base64 of the largest file, plus room for the name.
MAX_UPLOAD_BODY = MAX_FILE_BYTES * 4 // 3 + 4096

UPLOAD = re.compile(r"^/api/ids/([a-z0-9]{12})/files$")
_ONE = re.compile(r"^/api/ids/([a-z0-9]{12})/files/([a-z0-9]{16})$")


def routes(require=user_auth.require):
    return [
        ("POST", UPLOAD, lambda m, b, h: (201, upload(require(h), m.group(1), b))),
        ("GET", _ONE, lambda m, _b, h: (200, download(require(h), m.group(1), m.group(2)))),
        ("DELETE", _ONE, lambda m, _b, h: (200, delete(require(h), m.group(1), m.group(2)))),
    ]


def _ensure_table(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS user_id_files ("
        "id TEXT PRIMARY KEY, user TEXT NOT NULL, id_ref TEXT NOT NULL, name TEXT NOT NULL, "
        "mime TEXT NOT NULL, size INTEGER NOT NULL, ciphertext BLOB NOT NULL, created_at TEXT)"
    )
    c.execute("CREATE INDEX IF NOT EXISTS user_id_files_ref ON user_id_files (user, id_ref)")


def _sniff(raw: bytes) -> tuple[str, str] | None:
    """(mime, extension) from the file's first bytes, or None for anything else."""
    if raw.startswith(b"%PDF-"):
        return "application/pdf", "pdf"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


def _clean_name(raw, ext: str) -> str:
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]  # no folders
    name = re.sub(r"[\x00-\x1f\x7f\"<>|:*?]", "", name).strip(" .")[:100]
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return (stem or "document") + "." + ext  # the extension always matches the real type


def files_for(user: str) -> dict[str, list[dict]]:
    """id_ref → its files' details (no content), for the ID list."""
    with db._lock, db._conn() as c:
        _ensure_table(c)
        rows = c.execute(
            "SELECT id, id_ref, name, mime, size, created_at FROM user_id_files WHERE user=? ORDER BY created_at",
            (user,),
        ).fetchall()
    out: dict[str, list[dict]] = {}
    for fid, ref, name, mime, size, created in rows:
        out.setdefault(ref, []).append(
            {"id": fid, "name": name, "mime": mime, "size": size, "created_at": created}
        )
    return out


def upload(user: str, rid: str, body: dict) -> dict:
    user_ids._one(user, rid)  # 404 unless it's their ID
    try:
        raw = base64.b64decode(str(body.get("data") or ""), validate=True)
    except (binascii.Error, ValueError):
        raise BookingError(400, "That file couldn't be read. Try choosing it again.") from None
    if not raw:
        raise BookingError(400, "That file is empty.")
    if len(raw) > MAX_FILE_BYTES:
        raise BookingError(413, "That file is over 5 MB. Try a smaller scan or photo.")
    kind = _sniff(raw)
    if not kind:
        raise BookingError(415, "Upload a PDF, JPG, PNG or WebP file.")
    mime, ext = kind
    with db._lock, db._conn() as c:
        _ensure_table(c)
        count, used = c.execute(
            "SELECT COUNT(*) FILTER (WHERE id_ref=?), COALESCE(SUM(size), 0) FROM user_id_files WHERE user=?",
            (rid, user),
        ).fetchone()
    if count >= MAX_FILES_PER_ID:
        raise BookingError(409, f"An ID can have up to {MAX_FILES_PER_ID} files. Remove one first.")
    if used + len(raw) > MAX_BYTES_PER_USER:
        raise BookingError(409, "You've used all 50 MB of document space. Remove some files first.")
    blob = user_ids._fernet().encrypt(raw)
    fid = secrets.token_hex(8)
    meta = {
        "id": fid,
        "name": _clean_name(body.get("name"), ext),
        "mime": mime,
        "size": len(raw),
        "created_at": datetime.now().isoformat(timespec="seconds"),
    }
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute(
            "INSERT INTO user_id_files (id, user, id_ref, name, mime, size, ciphertext, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (fid, user, rid, meta["name"], mime, len(raw), blob, meta["created_at"]),
        )
    return {"file": meta}


def download(user: str, rid: str, fid: str) -> dict:
    f = user_ids._fernet()
    with db._lock, db._conn() as c:
        _ensure_table(c)
        row = c.execute(
            "SELECT name, mime, size, ciphertext FROM user_id_files WHERE id=? AND id_ref=? AND user=?",
            (fid, rid, user),
        ).fetchone()
    if not row:
        raise BookingError(404, "That file isn't on file.")
    try:
        raw = f.decrypt(row[3])
    except InvalidToken:
        raise BookingError(409, "That file can't be opened: it was saved with another key.") from None
    return {"name": row[0], "mime": row[1], "size": row[2], "data": base64.b64encode(raw).decode()}


def delete(user: str, rid: str, fid: str) -> dict:
    with db._lock, db._conn() as c:
        _ensure_table(c)
        gone = c.execute(
            "DELETE FROM user_id_files WHERE id=? AND id_ref=? AND user=?", (fid, rid, user)
        ).rowcount
    if not gone:
        raise BookingError(404, "That file isn't on file.")
    return {"ok": True}


def delete_all(user: str, rid: str) -> None:
    """The ID itself was removed: its files go with it."""
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute("DELETE FROM user_id_files WHERE id_ref=? AND user=?", (rid, user))
