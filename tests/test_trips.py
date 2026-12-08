"""Saved & shared trips (traveldesk.trips, web/trips_api.py): the permission matrix, share-link
expiry / revoke / max uses, one vote per member per item, rate limits, and the
save → share → join → vote path. Everything goes through server.Api.handle, as the page does."""

from __future__ import annotations

from datetime import timedelta

import pytest
from alembic import command

from tests.ops.conftest import alembic_cfg
from tests.test_web import offer
from traveldesk import config
from traveldesk.ops import db as ops_db
from traveldesk.ops.models import ShareLink
from traveldesk.ops.units import utcnow
from traveldesk.plan import store as plan_store
from traveldesk.slack import share as slack_share
from traveldesk.trips import events, service
from traveldesk.web import server, trips_api
from traveldesk.web.searches import Search

OWNER, EDITOR, VIEWER, OUTSIDER = "UOWNER", "UEDITOR", "UVIEWER", "UOUTSIDE"
PEOPLE = {
    OWNER: {"given_name": "Olga", "family_name": "Owner", "email": "olga@example.com", "phone": "+911111111111"},
    EDITOR: {"given_name": "Eddie", "family_name": "Editor", "email": "eddie@example.com", "phone": "+912222222222"},
    VIEWER: {"given_name": "Vera", "family_name": "Viewer", "email": "vera@example.com", "phone": "+913333333333",
             "passport_number": "Z1234567"},
    OUTSIDER: {"given_name": "Oscar", "family_name": "Outside", "email": "oscar@example.com"},
}  # fmt: skip


class _Searches:
    def __init__(self, jobs=None):
        self.jobs = jobs or {}

    def get(self, job_id):
        return self.jobs.get(job_id)


@pytest.fixture
def api(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'ops.db'}"
    command.upgrade(alembic_cfg(url), "head")
    ops_db.configure(url)
    monkeypatch.setattr(config, "refresh_travellers", lambda: PEOPLE)
    trips_api.JOIN_PER_CLIENT.reset()
    trips_api.JOIN_PER_TOKEN.reset()
    yield server.Api(searches=_Searches())
    ops_db.engine().dispose()


def call(api, method, path, user=None, body=None, client="10.0.0.1"):
    body = dict(body or {})
    if user:
        body["user"] = user
    return api.handle(method, path, body, {}, client)


def ok(result, status=200):
    code, payload = result
    assert code == status, payload
    return payload


def new_trip(api, user=OWNER, title="Goa with friends"):
    return ok(
        call(api, "POST", "/api/trips", user, {"title": title, "destination": "Goa", "start_date": "2026-12-20",
                                                "end_date": "2026-12-23"}),
        201,
    )  # fmt: skip


def add_member(api, trip_id, user, role):
    link = ok(call(api, "POST", f"/api/trips/{trip_id}/share", OWNER, {"role": role}), 201)
    ok(call(api, "POST", f"/api/join/{link['token']}", user))
    return link


@pytest.fixture
def shared(api):
    """A trip with an editor and a viewer, one item and one comment."""
    trip = new_trip(api)
    add_member(api, trip["id"], EDITOR, "editor")
    add_member(api, trip["id"], VIEWER, "viewer")
    item = ok(
        call(api, "POST", f"/api/trips/{trip['id']}/items", OWNER,
             {"type": "activity", "day": 1, "payload": {"title": "Fort Aguada"}}),
        201,
    )  # fmt: skip
    return {"trip": trip, "item": item}


# --- permission matrix -----------------------------------------------------------------------

# (action, method, path template, body, expected status per role: owner, editor, viewer, non-member)
MATRIX = [
    ("view trip", "GET", "/api/trips/{t}", {}, (200, 200, 200, 403)),
    ("list comments", "GET", "/api/trips/{t}/comments", {}, (200, 200, 200, 403)),
    ("list members", "GET", "/api/trips/{t}/members", {}, (200, 200, 200, 403)),
    ("comment", "POST", "/api/trips/{t}/comments", {"body": "Looks great"}, (201, 201, 201, 403)),
    ("vote", "POST", "/api/trips/{t}/items/{i}/vote", {"vote": 1}, (200, 200, 200, 403)),
    ("add item", "POST", "/api/trips/{t}/items", {"type": "note", "payload": {"title": "Pack sunscreen"}},
     (201, 201, 403, 403)),
    ("edit item", "PATCH", "/api/trips/{t}/items/{i}", {"day": 2}, (200, 200, 403, 403)),
    ("approve item", "PATCH", "/api/trips/{t}/items/{i}", {"status": "approved"}, (200, 200, 403, 403)),
    ("mark booked", "PATCH", "/api/trips/{t}/items/{i}", {"status": "booked"}, (200, 403, 403, 403)),
    ("edit trip", "PATCH", "/api/trips/{t}", {"title": "Goa 2026"}, (200, 403, 403, 403)),
    ("share", "POST", "/api/trips/{t}/share", {}, (201, 403, 403, 403)),
    ("list links", "GET", "/api/trips/{t}/share", {}, (200, 403, 403, 403)),
    ("change role", "PATCH", "/api/trips/{t}/members/{m}", {"role": "viewer"}, (200, 403, 403, 403)),
]  # fmt: skip


@pytest.mark.parametrize("who", [0, 1, 2, 3], ids=["owner", "editor", "viewer", "non-member"])
@pytest.mark.parametrize("action,method,path,body,expected", MATRIX, ids=[m[0] for m in MATRIX])
def test_permission_matrix(api, shared, who, action, method, path, body, expected):
    t, i = shared["trip"]["id"], shared["item"]["id"]
    members = ok(call(api, "GET", f"/api/trips/{t}/members", OWNER))
    m = next(x["id"] for x in members if x["role"] == "editor")
    user = (OWNER, EDITOR, VIEWER, OUTSIDER)[who]
    code, payload = call(api, method, path.format(t=t, i=i, m=m), user, body)
    assert code == expected[who], (action, user, payload)


@pytest.mark.parametrize("user,expected", [(OWNER, 200), (EDITOR, 200), (VIEWER, 403), (OUTSIDER, 403)])
def test_delete_item_matrix(api, shared, user, expected):
    t, i = shared["trip"]["id"], shared["item"]["id"]
    assert call(api, "DELETE", f"/api/trips/{t}/items/{i}", user)[0] == expected


@pytest.mark.parametrize("user,expected", [(OWNER, 200), (EDITOR, 403), (VIEWER, 403), (OUTSIDER, 403)])
def test_revoke_and_remove_member_matrix(api, shared, user, expected):
    t = shared["trip"]["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201)
    assert call(api, "DELETE", f"/api/trips/{t}/share/{link['token']}", user)[0] == expected
    members = ok(call(api, "GET", f"/api/trips/{t}/members", OWNER))
    viewer = next(x["id"] for x in members if x["role"] == "viewer")
    assert call(api, "DELETE", f"/api/trips/{t}/members/{viewer}", user)[0] == expected


def test_unknown_trip_is_404_and_signed_out_is_401(api):
    assert call(api, "GET", "/api/trips/doesnotexist1", OWNER)[0] == 404
    assert call(api, "GET", "/api/trips")[0] == 401


def test_owner_cannot_be_demoted_or_removed(api, shared):
    t = shared["trip"]["id"]
    owner_row = next(
        x for x in ok(call(api, "GET", f"/api/trips/{t}/members", OWNER)) if x["role"] == "owner"
    )
    assert (
        call(api, "PATCH", f"/api/trips/{t}/members/{owner_row['id']}", OWNER, {"role": "viewer"})[0] == 409
    )
    assert call(api, "DELETE", f"/api/trips/{t}/members/{owner_row['id']}", OWNER)[0] == 409


def test_links_cannot_grant_owner(api):
    t = new_trip(api)["id"]
    code, payload = call(api, "POST", f"/api/trips/{t}/share", OWNER, {"role": "owner"})
    assert code == 400 and payload["field"] == "role"


def test_viewers_never_see_contacts_or_ids(api, shared):
    t = shared["trip"]["id"]
    ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"invite": "oscar@example.com"}), 201)
    for user in (EDITOR, VIEWER):
        view = ok(call(api, "GET", f"/api/trips/{t}", user))
        text = repr(view)
        for secret in ("@example.com", "+91", "Z1234567", OWNER, EDITOR, VIEWER, OUTSIDER):
            assert secret not in text, (user, secret)
        assert all(m["status"] == "joined" for m in view["members"])  # invites: owner only
    owner_view = ok(call(api, "GET", f"/api/trips/{t}", OWNER))
    assert any(m.get("contact") == "oscar@example.com" for m in owner_view["members"])
    assert "+91" not in repr(owner_view) and "Z1234567" not in repr(owner_view)


def test_only_owner_gets_book_url(api, shared):
    t = shared["trip"]["id"]
    assert ok(call(api, "GET", f"/api/trips/{t}", OWNER))["can"].count("book") == 1
    assert "book" not in ok(call(api, "GET", f"/api/trips/{t}", EDITOR))["can"]


# --- share links ------------------------------------------------------------------------------


def test_token_is_random_long_and_not_the_trip_id(api):
    t = new_trip(api)["id"]
    links = [ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201) for _ in range(3)]
    tokens = {x["token"] for x in links}
    assert len(tokens) == 3
    for tok in tokens:
        assert len(tok) >= 22 and t not in tok
    assert links[0]["url"].endswith(f"/t/{links[0]['token']}")


def test_link_defaults_and_expiry_cap(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201)
    assert link["role"] == "viewer" and link["max_uses"] is None
    days = (service.datetime.fromisoformat(link["expires_at"]) - utcnow()).total_seconds() / 86400
    assert 6.9 < days <= 7
    assert ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"expires_in_days": 30}), 201)
    for bad in (31, 0, -1, "7", 1.5):
        code, payload = call(api, "POST", f"/api/trips/{t}/share", OWNER, {"expires_in_days": bad})
        assert code == 400 and payload["field"] == "expires_in_days", bad


def _expire(token):
    with ops_db.session_scope() as s:
        s.get(ShareLink, token).expires_at = utcnow() - timedelta(minutes=1)


def test_expired_link_is_refused(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201)
    _expire(link["token"])
    for method in ("GET", "POST"):
        code, payload = call(api, method, f"/api/join/{link['token']}", VIEWER)
        assert code == 410 and payload["code"] == "expired"
        assert "expired" in payload["error"]


def test_revoked_link_is_refused(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201)
    ok(call(api, "DELETE", f"/api/trips/{t}/share/{link['token']}", OWNER))
    code, payload = call(api, "POST", f"/api/join/{link['token']}", VIEWER)
    assert code == 410 and payload["code"] == "revoked"
    assert ok(call(api, "GET", f"/api/trips/{t}/share", OWNER))[0]["state"] == "revoked"


def test_max_uses(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"max_uses": 2}), 201)
    ok(call(api, "POST", f"/api/join/{link['token']}", EDITOR))
    # Joining again as a member doesn't use the link up.
    assert ok(call(api, "POST", f"/api/join/{link['token']}", EDITOR))["already_member"] is True
    ok(call(api, "POST", f"/api/join/{link['token']}", VIEWER))
    code, payload = call(api, "POST", f"/api/join/{link['token']}", OUTSIDER)
    assert code == 410 and payload["code"] == "used_up"
    assert call(api, "GET", f"/api/trips/{t}", OUTSIDER)[0] == 403
    for bad in (0, 1001, "2"):
        assert call(api, "POST", f"/api/trips/{t}/share", OWNER, {"max_uses": bad})[0] == 400


def test_unknown_or_malformed_token_is_404(api):
    for tok in ("x" * 32, "short", "bad!chars"):
        code, payload = call(api, "GET", f"/api/join/{tok}")
        assert code == 404, tok


def test_join_needs_sign_in_but_preview_does_not(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201)
    assert call(api, "GET", f"/api/join/{link['token']}")[0] == 200
    assert call(api, "POST", f"/api/join/{link['token']}")[0] == 401


def test_join_never_downgrades_and_editor_link_upgrades(api):
    t = new_trip(api)["id"]
    add_member(api, t, EDITOR, "editor")
    viewer_link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"role": "viewer"}), 201)
    assert ok(call(api, "POST", f"/api/join/{viewer_link['token']}", EDITOR))["role"] == "editor"
    ok(call(api, "POST", f"/api/join/{viewer_link['token']}", VIEWER))
    editor_link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"role": "editor"}), 201)
    assert ok(call(api, "POST", f"/api/join/{editor_link['token']}", VIEWER))["role"] == "editor"
    # The owner following their own link stays owner.
    assert ok(call(api, "POST", f"/api/join/{editor_link['token']}", OWNER))["role"] == "owner"


def test_join_is_rate_limited_per_client(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER), 201)
    for _ in range(trips_api.JOIN_PER_CLIENT.limit):
        call(api, "GET", "/api/join/" + "g" * 32, client="10.9.9.9")  # guessing
    code, payload = call(api, "GET", f"/api/join/{link['token']}", client="10.9.9.9")
    assert code == 429 and payload["code"] == "rate_limited"
    assert call(api, "GET", f"/api/join/{link['token']}", client="10.8.8.8")[0] == 200


def test_invite_by_email_is_matched_when_they_join(api):
    t = new_trip(api)["id"]
    link = ok(
        call(api, "POST", f"/api/trips/{t}/share", OWNER, {"role": "editor", "invite": "Oscar@Example.com"}),
        201,
    )
    assert link["invite"]["matched"] is True and link["invite"]["name"] == "Oscar Outside"
    ok(call(api, "POST", f"/api/join/{link['token']}", OUTSIDER))
    members = ok(call(api, "GET", f"/api/trips/{t}/members", OWNER))
    oscar = [m for m in members if m["name"] == "Oscar Outside"]
    assert len(oscar) == 1 and oscar[0]["status"] == "joined" and oscar[0]["role"] == "editor"
    assert not any(m["status"] == "invited" for m in members)
    # Inviting an existing member again is refused.
    code, _ = call(api, "POST", f"/api/trips/{t}/share", OWNER, {"invite": "oscar@example.com"})
    assert code == 409


def test_invite_to_someone_unknown_waits(api):
    t = new_trip(api)["id"]
    link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"invite": "friend@elsewhere.com"}), 201)
    assert link["invite"] == {
        "contact": "friend@elsewhere.com",
        "matched": False,
        "name": None,
        "can_join": False,
    }


# --- votes ------------------------------------------------------------------------------------


def test_one_vote_per_member_per_item(api, shared):
    t, i = shared["trip"]["id"], shared["item"]["id"]
    v = f"/api/trips/{t}/items/{i}/vote"
    ok(call(api, "POST", v, EDITOR, {"vote": 1}))
    ok(call(api, "POST", v, EDITOR, {"vote": 1}))
    assert ok(call(api, "POST", v, VIEWER, {"vote": 1})) == {"item_id": i, "up": 2, "down": 0, "mine": 1}
    assert ok(call(api, "POST", v, EDITOR, {"vote": -1})) == {"item_id": i, "up": 1, "down": 1, "mine": -1}
    assert ok(call(api, "POST", v, VIEWER, {"vote": 0})) == {"item_id": i, "up": 0, "down": 1, "mine": 0}
    item = ok(call(api, "GET", f"/api/trips/{t}", EDITOR))["items"][0]
    assert item["votes"] == {"up": 0, "down": 1, "mine": -1}
    for bad in (2, "1", True, None):
        assert call(api, "POST", v, EDITOR, {"vote": bad})[0] == 400


def test_vote_unique_constraint_in_the_database(api, shared):
    from sqlalchemy.exc import IntegrityError

    from traveldesk.ops.models import TripVote

    i = shared["item"]["id"]
    with pytest.raises(IntegrityError), ops_db.session_scope() as s:
        s.add_all([TripVote(item_id=i, user_id=EDITOR, vote=1), TripVote(item_id=i, user_id=EDITOR, vote=-1)])


def test_vote_on_another_trips_item_is_404(api, shared):
    other = new_trip(api, title="Other")["id"]
    assert (
        call(api, "POST", f"/api/trips/{other}/items/{shared['item']['id']}/vote", OWNER, {"vote": 1})[0]
        == 404
    )


# --- validation -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body,field",
    [
        ({"type": "spaceship", "payload": {"title": "x"}}, "type"),
        ({"type": "note", "payload": {}}, "payload"),
        ({"type": "note", "payload": "x"}, "payload"),
        ({"type": "note", "day": 0, "payload": {"title": "x"}}, "day"),
        ({"type": "note", "day": "1", "payload": {"title": "x"}}, "day"),
        ({"type": "note", "payload": {"title": "x" * 201}}, "payload"),
        ({"type": "note", "payload": {"title": "x", "blob": "y" * 9000}}, "payload"),
        ({"type": "note", "payload": {"title": "x", "sub": {"html": 1}}}, "payload"),
        ({"type": "note", "payload": {"title": "x", "price": "lots"}}, "payload"),
        ({"type": "note", "payload": {"title": "x", "price": -5}}, "payload"),
    ],
)
def test_item_validation(api, body, field):
    t = new_trip(api)["id"]
    code, payload = call(api, "POST", f"/api/trips/{t}/items", OWNER, body)
    assert code == 400 and payload["field"] == field


def test_private_payload_keys_are_dropped(api):
    t = new_trip(api)["id"]
    item = ok(
        call(
            api,
            "POST",
            f"/api/trips/{t}/items",
            OWNER,
            {"type": "note", "payload": {"title": "x", "_offer": 1}},
        ),
        201,
    )
    assert "_offer" not in item["payload"]


def test_comment_and_trip_validation(api, shared):
    t = shared["trip"]["id"]
    assert call(api, "POST", f"/api/trips/{t}/comments", VIEWER, {"body": "   "})[0] == 400
    assert call(api, "POST", f"/api/trips/{t}/comments", VIEWER, {"body": "x" * 2001})[0] == 400
    assert call(api, "POST", f"/api/trips/{t}/comments", VIEWER, {"body": "hi", "item_id": 999999})[0] == 404
    assert call(api, "PATCH", f"/api/trips/{t}", OWNER, {"end_date": "2026-12-01"})[0] == 400
    assert call(api, "PATCH", f"/api/trips/{t}", OWNER, {"status": "cancelled"})[0] == 400
    assert call(api, "POST", "/api/trips", OWNER, {"title": ""})[0] == 400


# --- saving from the planner and /book --------------------------------------------------------

PLAN = {
    "trip": {"from": "Mumbai", "to": "Goa", "start": "2026-12-20", "end": "2026-12-23", "pax": 2},
    "currency": "INR",
    "flights": {
        "chosen": {"id": "OF1", "name": "IndiGo · Nonstop", "sub": "Out 08:05 → 09:20", "price": 9400.0,
                   "currency": "INR", "bags": "15 kg", "out": None, "back": None},
        "alternatives": [],
    },
    "stay": {"name": "Sea Breeze", "sub": "Calangute · breakfast", "price": 12000.0, "currency": "INR", "nights": 3,
             "stars": 4, "rating": 8.4},
    "days": [
        {"date": "2026-12-20", "items": [
            {"time": "08:05", "type": "flight", "kind": "flight", "title": "Fly to Goa", "sub": ""},
            {"time": "16:00", "type": "place", "kind": "sight", "title": "Fort Aguada", "sub": "Sunset views"},
        ], "backup": ""},
        {"date": "2026-12-21", "items": [
            {"time": "10:00", "type": "place", "kind": "activity", "title": "Spice farm", "sub": ""},
        ], "backup": ""},
    ],
}  # fmt: skip


def planner_trip(user=OWNER, status=plan_store.PLANNED):
    t = plan_store.create(user, "Goa for two")
    plan_store.update(
        t["id"],
        status=status,
        plan=PLAN,
        state={"flights": {"private": {"offers": [{"id": "OF1", "raw": True}]}}},
    )
    return t["id"]


def test_save_from_plan_copies_items_and_is_a_snapshot(api):
    plan_id = planner_trip()
    trip = ok(call(api, "POST", "/api/trips", OWNER, {"from_plan": plan_id}), 201)
    assert trip["title"] == "Mumbai → Goa" and trip["start_date"] == "2026-12-20"
    assert trip["saved_from"]["source"] == "plan" and trip["book_url"] == f"/plan/{plan_id}"
    kinds = [(i["type"], i["day"], i["payload"]["title"]) for i in trip["items"]]
    assert kinds == [
        ("flight", 1, "IndiGo · Nonstop"),
        ("hotel", 1, "Sea Breeze"),
        ("activity", 1, "Fort Aguada"),
        ("activity", 2, "Spice farm"),
    ]
    flight = trip["items"][0]["payload"]
    assert flight["price"] == 9400.0 and flight["priced_at"]
    assert not any(k.startswith("_") for i in trip["items"] for k in i["payload"])
    # Later plan edits don't reach the saved trip.
    plan_store.update(plan_id, plan={**PLAN, "days": []})
    assert len(ok(call(api, "GET", f"/api/trips/{trip['id']}", OWNER))["items"]) == 4


def test_save_from_plan_refuses_others_plans_and_unready_ones(api):
    assert call(api, "POST", "/api/trips", EDITOR, {"from_plan": planner_trip()})[0] == 403
    assert call(api, "POST", "/api/trips", OWNER, {"from_plan": "nope"})[0] == 404
    code, payload = call(
        api, "POST", "/api/trips", OWNER, {"from_plan": planner_trip(status=plan_store.PLANNING)}
    )
    assert code == 409 and payload["code"] == "not_ready"


def _book_search(user=OWNER):
    return Search(
        id="s1",
        user=user,
        text="DEL to BOM 5 Dec",
        status="ok",
        route={"trip": {"depart_date": "2026-12-05"}},
        search_id="S1",
        offers=[offer("B", 7200, "07:10", "09:20")],
    )


def test_save_from_search(api):
    api.searches.jobs["s1"] = _book_search()
    trip = ok(call(api, "POST", "/api/trips", OWNER, {"from_search": "s1", "offer": "B"}), 201)
    assert trip["title"] == "DEL → BOM" and trip["book_url"] == "/book"
    (item,) = trip["items"]
    assert item["type"] == "flight" and item["payload"]["price"] == 7200
    assert call(api, "POST", "/api/trips", OWNER, {"from_search": "s1", "offer": "nope"})[0] == 404
    assert call(api, "POST", "/api/trips", EDITOR, {"from_search": "s1", "offer": "B"})[0] == 403


def test_save_from_expired_search_is_a_clear_410(api):
    code, payload = call(api, "POST", "/api/trips", OWNER, {"from_search": "gone", "offer": "B"})
    assert code == 410 and payload["code"] == "search_expired"
    assert "search again" in payload["error"].lower()


# --- happy path -------------------------------------------------------------------------------


def test_save_share_join_vote_happy_path(api):
    seen = []
    events.subscribe(lambda trip_id, kind, actor, data: seen.append(kind))
    try:
        trip = ok(call(api, "POST", "/api/trips", OWNER, {"from_plan": planner_trip()}), 201)
        t = trip["id"]
        link = ok(call(api, "POST", f"/api/trips/{t}/share", OWNER, {"role": "viewer"}), 201)

        preview = ok(call(api, "GET", f"/api/join/{link['token']}"))
        assert preview["trip"]["title"] == "Mumbai → Goa" and preview["prices_as_of"]
        assert [d["day"] for d in preview["days"]] == [1, 2]
        assert preview["days"][0]["items"][0]["price"] == 9400.0
        assert "comments" not in preview and "members" not in preview and "Olga" not in repr(preview)

        joined = ok(call(api, "POST", f"/api/join/{link['token']}", VIEWER))
        assert joined == {"trip_id": t, "role": "viewer", "already_member": False}
        assert [x["id"] for x in ok(call(api, "GET", "/api/trips", VIEWER))["shared"]] == [t]
        assert ok(call(api, "GET", "/api/trips", OWNER))["mine"][0]["members"] == 2

        hotel = next(i for i in trip["items"] if i["type"] == "hotel")
        assert (
            ok(call(api, "POST", f"/api/trips/{t}/items/{hotel['id']}/vote", VIEWER, {"vote": 1}))["up"] == 1
        )
        ok(
            call(
                api,
                "POST",
                f"/api/trips/{t}/comments",
                VIEWER,
                {"body": "Love this hotel", "item_id": hotel["id"]},
            ),
            201,
        )
        view = ok(call(api, "GET", f"/api/trips/{t}", OWNER))
        h = next(i for i in view["items"] if i["id"] == hotel["id"])
        assert h["votes"]["up"] == 1 and h["comments"] == 1
        (c,) = ok(call(api, "GET", f"/api/trips/{t}/comments", OWNER))
        assert c["author"] == "Vera Viewer" and c["mine"] is False
    finally:
        events._subscribers.clear()
    assert seen[:4] == ["created", "link_created", "joined", "voted"]


# --- Slack ------------------------------------------------------------------------------------


def test_slack_share_reply(api):
    assert "No saved trip" in slack_share.reply(OWNER, "goa")
    trip = ok(call(api, "POST", "/api/trips", OWNER, {"from_plan": planner_trip()}), 201)
    text = slack_share.reply(OWNER, "goa")
    assert "*Mumbai → Goa*" in text and "/t/" in text and "₹9,400" in text
    token = text.split("/t/")[1].split()[0]
    assert ok(call(api, "GET", f"/api/join/{token}"))["role"] == "viewer"
    assert "No saved trip" in slack_share.reply(EDITOR, trip["id"])  # someone else's trip


def test_slash_command_share_is_ephemeral(api):
    from unittest.mock import MagicMock

    from traveldesk.slack import app as bot_app

    ok(call(api, "POST", "/api/trips", OWNER, {"from_plan": planner_trip()}), 201)
    client, respond = MagicMock(), MagicMock()
    bot_app.traveldesk(
        lambda: None, {"user_id": OWNER, "text": "share goa", "channel_id": "C1"}, client, respond
    )
    respond.assert_called_once()
    assert respond.call_args.kwargs["response_type"] == "ephemeral"
    client.chat_postMessage.assert_not_called()


# --- over real HTTP (PATCH, the client address for the rate limit) ---------------------------


def test_over_http_patch_and_forwarded_client(api):
    import json
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(api))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def req(method, path, body=None, headers=None):
        r = urllib.request.Request(
            base + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(r) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    try:
        t = new_trip(api)["id"]
        assert req("PATCH", f"/api/trips/{t}", {"user": OWNER, "title": "Renamed"}) == (
            200,
            req("GET", f"/api/trips/{t}?user={OWNER}")[1],
        )
        assert req("GET", f"/api/trips/{t}?user={OWNER}")[1]["title"] == "Renamed"
        link = req("POST", f"/api/trips/{t}/share", {"user": OWNER})[1]
        for _ in range(trips_api.JOIN_PER_CLIENT.limit):
            req("GET", f"/api/join/{link['token']}", headers={"X-Forwarded-For": "203.0.113.5"})
        assert req("GET", f"/api/join/{link['token']}", headers={"X-Forwarded-For": "203.0.113.5"})[0] == 429
        assert req("GET", f"/api/join/{link['token']}", headers={"X-Forwarded-For": "203.0.113.6"})[0] == 200
    finally:
        httpd.shutdown()
