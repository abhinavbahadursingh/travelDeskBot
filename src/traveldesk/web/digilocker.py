"""DigiLocker: link a traveller's DigiLocker and import verified IDs (the /verification page).

  GET    /api/digilocker/status      → {configured, linked, linked_at}
  POST   /api/digilocker/link        → {url}  send the browser there (DigiLocker sign-in + consent)
  GET    /api/digilocker/callback    DigiLocker sends the browser back here: 302 to the page
  DELETE /api/digilocker/link        unlink: revoke the token at DigiLocker, forget it here
  GET    /api/fetch-ids              → {ids, linked}  the DigiLocker-verified IDs on file
  POST   /api/fetch-ids              → {preview, found, missing}  read from DigiLocker NOW; stores nothing
  POST   /api/fetch-ids/save         {preview, consent: true, keep: [types]} → 201 {saved}

Every call but the callback needs the traveller's sign-in (X-User-Session). The
callback is a browser redirect from DigiLocker, so it can't carry that header:
the `state` it brings back names the traveller, and the HttpOnly cookie set by
POST /link must come back with it, so only the browser that started a link can
finish it (nobody can link their own DigiLocker into someone else's account).

The OAuth flow is DigiLocker's authorization code flow with PKCE (S256), spoken
directly over HTTPS: no third-party SDK. The access token is kept encrypted with
TRAVELDESK_DATA_KEY in `digilocker_links`.

What is kept, and what isn't:
* Fetching shows a preview: name, the last 4 characters of the number, issue
  date and the photo. Nothing is written. The preview lives in memory for
  PREVIEW_SECONDS and is dropped once saved.
* Only an explicit save with `consent: true` stores IDs, and only the types the
  traveller ticked, in the existing encrypted ID store (web/user_ids.py) with
  source "digilocker". Stored: type, name on the ID, the last 4 characters of
  the number, issue date, when it was verified. Never stored: the full number
  (the Aadhaar Act bars keeping full Aadhaar numbers without UIDAI approval),
  the photo, the document itself.
* Nothing here logs tokens, numbers, names or photos.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime
from http.cookies import SimpleCookie
from urllib.parse import quote, urlencode

import httpx
from cryptography.fernet import InvalidToken

from traveldesk.storage import db
from traveldesk.web import user_auth, user_ids
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.web.digilocker")

Response = tuple  # (status, payload) or (status, payload, headers)

DEFAULT_BASE_URL = "https://digilocker.meripehchaan.gov.in/public/oauth2"
LINK_SECONDS = 600  # time to finish signing in at DigiLocker
PREVIEW_SECONDS = 600  # time to tick what to keep and save
COOKIE = "wayvik_dl_link"
MAX_PHOTO_BYTES = 300 * 1024
_MAX_PENDING = 1000

# Our ID type → DigiLocker document type codes for the same document.
DOC_TYPES = {
    "aadhaar": ("ADHAR",),
    "pan": ("PANCR",),
    "driving_licence": ("DRVLC",),
}
WANTED = tuple(DOC_TYPES)

_pending: dict[str, dict] = {}  # state → {user, verifier, nonce, expires}
_previews: dict[str, dict] = {}  # preview id → {user, items, expires}
_mem_lock = threading.Lock()


# --- settings --------------------------------------------------------------------


def _setting(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def settings() -> dict:
    return {
        "client_id": _setting("DIGILOCKER_CLIENT_ID"),
        "client_secret": _setting("DIGILOCKER_CLIENT_SECRET"),
        "redirect_uri": _setting("DIGILOCKER_REDIRECT_URI"),
        "base_url": _setting("DIGILOCKER_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
        "return_url": _setting("DIGILOCKER_RETURN_URL", "/verification"),
    }


def is_configured() -> bool:
    s = settings()
    return bool(s["client_id"] and s["client_secret"] and s["redirect_uri"])


def _require_configured() -> dict:
    if not is_configured():
        raise BookingError(
            503,
            "DigiLocker isn't set up on the web service (DIGILOCKER_CLIENT_ID, "
            "DIGILOCKER_CLIENT_SECRET, DIGILOCKER_REDIRECT_URI).",
        )
    return settings()


def _http() -> httpx.Client:
    return httpx.Client(timeout=15.0)


# --- routes ----------------------------------------------------------------------


def handles(path: str) -> bool:
    return (
        path.startswith("/api/digilocker/") or path == "/api/fetch-ids" or path.startswith("/api/fetch-ids/")
    )


def handle(method: str, path: str, body: dict, headers) -> Response:
    """Everything under /api/digilocker/ and /api/fetch-ids."""
    try:
        if method == "GET" and path == "/api/digilocker/callback":
            return callback(body, headers)
        user = user_auth.require(headers)  # personal documents: always signed in
        if method == "GET" and path == "/api/digilocker/status":
            return 200, status(user)
        if method == "POST" and path == "/api/digilocker/link":
            return start_link(user)
        if method == "DELETE" and path == "/api/digilocker/link":
            return 200, unlink(user)
        if method == "GET" and path == "/api/fetch-ids":
            return 200, stored_ids(user)
        if method == "POST" and path == "/api/fetch-ids":
            return 200, fetch_preview(user)
        if method == "POST" and path == "/api/fetch-ids/save":
            return 201, save(user, body)
    except BookingError as e:
        return e.status, {"error": e.message, **e.extra}
    return 404, {"error": "Not found"}


# --- token storage ---------------------------------------------------------------


def _ensure_table(c) -> None:
    c.execute(
        "CREATE TABLE IF NOT EXISTS digilocker_links ("
        "user TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, linked_at TEXT, updated_at TEXT)"
    )


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _save_token(user: str, token: dict, linked_at: str | None = None) -> None:
    blob = user_ids._fernet().encrypt(json.dumps(token).encode())
    now = _now()
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute(
            "INSERT INTO digilocker_links (user, ciphertext, linked_at, updated_at) VALUES (?,?,?,?) "
            "ON CONFLICT(user) DO UPDATE SET ciphertext=excluded.ciphertext, updated_at=excluded.updated_at",
            (user, blob, linked_at or now, now),
        )


def _load_token(user: str) -> tuple[dict, str] | None:
    f = user_ids._fernet()
    with db._lock, db._conn() as c:
        _ensure_table(c)
        row = c.execute("SELECT ciphertext, linked_at FROM digilocker_links WHERE user=?", (user,)).fetchone()
    if not row:
        return None
    try:
        return json.loads(f.decrypt(row[0]).decode()), row[1]
    except (InvalidToken, ValueError):
        log.warning("DigiLocker link for %s could not be decrypted (key changed?)", user)
        return None


def _forget_token(user: str) -> None:
    with db._lock, db._conn() as c:
        _ensure_table(c)
        c.execute("DELETE FROM digilocker_links WHERE user=?", (user,))


def _token_fields(resp: dict) -> dict:
    """Only what's needed to call DigiLocker again. Name, DOB and gender in the token
    response are left out: nothing here needs them."""
    if not resp.get("access_token"):
        raise BookingError(502, "DigiLocker didn't return an access token. Try linking again.")
    try:
        ttl = int(resp.get("expires_in") or 3600)
    except (TypeError, ValueError):
        ttl = 3600
    return {
        "access_token": str(resp["access_token"]),
        "refresh_token": str(resp.get("refresh_token") or ""),
        "expires_at": time.time() + ttl - 30,
    }


# --- linking ---------------------------------------------------------------------


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _prune(now: float) -> None:
    for store in (_pending, _previews):
        for k in [k for k, v in store.items() if v["expires"] < now]:
            store.pop(k, None)


def status(user: str) -> dict:
    linked = None
    if is_configured():
        linked = _load_token(user)
    return {"configured": is_configured(), "linked": bool(linked), "linked_at": linked[1] if linked else None}


def start_link(user: str) -> Response:
    s = _require_configured()
    user_ids._fernet()  # fail now, not after the traveller has signed in at DigiLocker
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    verifier, challenge = _pkce()
    now = time.time()
    with _mem_lock:
        _prune(now)
        if len(_pending) >= _MAX_PENDING:
            raise BookingError(429, "Too many DigiLocker sign-ins in progress. Try again in a few minutes.")
        _pending[state] = {"user": user, "verifier": verifier, "nonce": nonce, "expires": now + LINK_SECONDS}
    url = (
        s["base_url"]
        + "/1/authorize?"
        + urlencode(
            {
                "response_type": "code",
                "client_id": s["client_id"],
                "redirect_uri": s["redirect_uri"],
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
    )
    secure = "; Secure" if s["redirect_uri"].startswith("https://") else ""
    cookie = (
        f"{COOKIE}={nonce}; Path=/api/digilocker/; Max-Age={LINK_SECONDS}; HttpOnly; SameSite=Lax{secure}"
    )
    log.info("DigiLocker link started for %s", user)
    return 200, {"url": url}, {"Set-Cookie": cookie}


def _cookie(headers, name: str) -> str:
    raw = str((headers or {}).get("Cookie") or "")
    try:
        jar = SimpleCookie(raw)
    except Exception:  # noqa: BLE001 — a malformed cookie header is just "no cookie"
        return ""
    return jar[name].value if name in jar else ""


def _back(outcome: str) -> Response:
    """302 back to the /verification page, clearing the link cookie."""
    target = settings()["return_url"]
    sep = "&" if "?" in target else "?"
    return (
        302,
        {},
        {
            "Location": f"{target}{sep}digilocker={quote(outcome)}",
            "Set-Cookie": f"{COOKIE}=; Path=/api/digilocker/; Max-Age=0; HttpOnly; SameSite=Lax",
        },
    )


def callback(query: dict, headers) -> Response:
    state = str(query.get("state") or "")
    with _mem_lock:
        _prune(time.time())
        pending = _pending.pop(state, None) if state else None  # single use, either way
    if not pending:
        return _back("expired")
    if not secrets.compare_digest(_cookie(headers, COOKIE), pending["nonce"]):
        log.warning(
            "DigiLocker callback for %s came back without its browser cookie: refused", pending["user"]
        )
        return _back("failed")
    if query.get("error") or not query.get("code"):
        return _back("cancelled")  # the traveller said no at DigiLocker
    s = settings()
    try:
        with _http() as h:
            r = h.post(
                s["base_url"] + "/1/token",
                data={
                    "grant_type": "authorization_code",
                    "code": str(query["code"]),
                    "client_id": s["client_id"],
                    "client_secret": s["client_secret"],
                    "redirect_uri": s["redirect_uri"],
                    "code_verifier": pending["verifier"],
                },
            )
        r.raise_for_status()
        token = _token_fields(r.json())
        _save_token(pending["user"], token)
    except (httpx.HTTPError, ValueError, BookingError) as e:
        log.warning("DigiLocker token exchange failed for %s: %s", pending["user"], type(e).__name__)
        return _back("failed")
    log.info("DigiLocker linked for %s", pending["user"])
    return _back("linked")


def unlink(user: str) -> dict:
    s = settings()
    held = _load_token(user)
    if held and is_configured():
        try:
            with _http() as h:
                h.post(
                    s["base_url"] + "/1/revoke",
                    data={"token": held[0]["access_token"], "token_type_hint": "access_token"},
                    headers={"Authorization": "Bearer " + held[0]["access_token"]},
                )
        except httpx.HTTPError as e:  # forget it here anyway
            log.warning("DigiLocker revoke failed for %s: %s", user, type(e).__name__)
    _forget_token(user)
    with _mem_lock:
        for k in [k for k, v in _previews.items() if v["user"] == user]:
            _previews.pop(k, None)
    log.info("DigiLocker unlinked for %s", user)
    return {"ok": True}


def _access_token(user: str, h: httpx.Client) -> str:
    held = _load_token(user)
    if not held:
        raise BookingError(409, "Link your DigiLocker first.", link=True)
    token, linked_at = held
    if token["expires_at"] > time.time():
        return token["access_token"]
    if not token.get("refresh_token"):
        _forget_token(user)
        raise BookingError(409, "Your DigiLocker link has expired. Link it again.", link=True)
    s = settings()
    try:
        r = h.post(
            s["base_url"] + "/1/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
                "client_id": s["client_id"],
                "client_secret": s["client_secret"],
            },
        )
        r.raise_for_status()
        fresh = _token_fields(r.json())
    except (httpx.HTTPError, ValueError, BookingError):
        _forget_token(user)
        raise BookingError(409, "Your DigiLocker link has expired. Link it again.", link=True) from None
    fresh["refresh_token"] = fresh["refresh_token"] or token["refresh_token"]
    _save_token(user, fresh, linked_at)
    return fresh["access_token"]


# --- reading documents -----------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_xml(text: str) -> ET.Element:
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise ValueError("DTDs are not accepted")  # no entity tricks in documents from outside
    return ET.fromstring(text)


def _attr(root: ET.Element, tags: tuple[str, ...], names: tuple[str, ...]) -> str:
    for el in root.iter():
        if _local(el.tag) in tags:
            for n in names:
                if el.get(n):
                    return el.get(n).strip()
    return ""


def _issue_day(raw: str) -> str:
    raw = (raw or "").strip()
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d%m%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError:
        return ""


def _photo(root: ET.Element) -> str | None:
    """The holder's photo as a data URL for the preview only (never stored)."""
    for el in root.iter():
        if _local(el.tag) in ("Photo", "Pht") and (el.text or "").strip():
            try:
                raw = base64.b64decode(re.sub(r"\s+", "", el.text), validate=True)
            except (ValueError, base64.binascii.Error):
                return None
            if len(raw) > MAX_PHOTO_BYTES:
                return None
            if raw.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif raw.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            else:
                return None
            return f"data:{mime};base64," + base64.b64encode(raw).decode()
    return None


def _last4(number: str) -> str:
    """Last 4 letters/digits; masked Aadhaar ("xxxxxxxx1234") gives "1234"."""
    clean = re.sub(r"[^A-Za-z0-9]", "", number or "").upper()
    return clean[-4:] if len(clean) >= 4 else ""


def read_document(kind: str, xml_text: str) -> dict | None:
    """Our ID type + DigiLocker's certificate XML → preview item, or None if unreadable."""
    try:
        root = _parse_xml(xml_text)
    except (ET.ParseError, ValueError):
        return None
    if kind == "aadhaar":
        number = _attr(root, ("UidData", "Certificate"), ("uid", "number"))
        name = _attr(root, ("Poi", "Person"), ("name",))
        issued = _attr(root, ("Certificate", "KycRes"), ("issueDate", "ts"))
    else:
        number = _attr(root, ("Certificate", "Document", "DocDetails"), ("number", "DLNumber", "panNumber"))
        name = _attr(root, ("Person",), ("name",))
        issued = _attr(root, ("Certificate", "Document"), ("issueDate", "issuedAt", "IssueDate"))
    last4 = _last4(number)
    if not last4:
        return None
    return {
        "type": kind,
        "type_label": user_ids.TYPES[kind],
        "name_on_id": re.sub(r"\s+", " ", name)[:80],
        "last4": last4,
        "issued": _issue_day(issued),
        "photo": _photo(root),
    }


def _issued_docs(h: httpx.Client, s: dict, token: str) -> list[dict]:
    r = h.get(s["base_url"] + "/2/files/issued", headers={"Authorization": "Bearer " + token})
    if r.status_code == 401:
        raise BookingError(409, "DigiLocker no longer accepts this link. Link it again.", link=True)
    r.raise_for_status()
    items = (r.json() or {}).get("items") or []
    return [i for i in items if isinstance(i, dict)]


def _xml(h: httpx.Client, s: dict, token: str, what: str) -> str:
    r = h.get(s["base_url"] + "/3/xml/" + what, headers={"Authorization": "Bearer " + token})
    r.raise_for_status()
    return r.text


def fetch_preview(user: str) -> dict:
    """Read Aadhaar, PAN and driving licence from DigiLocker now. Stores nothing."""
    s = _require_configured()
    found: list[dict] = []
    try:
        with _http() as h:
            token = _access_token(user, h)
            docs = _issued_docs(h, s, token)
            for kind, codes in DOC_TYPES.items():
                doc = next((d for d in docs if str(d.get("doctype") or "").upper() in codes), None)
                if kind == "aadhaar" and doc:
                    text = _xml(h, s, token, "eaadhaar")  # Aadhaar comes from its own e-Aadhaar endpoint
                elif doc and doc.get("uri"):
                    text = _xml(h, s, token, quote(str(doc["uri"]), safe=""))
                else:
                    continue
                if item := read_document(kind, text):
                    found.append(item)
    except httpx.HTTPError as e:
        log.warning("DigiLocker fetch failed for %s: %s", user, type(e).__name__)
        raise BookingError(502, "DigiLocker didn't answer. Try again in a minute.") from None
    preview = secrets.token_urlsafe(18)
    now = time.time()
    with _mem_lock:
        _prune(now)
        for k in [k for k, v in _previews.items() if v["user"] == user]:
            _previews.pop(k, None)  # one open preview per traveller
        _previews[preview] = {"user": user, "items": found, "expires": now + PREVIEW_SECONDS}
    got = {i["type"] for i in found}
    return {
        "preview": preview,
        "expires_in": PREVIEW_SECONDS,
        "found": [{**i, "hint": "•••• " + i["last4"]} for i in found],
        "missing": [{"type": k, "type_label": user_ids.TYPES[k]} for k in WANTED if k not in got],
    }


# --- saving (explicit consent only) ----------------------------------------------


def save(user: str, body: dict) -> dict:
    if body.get("consent") is not True:
        raise BookingError(
            400,
            "Tick the box to agree before saving: nothing is stored without your permission.",
            consent=True,
        )
    keep = body.get("keep")
    if not isinstance(keep, list) or not keep or not all(k in DOC_TYPES for k in keep):
        raise BookingError(400, "Choose which IDs to save.")
    with _mem_lock:
        _prune(time.time())
        held = _previews.get(str(body.get("preview") or ""))
        if not held or held["user"] != user:
            raise BookingError(410, "That DigiLocker preview has expired. Fetch your IDs again.")
        _previews.pop(str(body["preview"]), None)
    items = {i["type"]: i for i in held["items"] if i["type"] in keep}
    if not items:
        raise BookingError(400, "None of the chosen IDs were found in DigiLocker.")
    existing = {
        data.get("type"): rid
        for rid, data, _c, _u in user_ids._rows(user)
        if data.get("source") == "digilocker"
    }
    verified_at = _now()
    saved = []
    for kind, item in items.items():
        rid = existing.get(kind) or secrets.token_hex(6)  # one verified record per type: refresh it
        data = {
            "type": kind,
            "number": item["last4"],  # the last 4 only, never the full number
            "masked": True,
            "name_on_id": item["name_on_id"],
            "country": "IN",
            "issued": item["issued"],
            "expires": "",
            "label": "",
            "note": "",
            "source": "digilocker",
            "verified_at": verified_at,
        }
        user_ids._write(user, rid, data, None)
        saved.append({"id": rid, "type": kind})
    log.info("DigiLocker IDs saved for %s with consent: %s", user, ", ".join(sorted(items)))
    return {"saved": saved}


def stored_ids(user: str) -> dict:
    ids = [user_ids._view(*r) for r in user_ids._rows(user) if r[1].get("source") == "digilocker"]
    linked = bool(_load_token(user)) if is_configured() else False
    return {"ids": ids, "linked": linked, "configured": is_configured()}
