"""DigiLocker on the /verification page, end to end over HTTP: the real web service on
a local port talks to a fake DigiLocker on another (no network).

What must hold:
* linking is OAuth + PKCE, and only the browser that started it can finish it;
* fetching shows a preview and stores nothing;
* only an explicit `consent: true` save stores IDs, only the ticked types, and
  only the last 4 characters of the number (never the full number or the photo);
* nobody sees, saves or edits someone else's IDs.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest

from traveldesk import config
from traveldesk.storage import db
from traveldesk.web import digilocker, server, user_auth, user_ids
from traveldesk.web.searches import SearchStore

A, B = "UDGL0001", "UDGL0002"
AADHAAR, PAN, DL = "234567891234", "ABCDE1234F", "MH0120190012345"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PHOTO = base64.b64encode(JPEG).decode()

EAADHAAR_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<Certificate issueDate="12-03-2021"><CertificateData><KycRes>
<UidData uid="xxxxxxxx{AADHAAR[-4:]}"><Poi name="Asha Rao" dob="01-01-1990"/><Pht>{PHOTO}</Pht></UidData>
</KycRes></CertificateData></Certificate>"""
PAN_XML = f"""<Certificate name="PAN Verification Record" type="PANCR" number="{PAN}" issueDate="05-06-2015">
<IssuedTo><Person name="Asha Rao" dob="01-01-1990"/></IssuedTo></Certificate>"""
DL_XML = f"""<Certificate type="DRVLC" number="{DL}" issueDate="2019-08-20">
<IssuedTo><Person name="ASHA RAO"><Photo format="jpg">{PHOTO}</Photo></Person></IssuedTo></Certificate>"""


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class FakeDigiLocker:
    """Just enough of DigiLocker's partner OAuth API for the flow."""

    def __init__(self):
        self.challenges: dict[str, str] = {}  # code → the PKCE challenge it was issued for
        self.revoked: list[str] = []
        self.token_calls: list[dict] = []
        self.fail_refresh = False
        self.n = 0
        self.issued = [
            {"name": "Aadhaar Card", "doctype": "ADHAR", "uri": "in.gov.uidai-ADHAR-1"},
            {"name": "PAN Verification Record", "doctype": "PANCR", "uri": "in.gov.pan-PANCR-ABCDE"},
            {"name": "Driving Licence", "doctype": "DRVLC", "uri": "in.gov.transport-DRVLC-MH01"},
        ]
        self.docs = {
            "eaadhaar": EAADHAAR_XML,
            "in.gov.pan-PANCR-ABCDE": PAN_XML,
            "in.gov.transport-DRVLC-MH01": DL_XML,
        }
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _out(self, status, body, ctype="application/json"):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _bearer_ok(self):
                tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
                return tok.startswith("at-") and tok not in fake.revoked

            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
                form = {k: v[0] for k, v in parse_qs(raw).items()}
                if self.path == "/oauth2/1/token":
                    fake.token_calls.append(form)
                    if form["grant_type"] == "authorization_code":
                        want = fake.challenges.pop(form.get("code"), None)
                        ok = (
                            want
                            and _s256(form["code_verifier"]) == want
                            and form["client_secret"] == "secret"
                        )
                        if not ok:
                            return self._out(400, {"error": "invalid_grant"})
                    elif fake.fail_refresh or form.get("refresh_token") != "rt-1":
                        return self._out(400, {"error": "invalid_grant"})
                    fake.n += 1
                    return self._out(
                        200,
                        {
                            "access_token": f"at-{fake.n}",
                            "refresh_token": "rt-1",
                            "expires_in": 3600,
                            "name": "Asha Rao",
                            "dob": "01011990",
                            "eaadhaar": "Y",
                        },
                    )
                if self.path == "/oauth2/1/revoke":
                    fake.revoked.append(form["token"])
                    return self._out(200, {})
                self._out(404, {})

            def do_GET(self):  # noqa: N802
                if not self._bearer_ok():
                    return self._out(401, {"error": "invalid_token"})
                if self.path == "/oauth2/2/files/issued":
                    return self._out(200, {"items": fake.issued})
                if self.path.startswith("/oauth2/3/xml/"):
                    key = unquote(self.path.removeprefix("/oauth2/3/xml/"))
                    if key in fake.docs:
                        return self._out(200, fake.docs[key], "application/xml")
                self._out(404, {})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}/oauth2"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def consent(self, authorize_url: str) -> str:
        """The traveller signs in at DigiLocker and allows access: a code for that request."""
        q = {k: v[0] for k, v in parse_qs(urlparse(authorize_url).query).items()}
        assert q["code_challenge_method"] == "S256" and q["client_id"] == "cid"
        assert q["response_type"] == "code" and q["redirect_uri"].endswith("/api/digilocker/callback")
        code = f"code-{len(self.challenges) + 1}-{q['state'][:6]}"
        self.challenges[code] = q["code_challenge"]
        return code


@pytest.fixture
def env(tmp_path, monkeypatch):
    path = tmp_path / "travellers.json"
    path.write_text(
        json.dumps(
            {A: {"given_name": "Asha", "family_name": "Rao"}, B: {"given_name": "Ben", "family_name": "Lee"}}
        )
    )
    monkeypatch.setattr(config, "_travellers_file", path)
    monkeypatch.setattr(config, "TRAVELLERS", {})
    monkeypatch.setattr(config, "_travellers_mtime", None)
    monkeypatch.setattr(config, "TRAVELLERS_ERROR", None)
    monkeypatch.setattr(user_auth, "_sessions", {})
    monkeypatch.setattr(user_auth, "_failures", {})
    monkeypatch.setattr(user_auth, "_fetch_slack_names", lambda u: ())
    monkeypatch.setattr(digilocker, "_pending", {})
    monkeypatch.setattr(digilocker, "_previews", {})
    user_auth._names.clear()

    fake = FakeDigiLocker()
    api = server.Api(searches=SearchStore(runner=lambda t: {"status": "no_match", "message": "none"}))
    web = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(api))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{web.server_port}"
    monkeypatch.setenv("DIGILOCKER_CLIENT_ID", "cid")
    monkeypatch.setenv("DIGILOCKER_CLIENT_SECRET", "secret")
    monkeypatch.setenv("DIGILOCKER_REDIRECT_URI", base + "/api/digilocker/callback")
    monkeypatch.setenv("DIGILOCKER_BASE_URL", fake.base)
    monkeypatch.setenv("DIGILOCKER_RETURN_URL", "/verification")
    yield fake, base
    web.shutdown()
    fake.httpd.shutdown()
    with db._conn() as c:
        c.execute("DROP TABLE IF EXISTS user_ids")
        c.execute("DROP TABLE IF EXISTS digilocker_links")


def browser(base: str, user: str) -> httpx.Client:
    """A signed-in browser: keeps cookies, doesn't follow redirects."""
    b = httpx.Client(base_url=base, follow_redirects=False, timeout=10)
    r = b.post("/api/book/login", json={"username": user, "password": "0000"})
    assert r.status_code == 200
    b.headers[user_auth.HEADER] = r.json()["session"]
    return b


def _state(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


def link(fake, b) -> httpx.Response:
    r = b.post("/api/digilocker/link")
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    return b.get("/api/digilocker/callback", params={"code": fake.consent(url), "state": _state(url)})


def save(b, preview: str, keep: list[str], **extra) -> httpx.Response:
    return b.post("/api/fetch-ids/save", json={"preview": preview, "keep": keep, **extra})


def stored_plaintext() -> str:
    """Everything in the ID store, decrypted, as one string."""
    f = user_ids._fernet()
    with db._conn() as c:
        user_ids._ensure_table(c)
        rows = c.execute("SELECT ciphertext FROM user_ids").fetchall()
    return " ".join(f.decrypt(r[0]).decode() for r in rows)


def test_link_fetch_preview_then_save_only_with_consent(env, caplog):
    fake, base = env
    caplog.set_level(logging.INFO)
    b = browser(base, A)
    assert b.get("/api/digilocker/status").json() == {"configured": True, "linked": False, "linked_at": None}

    r = link(fake, b)
    assert r.status_code == 302 and r.headers["location"] == "/verification?digilocker=linked"
    assert "Max-Age=0" in r.headers["set-cookie"]  # the one-time link cookie is cleared
    assert b.get("/api/digilocker/status").json()["linked"] is True
    with db._conn() as c:
        [(blob,)] = c.execute("SELECT ciphertext FROM digilocker_links").fetchall()
    assert b"at-1" not in bytes(blob) and b"rt-1" not in bytes(blob)  # tokens encrypted at rest
    assert "code-" not in caplog.text  # the authorization code isn't logged

    assert b.get("/api/fetch-ids").json()["ids"] == []

    # Fetch: a preview with photos and the last 4 only. Nothing stored.
    prev = b.post("/api/fetch-ids").json()
    by_type = {i["type"]: i for i in prev["found"]}
    assert set(by_type) == {"aadhaar", "pan", "driving_licence"} and prev["missing"] == []
    assert by_type["aadhaar"]["hint"] == "•••• 1234" and by_type["aadhaar"]["name_on_id"] == "Asha Rao"
    assert by_type["aadhaar"]["issued"] == "2021-03-12" and by_type["pan"]["issued"] == "2015-06-05"
    assert by_type["driving_licence"]["issued"] == "2019-08-20"
    assert by_type["driving_licence"]["photo"].startswith("data:image/jpeg;base64,")
    assert by_type["pan"]["photo"] is None
    assert PAN not in json.dumps(prev) and DL not in json.dumps(prev)
    assert stored_plaintext() == ""

    # No save without an explicit `consent: true`.
    for consent in ({}, {"consent": False}, {"consent": "true"}, {"consent": 1}):
        r = save(b, prev["preview"], ["aadhaar", "pan"], **consent)
        assert r.status_code == 400 and r.json()["consent"] is True
    assert stored_plaintext() == ""

    r = save(b, prev["preview"], ["aadhaar", "pan"], consent=True)
    assert r.status_code == 201 and {s["type"] for s in r.json()["saved"]} == {"aadhaar", "pan"}

    ids = b.get("/api/fetch-ids").json()["ids"]
    assert {i["type"]: i["hint"] for i in ids} == {"aadhaar": "•••• 1234", "pan": "•••• 234F"}
    assert all(i["source"] == "digilocker" and i["verified_at"] for i in ids)
    kept = stored_plaintext()
    assert PAN not in kept and AADHAAR not in kept and DL not in kept  # last 4 only
    assert PHOTO not in kept and "photo" not in kept  # photos are never stored
    assert "driving_licence" not in kept  # not ticked, not kept

    # The preview is spent; a fresh fetch + save refreshes the record instead of adding one.
    assert save(b, prev["preview"], ["pan"], consent=True).status_code == 410
    prev2 = b.post("/api/fetch-ids").json()
    assert save(b, prev2["preview"], ["pan"], consent=True).status_code == 201
    assert len(b.get("/api/fetch-ids").json()["ids"]) == 2


def test_callback_without_the_starting_browsers_cookie_is_refused(env):
    fake, base = env
    victim = browser(base, A)
    url = victim.post("/api/digilocker/link").json()["url"]
    code, state = fake.consent(url), _state(url)
    other = httpx.Client(base_url=base, follow_redirects=False)  # a different browser: no cookie
    r = other.get("/api/digilocker/callback", params={"code": code, "state": state})
    assert r.headers["location"].endswith("digilocker=failed")
    assert fake.token_calls == []  # the code was never even exchanged
    # The state is spent: it can't be replayed, even from the right browser.
    r = victim.get("/api/digilocker/callback", params={"code": code, "state": state})
    assert r.headers["location"].endswith("digilocker=expired")
    assert victim.get("/api/digilocker/status").json()["linked"] is False


def test_unknown_state_and_cancel_at_digilocker_store_nothing(env):
    _fake, base = env
    b = browser(base, A)
    r = b.get("/api/digilocker/callback", params={"code": "x", "state": "made-up"})
    assert r.headers["location"].endswith("digilocker=expired")
    url = b.post("/api/digilocker/link").json()["url"]
    r = b.get("/api/digilocker/callback", params={"error": "access_denied", "state": _state(url)})
    assert r.headers["location"].endswith("digilocker=cancelled")
    assert b.get("/api/digilocker/status").json()["linked"] is False
    r = b.post("/api/fetch-ids")
    assert r.status_code == 409 and r.json()["link"] is True


def test_wrong_pkce_verifier_fails_the_link(env):
    fake, base = env
    b = browser(base, A)
    url = b.post("/api/digilocker/link").json()["url"]
    code, state = fake.consent(url), _state(url)
    digilocker._pending[state]["verifier"] = "not-the-one"
    r = b.get("/api/digilocker/callback", params={"code": code, "state": state})
    assert r.headers["location"].endswith("digilocker=failed")
    assert b.get("/api/digilocker/status").json()["linked"] is False


def test_every_endpoint_needs_sign_in(env):
    _fake, base = env
    anon = httpx.Client(base_url=base, follow_redirects=False)
    calls = [
        ("GET", "/api/digilocker/status"),
        ("POST", "/api/digilocker/link"),
        ("DELETE", "/api/digilocker/link"),
        ("GET", "/api/fetch-ids"),
        ("POST", "/api/fetch-ids"),
        ("POST", "/api/fetch-ids/save"),
    ]
    for method, path in calls:
        r = anon.request(method, path, json={} if method == "POST" else None)
        assert r.status_code == 401 and r.json()["sign_in"], path


def test_another_traveller_cannot_use_a_preview_or_see_the_ids(env):
    fake, base = env
    a, b = browser(base, A), browser(base, B)
    link(fake, a)
    prev = a.post("/api/fetch-ids").json()["preview"]
    assert save(b, prev, ["pan"], consent=True).status_code == 410
    assert save(a, prev, ["pan"], consent=True).status_code == 201
    assert b.get("/api/fetch-ids").json()["ids"] == []
    assert b.get("/api/ids").json()["ids"] == []
    assert b.post("/api/fetch-ids").status_code == 409  # B never linked


def test_verified_ids_cannot_be_edited_but_can_be_removed(env):
    fake, base = env
    a = browser(base, A)
    link(fake, a)
    prev = a.post("/api/fetch-ids").json()["preview"]
    [saved] = save(a, prev, ["pan"], consent=True).json()["saved"]
    assert a.put(f"/api/ids/{saved['id']}", json={"type": "pan", "number": "ZZZZZ9999Z"}).status_code == 409
    [card] = a.get("/api/ids").json()["ids"]  # also on the ID's page, marked as verified
    assert card["source"] == "digilocker" and card["hint"] == "•••• 234F"
    assert a.delete(f"/api/ids/{saved['id']}").status_code == 200
    assert a.get("/api/fetch-ids").json()["ids"] == []


def test_expired_token_is_refreshed_then_unlink_revokes(env):
    fake, base = env
    a = browser(base, A)
    link(fake, a)
    token, linked_at = digilocker._load_token(A)
    digilocker._save_token(A, {**token, "expires_at": 0}, linked_at)
    assert a.post("/api/fetch-ids").status_code == 200
    assert fake.token_calls[-1]["grant_type"] == "refresh_token"
    assert digilocker._load_token(A)[0]["access_token"] == "at-2"

    assert a.delete("/api/digilocker/link").status_code == 200
    assert fake.revoked == ["at-2"]
    assert a.get("/api/digilocker/status").json()["linked"] is False
    r = a.post("/api/fetch-ids")
    assert r.status_code == 409 and r.json()["link"] is True


def test_failed_refresh_asks_to_link_again(env):
    fake, base = env
    a = browser(base, A)
    link(fake, a)
    token, linked_at = digilocker._load_token(A)
    digilocker._save_token(A, {**token, "expires_at": 0}, linked_at)
    fake.fail_refresh = True
    r = a.post("/api/fetch-ids")
    assert r.status_code == 409 and r.json()["link"] is True
    assert a.get("/api/digilocker/status").json()["linked"] is False


def test_documents_not_in_digilocker_are_listed_as_missing(env):
    fake, base = env
    fake.issued = [d for d in fake.issued if d["doctype"] == "PANCR"]
    a = browser(base, A)
    link(fake, a)
    prev = a.post("/api/fetch-ids").json()
    assert [i["type"] for i in prev["found"]] == ["pan"]
    assert {m["type"] for m in prev["missing"]} == {"aadhaar", "driving_licence"}
    r = save(a, prev["preview"], ["aadhaar"], consent=True)
    assert r.status_code == 400 and stored_plaintext() == ""


def test_not_configured_says_so(env, monkeypatch):
    _fake, base = env
    monkeypatch.delenv("DIGILOCKER_CLIENT_SECRET")
    a = browser(base, A)
    assert a.get("/api/digilocker/status").json()["configured"] is False
    assert a.post("/api/digilocker/link").status_code == 503


def test_documents_with_a_dtd_are_not_read():
    evil = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
        '<Certificate number="&e;"/>'
    )
    assert digilocker.read_document("pan", evil) is None
    assert digilocker.read_document("pan", "<Certificate number='ABCDE1234F'/>")["last4"] == "234F"
