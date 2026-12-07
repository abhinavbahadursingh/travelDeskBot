"""The ID's page (/api/ids): each signed-in traveller keeps their own encrypted IDs;
numbers are never sent back, and nobody can see or change someone else's."""

from __future__ import annotations

import json

import pytest

from traveldesk import config
from traveldesk.storage import db
from traveldesk.web import server, user_auth
from traveldesk.web.searches import SearchStore

A, B = "UIDS0001", "UIDS0002"


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "travellers.json"
    path.write_text(
        json.dumps(
            {A: {"given_name": "Asha", "family_name": "Rao"}, B: {"given_name": "Ben", "family_name": "Lee"}}
        )
    )
    monkeypatch.setattr(config, "_travellers_file", path)
    monkeypatch.setattr(config, "TRAVELLERS", {})  # restored afterwards, so later test files see their own
    monkeypatch.setattr(config, "_travellers_mtime", None)
    monkeypatch.setattr(config, "TRAVELLERS_ERROR", None)
    monkeypatch.setattr(user_auth, "_sessions", {})
    monkeypatch.setattr(user_auth, "_failures", {})
    monkeypatch.setattr(user_auth, "_fetch_slack_names", lambda u: ())
    user_auth._names.clear()
    yield server.Api(searches=SearchStore(runner=lambda t: {"status": "no_match", "message": "none"}))
    with db._conn() as c:
        c.execute("DROP TABLE IF EXISTS user_ids")


def session(api, user):
    status, out = api.handle("POST", "/api/book/login", {"username": user, "password": "0000"})
    assert status == 200
    return {user_auth.HEADER: out["session"]}


def test_needs_sign_in_even_when_the_book_page_does_not(api):
    assert not user_auth.REQUIRED  # conftest turns the /book check off
    status, out = api.handle("GET", "/api/ids", {}, {})
    assert status == 401 and out["sign_in"]


def test_add_list_edit_delete_without_the_number_coming_back(api):
    h = session(api, A)
    status, out = api.handle(
        "POST", "/api/ids", {"type": "aadhaar", "number": "2345 6789 0123", "label": "Mine"}, h
    )
    assert status == 201
    rid = out["id"]
    _, listed = api.handle("GET", "/api/ids", {}, h)
    [card] = listed["ids"]
    assert card["hint"] == "•••• 0123" and card["label"] == "Mine" and card["type_label"] == "Aadhaar"
    assert "234567890123" not in json.dumps(listed)

    # A blank number keeps the stored one.
    assert api.handle("PUT", f"/api/ids/{rid}", {"type": "aadhaar", "number": "", "expires": ""}, h)[0] == 200
    assert api.handle("GET", "/api/ids", {}, h)[1]["ids"][0]["hint"] == "•••• 0123"

    with db._conn() as c:
        [(blob,)] = c.execute("SELECT ciphertext FROM user_ids").fetchall()
    assert b"234567890123" not in bytes(blob)  # encrypted at rest

    assert api.handle("DELETE", f"/api/ids/{rid}", {}, h)[0] == 200
    assert api.handle("GET", "/api/ids", {}, h)[1]["ids"] == []


def test_other_travellers_ids_are_invisible_and_untouchable(api):
    ha, hb = session(api, A), session(api, B)
    rid = api.handle("POST", "/api/ids", {"type": "pan", "number": "abcde1234f"}, ha)[1]["id"]
    assert api.handle("GET", "/api/ids", {}, hb)[1]["ids"] == []
    assert api.handle("PUT", f"/api/ids/{rid}", {"type": "pan", "number": "ZZZZZ9999Z"}, hb)[0] == 404
    assert api.handle("DELETE", f"/api/ids/{rid}", {}, hb)[0] == 404
    assert api.handle("GET", "/api/ids", {}, ha)[1]["ids"][0]["hint"] == "•••• 234F"


@pytest.mark.parametrize(
    "body, field",
    [
        ({"type": "aadhaar", "number": "1234 5678 9012"}, "number"),
        ({"type": "pan", "number": "1234"}, "number"),
        ({"type": "passport", "number": "Z12"}, "number"),
        ({"type": "nope", "number": "123456"}, "type"),
        ({"type": "other", "number": "1234", "country": "India"}, "country"),
        ({"type": "visa", "number": "V12345", "issued": "2030-01-01", "expires": "2029-01-01"}, "expires"),
        ({"type": "visa", "number": "V12345", "expires": "21/04/2030"}, "expires"),
    ],
)
def test_bad_details_are_refused_field_by_field(api, body, field):
    status, out = api.handle("POST", "/api/ids", body, session(api, A))
    assert status == 422 and field in out["field_errors"]


# --- uploaded copies (web/user_id_files.py) -----------------------------------------

import base64  # noqa: E402

from traveldesk.web import user_id_files  # noqa: E402

PDF = b"%PDF-1.4\n" + b"x" * 200
PNG = b"\x89PNG\r\n\x1a\n" + b"y" * 200


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


@pytest.fixture
def files_cleanup():
    yield
    with db._conn() as c:
        c.execute("DROP TABLE IF EXISTS user_id_files")


def new_id(api, h):
    return api.handle("POST", "/api/ids", {"type": "passport", "number": "Z1234567"}, h)[1]["id"]


def test_upload_list_download_delete(api, files_cleanup):
    h = session(api, A)
    rid = new_id(api, h)
    status, out = api.handle("POST", f"/api/ids/{rid}/files", {"name": "../../scan.exe", "data": b64(PDF)}, h)
    assert status == 201
    f = out["file"]
    assert f["mime"] == "application/pdf" and f["name"] == "scan.pdf" and f["size"] == len(PDF)

    [listed] = api.handle("GET", "/api/ids", {}, h)[1]["ids"]
    assert [x["id"] for x in listed["files"]] == [f["id"]] and "data" not in listed["files"][0]

    status, got = api.handle("GET", f"/api/ids/{rid}/files/{f['id']}", {}, h)
    assert status == 200 and base64.b64decode(got["data"]) == PDF

    with db._conn() as c:
        [(blob,)] = c.execute("SELECT ciphertext FROM user_id_files").fetchall()
    assert b"%PDF" not in bytes(blob)  # encrypted at rest

    assert api.handle("DELETE", f"/api/ids/{rid}/files/{f['id']}", {}, h)[0] == 200
    assert api.handle("GET", "/api/ids", {}, h)[1]["ids"][0]["files"] == []


def test_files_are_owner_only_and_go_with_the_id(api, files_cleanup):
    ha, hb = session(api, A), session(api, B)
    rid = new_id(api, ha)
    fid = api.handle("POST", f"/api/ids/{rid}/files", {"name": "p.png", "data": b64(PNG)}, ha)[1]["file"][
        "id"
    ]
    assert api.handle("GET", f"/api/ids/{rid}/files/{fid}", {}, hb)[0] == 404
    assert api.handle("DELETE", f"/api/ids/{rid}/files/{fid}", {}, hb)[0] == 404
    assert api.handle("POST", f"/api/ids/{rid}/files", {"name": "x.png", "data": b64(PNG)}, hb)[0] == 404
    assert api.handle("GET", f"/api/ids/{rid}/files/{fid}", {}, {})[0] == 401

    api.handle("DELETE", f"/api/ids/{rid}", {}, ha)
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM user_id_files").fetchone()[0] == 0


@pytest.mark.parametrize(
    "data, status",
    [
        (b64(b"MZ\x90\x00 not a document"), 415),
        ("not base64!!", 400),
        ("", 400),
    ],
)
def test_bad_uploads_are_refused(api, files_cleanup, data, status):
    h = session(api, A)
    rid = new_id(api, h)
    assert api.handle("POST", f"/api/ids/{rid}/files", {"name": "x", "data": data}, h)[0] == status


def test_size_and_count_limits(api, files_cleanup, monkeypatch):
    h = session(api, A)
    rid = new_id(api, h)
    monkeypatch.setattr(user_id_files, "MAX_FILE_BYTES", 300)
    assert (
        api.handle("POST", f"/api/ids/{rid}/files", {"name": "big.pdf", "data": b64(PDF + b"z" * 300)}, h)[0]
        == 413
    )
    monkeypatch.setattr(user_id_files, "MAX_FILES_PER_ID", 2)
    for _ in range(2):
        assert api.handle("POST", f"/api/ids/{rid}/files", {"name": "a.pdf", "data": b64(PDF)}, h)[0] == 201
    assert api.handle("POST", f"/api/ids/{rid}/files", {"name": "a.pdf", "data": b64(PDF)}, h)[0] == 409
