"""GET /api/hotels/<id>/details (web/hotels_api.py, hotels/details.py): the hotel popup.

Everything goes through server.Api.handle, as the page does. The details come only from the
server's own copy of the hotel search (planner state, saved-trip items): LetsFG is never called."""

from __future__ import annotations

import time

import pytest
from alembic import command

from tests.ops.conftest import alembic_cfg
from traveldesk import config
from traveldesk.clients import letsfg_rest
from traveldesk.hotels import details
from traveldesk.ops import db as ops_db
from traveldesk.ops.supplier import letsfg_hotels
from traveldesk.plan import steps
from traveldesk.plan import store as plan_store
from traveldesk.web import server, trips_api

OWNER, VIEWER, OUTSIDER = "UOWNER", "UVIEWER", "UOUTSIDE"
PEOPLE = {
    OWNER: {"given_name": "Olga", "family_name": "Owner", "email": "olga@example.com"},
    VIEWER: {"given_name": "Vera", "family_name": "Viewer", "email": "vera@example.com"},
    OUTSIDER: {"given_name": "Oscar", "family_name": "Outside", "email": "oscar@example.com"},
}

HOTEL = {
    "hotel_code": 1197806,
    "name": "Ramada by Wyndham Goa Arpora",
    "stars": 4,
    "address": "No 18 1, Bardez Goa 403516",
    "city": "Arpora",
    "country": "India",
    "lat": 15.5605,
    "lon": 73.7707,
    "guest_rating": 4.8,
    "review_count": 3053,
    "chain": "Ramada",
    "amenities": ["wifi", "pool", "spa"],
    "images": ["https://i.travelapi.com/a.jpg", "https://i.travelapi.com/b.jpg", "javascript:alert(1)"],
}
CHEAP = {
    "room": "Deluxe room with balcony",
    "board": "Room Only",
    "price": 6540.22,
    "currency": "INR",
    "refundable": False,
    "free_cancellation_until": None,
    "cancellation_policy": "Non-Refundable",
    "bed": "1 x King bed",
    "session_id": "sess-1",
    "combination_id_v2": "c1",
}
FLEX = {"room": "De Luxe - Pool View", "board": "Room Only", "price": 8032.3, "currency": "INR",
        "refundable": True, "free_cancellation_until": "2027-01-11T23:59:59+00:00", "refund_pct": 97,
        "session_id": "sess-1", "combination_id_v2": "c2"}  # fmt: skip
OTHER = {"hotel_code": 6267836, "name": "Grand Continent Anjuna", "stars": 4, "lat": 15.58, "lon": 73.74}


@pytest.fixture
def api(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'ops.db'}"
    command.upgrade(alembic_cfg(url), "head")
    ops_db.configure(url)
    monkeypatch.setattr(config, "refresh_travellers", lambda: PEOPLE)
    monkeypatch.setattr(details, "PHONE_LOOKUP", None)
    trips_api.JOIN_PER_CLIENT.reset()
    trips_api.JOIN_PER_TOKEN.reset()
    details.clear_cache()

    def no_letsfg(*a, **k):
        raise AssertionError("the details popup must not call LetsFG")

    monkeypatch.setattr(letsfg_rest, "_request", no_letsfg)
    yield server.Api()
    ops_db.engine().dispose()
    details.clear_cache()


def call(api, path, user=None, query=None, client="10.0.0.1"):
    body = dict(query or {})
    if user:
        body["user"] = user
    return api.handle("GET", path, body, {}, client)


def ok(result, status=200):
    code, payload = result
    assert code == status, payload
    return payload


def found(searched_at=None):
    hotels = [{**HOTEL, "offers": [FLEX, CHEAP]}, {**OTHER, "offers": [CHEAP]}]
    # LetsFG's answer, read as plan/steps.stays reads it (ops/supplier/letsfg_hotels).
    read = [letsfg_hotels._hotel(h, city={}, searched_at=0, currency="INR") for h in hotels]
    return {
        "city": {"city_id": 119805, "city_name": "Goa, Goa, India"},
        "rates": steps._rates(read),
        "rooms": {h.hotel_id: steps.room_options(h.rates) for h in read},
        "searched_at": searched_at or int(time.time()) - 60,
        "currency": "INR",
    }


def planner_trip(searched_at=None, status=plan_store.PLANNED, with_rooms=True):
    f = found(searched_at)
    if not with_rooms:
        f.pop("rooms")
    t = plan_store.create(OWNER, "Goa for two")
    u = {"start_date": "2027-01-15", "end_date": "2027-01-17", "pax": 2, "destination_city": "Goa"}
    stay = steps.stay_view(f["rates"][0], u, f["searched_at"])
    plan = {
        "trip": {"from": "Mumbai", "to": "Goa", "start": "2027-01-15", "end": "2027-01-17", "pax": 2},
        "currency": "INR",
        "flights": {"chosen": None, "alternatives": []},
        "stay": stay,
        "days": [],
    }
    state = {"understanding": u, "stay": {"found": f, "public": stay, "rate": f["rates"][0]}}
    plan_store.update(t["id"], status=status, plan=plan, state=state)
    return t["id"]


def url(hotel_id="1197806"):
    return f"/api/hotels/{hotel_id}/details"


# --- planner -------------------------------------------------------------------------------------


def test_plan_details_success_normalized_shape(api):
    plan_id = planner_trip()
    d = ok(call(api, url(), OWNER, {"plan": plan_id}))
    assert d["hotel_id"] == "1197806" and d["name"] == "Ramada by Wyndham Goa Arpora"
    assert d["stars"] == 4 and d["lat"] == 15.5605 and d["lng"] == 73.7707
    assert d["address"] == "No 18 1, Bardez Goa 403516, Arpora, India"
    assert d["photos"] == HOTEL["images"][:2]  # only https photos
    assert [a["label"] for a in d["amenities"]] == ["Wi-Fi", "Swimming pool", "Spa"]
    assert [r["name"] for r in d["rooms"]] == ["Deluxe room with balcony", "De Luxe - Pool View"]
    cheap, flex = d["rooms"]
    assert cheap["price_total"] == 6540.22 and cheap["cancellation_terms"] == "Non-Refundable"
    assert cheap["beds"] == "1 x King bed" and cheap["refundable"] is False
    assert flex["refundable"] is True and flex["cancellation_terms"].startswith(
        "Free cancellation until 2027-01-11"
    )
    assert d["reviews"] == {"score": 4.8, "scale": 5, "count": 3053, "source": "Google", "highlights": []}
    assert d["check_in_date"] == "2027-01-15" and d["nights"] == 2
    assert d["price_as_of"]
    # Booking ids never reach the page.
    assert "sess-1" not in str(d) and "combination_id" not in str(d)


def test_plan_details_missing_phone_and_times_are_named(api):
    d = ok(call(api, url(), OWNER, {"plan": planner_trip()}))
    assert d["phone"] is None and d["check_in_time"] is None and d["check_out_time"] is None
    assert {"phone", "check_in_time", "check_out_time", "review_highlights"} <= set(d["missing"])
    assert "rooms" not in d["missing"] and "photos" not in d["missing"]


def test_phone_lookup_hook_fills_the_phone(api, monkeypatch):
    monkeypatch.setattr(details, "PHONE_LOOKUP", lambda h: "+91 832 123 4567")
    d = ok(call(api, url(), OWNER, {"plan": planner_trip()}))
    assert d["phone"] == "+91 832 123 4567" and "phone" not in d["missing"]


def test_partial_hotel_data_is_null_not_blank(api):
    d = ok(call(api, url("6267836"), OWNER, {"plan": planner_trip()}))
    assert d["address"] is None and d["photos"] == [] and d["amenities"] == []
    assert d["reviews"]["score"] is None and d["reviews"]["source"] is None
    assert {"address", "photos", "amenities", "review_score", "phone"} <= set(d["missing"])


def test_cache_hit_does_not_rebuild(api, monkeypatch):
    plan_id = planner_trip()
    built = []
    real = details.normalize
    monkeypatch.setattr(details, "normalize", lambda *a, **k: built.append(1) or real(*a, **k))
    first = ok(call(api, url(), OWNER, {"plan": plan_id}))
    second = ok(call(api, url(), OWNER, {"plan": plan_id}))
    assert first == second and len(built) == 1
    # Past the cache time it is built again.
    monkeypatch.setattr(details, "CACHE_SECONDS", 0)
    ok(call(api, url(), OWNER, {"plan": plan_id}))
    assert len(built) == 2


def test_expired_search_is_410(api):
    plan_id = planner_trip(searched_at=int(time.time()) - details.SEARCH_TTL_SECONDS - 60)
    code, body = call(api, url(), OWNER, {"plan": plan_id})
    assert code == 410 and body["code"] == "search_expired"
    assert "search again" in body["error"]


def test_booked_plan_still_shows_details_after_the_hold(api):
    plan_id = planner_trip(searched_at=int(time.time()) - 2 * 86400, status=plan_store.BOOKED)
    assert ok(call(api, url(), OWNER, {"plan": plan_id}))["name"].startswith("Ramada")


def test_old_plan_without_rooms_and_chosen_stay_alias(api):
    plan_id = planner_trip(with_rooms=False)
    d = ok(call(api, url("stay"), OWNER, {"plan": plan_id}))
    assert d["hotel_id"] == "1197806" and [r["name"] for r in d["rooms"]] == ["Deluxe room with balcony"]


def test_hotel_not_in_plan_is_404_and_browser_data_is_ignored(api):
    plan_id = planner_trip()
    code, _ = call(api, url("999"), OWNER, {"plan": plan_id, "name": "Fake", "phone": "123"})
    assert code == 404
    d = ok(call(api, url(), OWNER, {"plan": plan_id, "name": "Fake", "phone": "123"}))
    assert d["name"] != "Fake" and d["phone"] is None


def test_plan_needs_sign_in_and_one_source(api):
    plan_id = planner_trip()
    assert call(api, url(), None, {"plan": plan_id})[0] == 401
    assert call(api, url(), OWNER, {})[0] == 400
    assert call(api, url(), OWNER, {"plan": plan_id, "trip": "abcdefgh"})[0] == 400
    assert call(api, url(), OWNER, {"plan": "../etc"})[0] == 400
    assert call(api, url(), OWNER, {"plan": "nope-nope"})[0] == 404


def test_stay_view_carries_hotel_id(api):
    f = found()
    assert (
        steps.stay_view(
            f["rates"][0], {"start_date": "2027-01-15", "end_date": "2027-01-17"}, f["searched_at"]
        )["hotelId"]
        == "1197806"
    )


def test_stays_step_keeps_every_room(monkeypatch):
    monkeypatch.setattr(letsfg_rest, "hotel_city", lambda name: {"city_id": 1, "city_name": name})
    monkeypatch.setattr(
        letsfg_rest,
        "search_hotels",
        lambda *a, **k: {"status": "ok", "hotels": [{**HOTEL, "offers": [FLEX, CHEAP]}],
                         "currency": "INR", "searched_at": 1},
    )  # fmt: skip
    out = steps.stays(
        {"destination_city": "Goa", "start_date": "2027-01-15", "end_date": "2027-01-17", "pax": 2}
    )
    rooms = out["rooms"]["1197806"]
    assert [r["price"] for r in rooms] == [6540.22, 8032.3]
    assert all("session_id" not in r and "combination_id_v2" not in r for r in rooms)


# --- saved trips and share links -------------------------------------------------------------------


def saved_trip(api):
    plan_id = planner_trip()
    code, trip = api.handle("POST", "/api/trips", {"from_plan": plan_id, "user": OWNER}, {}, "10.0.0.1")
    assert code == 201, trip
    return trip


def share(api, trip_id):
    code, link = api.handle("POST", f"/api/trips/{trip_id}/share", {"user": OWNER}, {}, "10.0.0.1")
    assert code == 201, link
    return link["token"]


def test_trip_items_and_preview_carry_hotel_id(api):
    trip = saved_trip(api)
    hotel = next(i for i in trip["items"] if i["type"] == "hotel")
    assert hotel["hotel_id"] == "1197806"
    assert all(i["hotel_id"] is None for i in trip["items"] if i["type"] != "hotel")
    preview = ok(api.handle("GET", f"/api/join/{share(api, trip['id'])}", {}, {}, "10.0.0.2"))
    items = [i for d in preview["days"] for i in d["items"]]
    assert next(i for i in items if i["type"] == "hotel")["hotel_id"] == "1197806"


def test_trip_member_sees_details_outsider_is_403(api):
    trip = saved_trip(api)
    d = ok(call(api, url(), OWNER, {"trip": trip["id"]}))
    assert d["name"].startswith("Ramada") and d["check_in_date"] == "2027-01-15"
    assert d["price_as_of"] and d["phone"] is None
    code, body = call(api, url(), OUTSIDER, {"trip": trip["id"]})
    assert code == 403 and body["code"] == "not_member"
    # A joined viewer may look.
    token = share(api, trip["id"])
    ok(api.handle("POST", f"/api/join/{token}", {"user": VIEWER}, {}, "10.0.0.3"))
    assert ok(call(api, url(), VIEWER, {"trip": trip["id"]}))["hotel_id"] == "1197806"


def test_share_token_opens_details_without_sign_in(api):
    trip = saved_trip(api)
    token = share(api, trip["id"])
    d = ok(call(api, url(), None, {"token": token}))
    assert d["name"].startswith("Ramada")
    assert call(api, url(), None, {"token": "not-a-real-token"})[0] == 404
    assert call(api, url("6267836"), None, {"token": token})[0] == 404  # in the search, not the trip


def test_revoked_link_is_refused(api):
    trip = saved_trip(api)
    token = share(api, trip["id"])
    ok(api.handle("DELETE", f"/api/trips/{trip['id']}/share/{token}", {"user": OWNER}, {}, "10.0.0.1"))
    code, _ = call(api, url(), None, {"token": token})
    assert code in (403, 404, 410)


def test_share_token_is_rate_limited(api):
    trip = saved_trip(api)
    token = share(api, trip["id"])
    codes = [call(api, url(), None, {"token": token}, client="10.9.9.9")[0] for _ in range(35)]
    assert codes[0] == 200 and codes[-1] == 429
