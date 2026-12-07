"""Packages: the table (migration 0008), filters, seasons, the seed and /api/packages.

No live call anywhere: the planner's start is replaced where a package is planned.
"""

from __future__ import annotations

from datetime import date

import pytest

from traveldesk import packages
from traveldesk.packages_seed import SEED

DEC = date(2026, 12, 7)  # Char Dham is shut
JUN = date(2027, 6, 10)  # Char Dham is open


@pytest.fixture
def seeded(ops_session):
    for item in SEED:
        packages.upsert(item)
    return ops_session


def _slugs(items):
    return {p["slug"] for p in items}


CHAR_DHAM = next(i for i in SEED if i["slug"] == "char-dham-yatra")


@pytest.fixture
def char_dham_on(seeded):
    """Char Dham is seeded inactive (needs multi-city planner); its season logic is still
    tested with it switched on."""
    packages.upsert({**CHAR_DHAM, "is_active": True})
    return seeded


def test_seed_has_the_five_pilgrimages_and_no_prices(seeded):
    assert {i["destination"] for i in SEED} == {"Varanasi", "Tirupati", "Amritsar", "Shirdi", "Char Dham"}
    found = packages.search(today=JUN)
    every = found["packages"] + found["upcoming"]
    assert {p["destination"] for p in every} == {"Varanasi", "Tirupati", "Amritsar", "Shirdi"}
    assert all(p["type"] == "pilgrimage" for p in every)
    for p in every:
        text = repr(p).lower()
        assert "price" not in text and "₹" not in text and "fare" not in text


def test_upsert_creates_then_updates_by_slug(ops_session):
    item = dict(SEED[0])
    assert packages.upsert(item) == (item["slug"], True)
    assert packages.upsert({**item, "nights": 3}) == (item["slug"], False)
    assert packages.get(item["slug"])["nights"] == 3
    assert len(packages.search()["packages"] + packages.search()["upcoming"]) == 1
    assert packages.delete(item["slug"]) and packages.get(item["slug"]) is None
    assert not packages.delete(item["slug"])


def test_char_dham_is_kept_but_not_offered(seeded):
    assert CHAR_DHAM["is_active"] is False
    assert packages.get("char-dham-yatra", today=JUN) is None
    assert "char-dham-yatra" not in _slugs(packages.search(month=5, today=DEC)["packages"])
    with pytest.raises(packages.PackageError):
        packages.for_planner("char-dham-yatra")


def test_inactive_packages_are_hidden(seeded):
    packages.upsert({**SEED[0], "is_active": False})
    assert SEED[0]["slug"] not in _slugs(packages.search(today=JUN)["packages"])
    assert packages.get(SEED[0]["slug"]) is None


def test_filters_by_type_tags_and_destination(seeded):
    assert packages.search(type="holiday", today=JUN)["packages"] == []
    assert len(packages.search(type="pilgrimage", today=JUN)["packages"]) == 4
    # every tag must match, from any group, any case
    got = packages.search(tags=["Ganga aarti", "boat ride"], today=JUN)["packages"]
    assert _slugs(got) == {"varanasi-kashi-vishwanath-ganga-aarti"}
    assert _slugs(packages.search(tags=["langar"], today=JUN)["packages"]) == {"amritsar-golden-temple"}
    assert packages.search(tags=["langar", "boat ride"], today=JUN)["packages"] == []
    assert packages.search(destination="char dham", today=JUN)["packages"] == []  # inactive
    assert _slugs(packages.search(destination="Shirdi", today=JUN)["packages"]) == {"shirdi-sai-baba"}
    chips = packages.search(today=JUN)["tags"]
    assert "vegetarian" in chips["meal_plan"] and "high altitude" not in chips["accessibility"]


def test_char_dham_is_hidden_out_of_season_with_its_opening_month(char_dham_on):
    found = packages.search(today=DEC)
    assert "char-dham-yatra" not in _slugs(found["packages"])
    [up] = found["upcoming"]
    assert up["slug"] == "char-dham-yatra"
    assert up["season"] == {"open": "2027-05-01", "close": "2027-11-10", "inSeason": False, "opensIn": "May"}
    assert packages.get("char-dham-yatra", today=DEC)["season"]["opensIn"] == "May"
    assert "char-dham-yatra" in _slugs(packages.search(today=JUN)["packages"])


def test_month_filter_uses_the_season_and_puts_best_months_first(char_dham_on):
    may = packages.search(month=5, today=DEC)
    assert "char-dham-yatra" in _slugs(may["packages"]) and may["upcoming"] == []
    assert may["packages"][0]["slug"] == "char-dham-yatra"  # the only one whose best months include May
    dec = packages.search(month=12, today=JUN)
    assert _slugs(dec["upcoming"]) == {"char-dham-yatra"}
    assert all(12 in p["bestMonths"] for p in dec["packages"])


def test_best_time_reads_as_a_range():
    assert packages._month_range([10, 11, 12, 1, 2, 3]) == "Oct–Mar"
    assert packages._month_range([5, 6, 9, 10]) == "May, Jun, Sep, Oct"
    assert packages._month_range([11, 12, 1]) == "Nov–Jan"
    assert packages._month_range(list(range(1, 13))) == "All year"
    assert packages._month_range([]) == ""


def test_the_planner_gets_the_slugs_request_and_settings_not_stuffed_text(seeded):
    v = packages.for_planner("varanasi-kashi-vishwanath-ganga-aarti")
    item = next(i for i in SEED if i["slug"] == v["slug"])
    assert v["request"] == item["planner_request"] and v["settings"] == item["planner_settings"]
    assert "planText" not in packages.get(v["slug"])
    # the traveller's words come first; the package's request after, marked as the fallback
    own, pkg = packages.conversation(v, "From Delhi, 12–14 Feb, two of us, a budget hotel")
    assert own == "From Delhi, 12–14 Feb, two of us, a budget hotel"
    assert item["planner_request"].rstrip(".") in pkg and "traveller's words win" in pkg
    assert "Stay near" not in pkg and "vegetarian" not in pkg  # settings are not stuffed in
    [only] = packages.conversation(v, "  ")
    assert "traveller's words win" not in only
    with pytest.raises(packages.PackageError):
        packages.for_planner("nowhere")


def _reading(**over):
    return {"stay_near": "", "stay_style": "any", "pace": "balanced", "diet": "", "flight_pref": "best",
            "purpose": "", "activities": ["shopping"], "facts": []} | over  # fmt: skip


def test_settings_fill_only_what_the_traveller_left_open():
    settings = {"stay_near": "the ghats", "stay_style": "mid", "pace": "relaxed", "food": "vegetarian",
                "activities": ["Ganga aarti", "Shopping"]}  # fmt: skip
    u = packages.apply_settings(_reading(), settings)
    assert (u["stay_near"], u["stay_style"], u["pace"], u["diet"]) == (
        "the ghats",
        "mid",
        "relaxed",
        "vegetarian",
    )
    assert u["activities"] == ["shopping", "Ganga aarti"]  # added, not replaced, no repeat
    said = [
        {"key": "stay", "label": "Budget hotel", "said": True},
        {"key": "pace", "label": "Packed", "said": True},
    ]
    u = packages.apply_settings(_reading(stay_style="budget", pace="packed", facts=said), settings)
    assert (u["stay_style"], u["pace"]) == ("budget", "packed")  # the traveller's words win
    assert u["diet"] == "vegetarian"  # what they didn't say still comes from the package
    # a fact the model guessed (said=False) doesn't block the package
    guessed = [{"key": "pace", "label": "Balanced", "said": False}]
    assert packages.apply_settings(_reading(facts=guessed), settings)["pace"] == "relaxed"


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"slug": "Bad Slug"}, "slug"),
        ({"type": "cruise"}, "type"),
        ({"nights": 0}, "nights"),
        ({"best_months": [13]}, "best_months"),
        ({"tags": {"colour": ["red"]}}, "tags"),
        ({"seasonal_open": "2027-05-01"}, "seasonal_open"),
        ({"seasonal_open": "2027-06-01", "seasonal_close": "2027-05-01"}, "seasonal_close"),
        ({"planner_settings": {"price": 5000}}, "planner_settings"),
        ({"planner_settings": {"stay_style": "palace"}}, "planner_settings.stay_style"),
        ({"planner_request": "x" * (packages.MAX_REQUEST + 1)}, "planner_request"),
    ],
)
def test_bad_package_data_is_refused(change, field):
    with pytest.raises(packages.PackageError) as e:
        packages.validate({**SEED[0], **change})
    assert e.value.field == field


# --- /api/packages ----------------------------------------------------------------------


@pytest.fixture
def api(seeded):
    from traveldesk.web.server import Api

    return Api(searches=object())


def test_api_lists_with_filters(api, char_dham_on, monkeypatch):
    monkeypatch.setattr(packages, "_today", lambda: DEC)
    status, body = api.handle("GET", "/api/packages", {"type": "pilgrimage", "tags": "langar"})
    assert status == 200 and _slugs(body["packages"]) == {"amritsar-golden-temple"}
    status, body = api.handle("GET", "/api/packages", {"month": "5", "destination": "char-dham"})
    assert status == 200 and _slugs(body["packages"]) == {"char-dham-yatra"}
    status, body = api.handle("GET", "/api/packages", {})
    assert _slugs(body["upcoming"]) == {"char-dham-yatra"}


def test_api_refuses_bad_filters(api):
    assert api.handle("GET", "/api/packages", {"month": "13"})[0] == 400
    assert api.handle("GET", "/api/packages", {"month": "may"})[0] == 400
    assert api.handle("GET", "/api/packages", {"type": "cruise"})[0] == 400


def test_api_gets_one_package_or_404(api):
    status, body = api.handle("GET", "/api/packages/shirdi-sai-baba", {})
    assert status == 200 and body["destinationSlug"] == "shirdi" and body["plannerRequest"]
    assert api.handle("GET", "/api/packages/nowhere", {})[0] == 404


def test_every_package_opens_the_planner_by_slug(api, monkeypatch):
    """What /plan sends after "Plan this trip": {text, package_slug}, through the existing
    /api/plan route to the existing planner start (mocked: no model or LetsFG call)."""
    from traveldesk.plan import service
    from traveldesk.web import booking

    started = []
    monkeypatch.setattr(booking, "require_traveller", lambda user: None)
    monkeypatch.setattr(service, "start", lambda user, text, package=None: started.append((text, package))
                        or {"tripId": "T1"})  # fmt: skip
    active = [i for i in SEED if i.get("is_active", True)]
    for item in active:
        status, body = api.handle(
            "POST", "/api/plan", {"user": "U1", "text": "", "package_slug": item["slug"]}
        )
        assert (status, body) == (202, {"tripId": "T1"})
    assert [p["slug"] for _, p in started] == [i["slug"] for i in active]
    assert all(p["request"] == i["planner_request"] for (_, p), i in zip(started, active, strict=True))
    started.clear()
    api.handle(
        "POST", "/api/plan", {"user": "U1", "text": "From Pune in March", "package_slug": "shirdi-sai-baba"}
    )
    assert started[0][0] == "From Pune in March"
    status, body = api.handle(
        "POST", "/api/plan", {"user": "U1", "text": "", "package_slug": "char-dham-yatra"}
    )
    assert status == 404  # inactive


def test_seed_script_loads_and_lists(ops_session, capsys):
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts" / "seed_packages.py"
    spec = importlib.util.spec_from_file_location("seed_packages", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main([]) == 0
    assert capsys.readouterr().out.count("Created ") == 5
    assert mod.main([]) == 0
    assert capsys.readouterr().out.count("Updated ") == 5
    assert mod.main(["--list"]) == 0
    assert "char-dham-yatra" in capsys.readouterr().out.split("(inactive)")[0]
    assert mod.main(["--delete", "shirdi-sai-baba"]) == 0
    assert mod.main(["--delete", "shirdi-sai-baba"]) == 1
