"""Admin panel API: travellers add / edit / remove, token gate, no sensitive values out."""

from __future__ import annotations

import json
import os
import stat

import pytest

from traveldesk import config
from traveldesk.storage import db, secure_store
from traveldesk.web import admin_auth, server


@pytest.fixture
def api(tmp_path, monkeypatch):
    f = tmp_path / "travellers.json"
    f.write_text(
        json.dumps(
            {
                "_comment": "kept",
                "UADM0001": {"given_name": "Asha", "family_name": "Rao", "email": "asha@example.com"},
            }
        )
    )
    monkeypatch.setattr(config, "_travellers_file", f)
    monkeypatch.setattr(config, "TRAVELLERS", {})
    monkeypatch.setattr(config, "_travellers_mtime", None)
    a = server.Api()
    status, body = a.handle("POST", "/api/admin/login", {"username": "admin", "password": "admin"})
    assert status == 200
    H.clear()
    H["X-Admin-Session"] = body["session"]
    yield a
    for u in ("UADM0001", "UADM0002"):
        secure_store.delete(u)
    with db._conn() as c:
        c.execute("DROP TABLE IF EXISTS admin_drafts")


H: dict = {}


def test_login_required(api):
    assert api.handle("GET", "/api/admin/travellers", {}, {})[0] == 401
    assert api.handle("GET", "/api/admin/travellers", {}, {"X-Admin-Session": "nope"})[0] == 401
    assert api.handle("GET", "/api/admin/travellers", {}, H)[0] == 200
    assert api.handle("POST", "/api/admin/logout", {}, H)[0] == 200
    assert api.handle("GET", "/api/admin/travellers", {}, H)[0] == 401


def test_wrong_password_and_lockout(api, monkeypatch):
    monkeypatch.setattr(admin_auth, "_failures", {})
    bad = {"username": "admin", "password": "nope"}
    for _ in range(admin_auth.MAX_FAILURES):
        assert api.handle("POST", "/api/admin/login", bad)[0] == 401
    assert api.handle("POST", "/api/admin/login", {"username": "admin", "password": "admin"})[0] == 429
    assert api.handle("POST", "/api/admin/login", {"username": "ghost", "password": "x"})[0] == 401


def test_set_password(api):
    admin_auth.set_password("ops", "s3cret-pass")
    status, body = api.handle("POST", "/api/admin/login", {"username": "OPS", "password": "s3cret-pass"})
    assert status == 200 and body["username"] == "ops"


def test_list(api):
    status, body = api.handle("GET", "/api/admin/travellers", {}, H)
    assert status == 200 and body["secure_storage"] is True
    (row,) = body["travellers"]
    assert row["id"] == "UADM0001" and row["given_name"] == "Asha"
    assert row["ready"]["search"] and not row["ready"]["international"]
    assert row["on_file"]["passport_number"] is False


def test_create_edit_delete(api):
    status, row = api.handle(
        "POST",
        "/api/admin/travellers",
        {
            "id": "uadm0002",
            "set": {
                "given_name": "Ravi",
                "family_name": "Kumar",
                "email": "ravi@example.com",
                "phone": "+919811111111",
                "date_of_birth": "1990-04-02",
                "gender": "male",
                "nationality": "in",
                "passport_country": "IN",
                "passport_number": "Z1234567",
                "passport_expiry": "2034-01-01",
            },
        },
        H,
    )
    assert status == 201, row
    assert row["id"] == "UADM0002" and row["passport_hint"] == "•••567"
    assert row["ready"]["international"] and row["ready"]["domestic"]
    # Sensitive values never come back, and never land in the plaintext file.
    assert "Z1234567" not in json.dumps(row)
    raw = config._travellers_file.read_text()
    assert "Z1234567" not in raw and "1990-04-02" not in raw and '"_comment"' in raw
    assert stat.S_IMODE(os.stat(config._travellers_file).st_mode) == 0o600
    assert secure_store.load("UADM0002")["passport_number"] == "Z1234567"
    assert "UADM0002" in config.TRAVELLERS  # reloaded in place

    status, row = api.handle(
        "PUT",
        "/api/admin/travellers/UADM0002",
        {"set": {"family_name": "Kumar-Singh"}, "clear": ["passport_number", "phone"]},
        H,
    )
    assert status == 200 and row["family_name"] == "Kumar-Singh" and row["phone"] == ""
    assert row["on_file"]["passport_number"] is False and row["on_file"]["date_of_birth"] is True

    status, body = api.handle("DELETE", "/api/admin/travellers/UADM0002", {}, H)
    assert status == 200
    assert "UADM0002" not in config.TRAVELLERS and secure_store.load("UADM0002") == {}
    assert api.handle("GET", "/api/admin/travellers/UADM0002", {}, H)[0] == 404


def test_validation(api):
    status, body = api.handle(
        "PUT",
        "/api/admin/travellers/UADM0001",
        {"set": {"email": "nope", "passport_expiry": "2001-01-01", "bogus": "x"}},
        H,
    )
    assert status == 422 and set(body["field_errors"]) == {"bogus"}
    status, body = api.handle(
        "PUT",
        "/api/admin/travellers/UADM0001",
        {"set": {"email": "nope", "passport_expiry": "2001-01-01"}},
        H,
    )
    assert status == 422 and set(body["field_errors"]) == {"email", "passport_expiry"}
    status, body = api.handle("PUT", "/api/admin/travellers/UADM0001", {"clear": ["email"]}, H)
    assert status == 422 and body["field_errors"] == {"email": "Required"}
    status, body = api.handle(
        "PUT", "/api/admin/travellers/UADM0001", {"set": {"nationality": "IN", "passport_country": "US"}}, H
    )
    assert status == 422 and "passport_country" in body["field_errors"]
    status, body = api.handle("POST", "/api/admin/travellers", {"id": "UADM0001", "set": {}}, H)
    assert status == 409
    status, body = api.handle("POST", "/api/admin/travellers", {"id": "bad id", "set": {}}, H)
    assert status == 422 and "id" in body["field_errors"]


def test_edit_name_overrides_slack_copy(api):
    secure_store.save("UADM0001", {"given_name": "Old"})
    status, row = api.handle("PUT", "/api/admin/travellers/UADM0001", {"set": {"given_name": "Asha"}}, H)
    assert status == 200 and row["given_name"] == "Asha"
    assert secure_store.load("UADM0001")["given_name"] == "Asha"


ALL_FIELDS = {
    "given_name": "Meera",
    "middle_name": "Lakshmi",
    "family_name": "Iyer",
    "email": "meera@example.com",
    "phone": "+919822222222",
    "date_of_birth": "1988-07-15",
    "gender": "f",
    "id_type": "aadhaar",
    "nationality": "IN",
    "passport_number": "K7654321",
    "passport_country": "IN",
    "passport_expiry": "2033-05-31",
    "passport_issue": "2023-06-01",
    "address_line1": "12 Residency Road",
    "address_city": "Bengaluru",
    "address_postal": "560025",
    "address_country": "IN",
    "phone_country": "IN",
}


def test_add_saves_every_field(api):
    status, row = api.handle("POST", "/api/admin/travellers", {"id": "UADM0002", "set": ALL_FIELDS}, H)
    assert status == 201, row
    assert all(row["on_file"].values()), row["on_file"]
    for f in ("given_name", "middle_name", "family_name", "email", "phone"):
        assert row[f] == ALL_FIELDS[f]
    stored = {**config.TRAVELLERS["UADM0002"], **secure_store.load("UADM0002")}
    assert {k: stored.get(k) for k in ALL_FIELDS} == ALL_FIELDS


def test_draft_autosave_and_cleared_on_add(api):
    assert api.handle("GET", "/api/admin/draft", {}, H) == (200, {"draft": None})
    assert api.handle("GET", "/api/admin/draft", {}, {})[0] == 401
    status, body = api.handle(
        "PUT", "/api/admin/draft", {"id": "UADM0002", "values": {**ALL_FIELDS, "bogus": "x"}}, H
    )
    assert status == 200
    status, body = api.handle("GET", "/api/admin/draft", {}, H)
    assert body["draft"]["id"] == "UADM0002" and body["draft"]["values"] == ALL_FIELDS
    with db._conn() as c:  # encrypted at rest
        (blob,) = c.execute("SELECT ciphertext FROM admin_drafts").fetchone()
    assert b"K7654321" not in blob
    status, _ = api.handle("POST", "/api/admin/travellers", {"id": "UADM0002", "set": ALL_FIELDS}, H)
    assert status == 201
    assert api.handle("GET", "/api/admin/draft", {}, H) == (200, {"draft": None})


def test_failed_add_keeps_draft(api):
    api.handle("PUT", "/api/admin/draft", {"id": "UADM0002", "values": {"given_name": "Meera"}}, H)
    status, _ = api.handle(
        "POST", "/api/admin/travellers", {"id": "UADM0002", "set": {"given_name": "Meera"}}, H
    )
    assert status == 422
    assert api.handle("GET", "/api/admin/draft", {}, H)[1]["draft"]["values"] == {"given_name": "Meera"}


def test_change_slack_id(api):
    f = config._travellers_file
    data = json.loads(f.read_text())
    data["D0BADID01"] = {"given_name": "Mannu", "family_name": "Bhai", "email": "m@example.com"}
    f.write_text(json.dumps(data))
    secure_store.save("D0BADID01", {"date_of_birth": "1990-01-01"})
    rows = api.handle("GET", "/api/admin/travellers", {}, H)[1]["travellers"]
    bad = next(r for r in rows if r["id"] == "D0BADID01")
    assert bad["id_problem"] and next(r for r in rows if r["id"] == "UADM0001")["id_problem"] is None

    status, body = api.handle("PUT", "/api/admin/travellers/D0BADID01", {"new_id": "D0OTHER1"}, H)
    assert status == 422 and "id" in body["field_errors"]
    status, body = api.handle("PUT", "/api/admin/travellers/D0BADID01", {"new_id": "UADM0001"}, H)
    assert status == 409

    status, row = api.handle(
        "PUT", "/api/admin/travellers/D0BADID01", {"new_id": "uadm0002", "set": {"phone": "+919811111111"}}, H
    )
    assert status == 200 and row["id"] == "UADM0002" and row["id_problem"] is None
    assert row["phone"] == "+919811111111" and row["on_file"]["date_of_birth"]
    assert "D0BADID01" not in config.TRAVELLERS and secure_store.load("D0BADID01") == {}
    assert secure_store.load("UADM0002")["date_of_birth"] == "1990-01-01"


def test_policy_grade_and_travel_admin(api):
    status, row = api.handle("GET", "/api/admin/travellers/UADM0001", {}, H)
    assert row["grade"] == "" and row["travel_admin"] is False
    status, row = api.handle(
        "PUT", "/api/admin/travellers/UADM0001", {"set": {"grade": "Senior", "admin": "true"}}, H
    )
    assert status == 200, row
    assert row["grade"] == "senior" and row["travel_admin"] is True
    entry = json.loads(config._travellers_file.read_text())["UADM0001"]
    assert entry["grade"] == "senior" and entry["admin"] is True and entry["given_name"] == "Asha"

    status, err = api.handle("PUT", "/api/admin/travellers/UADM0001", {"set": {"grade": "VP level!"}}, H)
    assert status == 422 and "grade" in err["field_errors"]
    status, err = api.handle("PUT", "/api/admin/travellers/UADM0001", {"set": {"admin": "maybe"}}, H)
    assert status == 422 and "admin" in err["field_errors"]

    # "default" is the same as no grade; clearing admin removes the flag.
    status, row = api.handle(
        "PUT", "/api/admin/travellers/UADM0001", {"set": {"grade": "default"}, "clear": ["admin"]}, H
    )
    assert status == 200 and row["grade"] == "" and row["travel_admin"] is False
    entry = json.loads(config._travellers_file.read_text())["UADM0001"]
    assert "grade" not in entry and "admin" not in entry

    status, body = api.handle("GET", "/api/admin/travellers", {}, H)
    assert body["fields"]["labels"]["grade"] == "Policy grade" and isinstance(body["grades"], list)
