"""The /book page acts as a signed-in traveller: Slack name + password (0000 by default),
and switching to someone else needs their sign-in."""

from __future__ import annotations

import json

import pytest

from traveldesk import config
from traveldesk.web import server, user_auth
from traveldesk.web.searches import SearchStore

A, B = "UEMP1", "UEMP2"
PEOPLE = {
    A: {"given_name": "Test", "family_name": "User", "email": "a@example.com"},
    B: {"given_name": "Other", "family_name": "Person", "email": "b@example.com"},
}


@pytest.fixture
def api(tmp_path, monkeypatch):
    path = tmp_path / "travellers.json"
    path.write_text(json.dumps(PEOPLE))
    monkeypatch.setattr(config, "_travellers_file", path)
    monkeypatch.setattr(config, "_travellers_mtime", None)
    monkeypatch.setattr(config, "TRAVELLERS_ERROR", None)
    monkeypatch.setattr(user_auth, "REQUIRED", True)
    monkeypatch.setattr(user_auth, "_sessions", {})
    monkeypatch.setattr(user_auth, "_failures", {})
    slack = {A: ("Abhinav Singh", "abhinav"), B: ()}
    monkeypatch.setattr(user_auth, "_fetch_slack_names", lambda u: slack.get(u, ()))
    user_auth._names.clear()
    return server.Api(searches=SearchStore(runner=lambda t: {"status": "no_match", "message": "none"}))


def sign_in(api, username, password="0000", **extra):
    return api.handle("POST", "/api/book/login", {"username": username, "password": password, **extra})


def hdr(token):
    return {user_auth.HEADER: token}


def test_traveller_list_carries_the_slack_name(api):
    status, people = api.handle("GET", "/api/book/travellers", {})
    names = {p["id"]: p["username"] for p in people}
    assert status == 200 and names == {A: "Abhinav Singh", B: "Other Person"}  # B: no Slack name


@pytest.mark.parametrize("typed", ["Abhinav Singh", "  abhinav   SINGH ", "abhinav", "Test User", A])
def test_slack_name_profile_name_or_id_with_the_default_password(api, typed):
    status, out = sign_in(api, typed)
    assert status == 200 and out["user"] == A and out["username"] == "Abhinav Singh" and out["session"]


def test_wrong_password_or_name_is_refused(api):
    assert sign_in(api, "Abhinav Singh", "1234")[0] == 401
    assert sign_in(api, "Nobody")[0] == 401
    assert sign_in(api, "", "0000")[0] == 400


def test_a_set_password_replaces_the_default(api):
    user_auth.set_password(A, "s3cret")
    try:
        assert sign_in(api, "abhinav")[0] == 401
        assert sign_in(api, "abhinav", "s3cret")[0] == 200
        assert sign_in(api, "Other Person")[0] == 200  # B still on the default
    finally:
        from traveldesk.storage import db

        with db._lock, db._conn() as c:
            c.execute("DELETE FROM traveller_logins")


def test_repeated_wrong_passwords_lock_the_name(api):
    for _ in range(user_auth.MAX_FAILURES):
        sign_in(api, "abhinav", "nope")
    assert sign_in(api, "abhinav")[0] == 429


def test_booking_calls_need_a_session(api):
    status, out = api.handle("POST", "/api/book/searches", {"user": A, "text": "DEL to BOM tomorrow"})
    assert status == 401 and out["sign_in"] is True


def test_session_acts_as_the_signed_in_traveller(api):
    token = sign_in(api, "abhinav")[1]["session"]
    status, job = api.handle("POST", "/api/book/searches", {"text": "DEL to BOM tomorrow"}, hdr(token))
    assert status == 202
    assert api.searches.get(job["id"]).user == A  # `user` filled in from the session


def test_switching_traveller_needs_their_sign_in(api):
    token_a = sign_in(api, "abhinav")[1]["session"]
    status, out = api.handle(
        "POST", "/api/book/searches", {"user": B, "text": "DEL to BOM tomorrow"}, hdr(token_a)
    )
    assert status == 403 and out["sign_in"] is True
    token_b = sign_in(api, "Other Person")[1]["session"]
    status, _ = api.handle("POST", "/api/book/searches", {"user": B, "text": "DEL to BOM"}, hdr(token_b))
    assert status == 202


def test_someone_elses_search_cannot_be_read(api):
    token_a = sign_in(api, "abhinav")[1]["session"]
    job = api.handle("POST", "/api/book/searches", {"text": "DEL to BOM"}, hdr(token_a))[1]
    token_b = sign_in(api, "Other Person")[1]["session"]
    assert api.handle("GET", f"/api/book/searches/{job['id']}", {}, hdr(token_b))[0] == 403
    assert api.handle("GET", f"/api/book/searches/{job['id']}", {}, hdr(token_a))[0] == 200


def test_logout_ends_the_session(api):
    token = sign_in(api, "abhinav")[1]["session"]
    assert api.handle("POST", "/api/book/logout", {}, hdr(token))[0] == 200
    assert api.handle("POST", "/api/book/searches", {"text": "DEL to BOM"}, hdr(token))[0] == 401


def test_a_shared_name_signs_in_as_the_traveller_the_page_meant(api, monkeypatch):
    monkeypatch.setattr(user_auth, "_fetch_slack_names", lambda u: ("Sam",))
    user_auth._names.clear()
    assert sign_in(api, "sam")[0] == 401  # ambiguous
    status, out = sign_in(api, "sam", user=B)
    assert status == 200 and out["user"] == B
