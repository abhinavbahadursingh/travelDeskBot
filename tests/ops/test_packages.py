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


def test_seed_has_the_five_pilgrimages_and_no_prices(seeded):
    found = packages.search(today=JUN)
    every = found["packages"] + found["upcoming"]
    assert {p["destination"] for p in every} == {"Varanasi", "Tirupati", "Amritsar", "Shirdi", "Char Dham"}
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


def test_inactive_packages_are_hidden(seeded):
    packages.upsert({**SEED[0], "is_active": False})
    assert SEED[0]["slug"] not in _slugs(packages.search(today=JUN)["packages"])
    assert packages.get(SEED[0]["slug"]) is None


def test_filters_by_type_tags_and_destination(seeded):
    assert packages.search(type="holiday", today=JUN)["packages"] == []
    assert len(packages.search(type="pilgrimage", today=JUN)["packages"]) == 5
    # every tag must match, from any group, any case
    got = packages.search(tags=["Ganga aarti", "boat ride"], today=JUN)["packages"]
    assert _slugs(got) == {"varanasi-kashi-vishwanath-ganga-aarti"}
    assert _slugs(packages.search(tags=["langar"], today=JUN)["packages"]) == {"amritsar-golden-temple"}
    assert packages.search(tags=["langar", "boat ride"], today=JUN)["packages"] == []
    assert _slugs(packages.search(destination="char dham", today=JUN)["packages"]) == {"char-dham-yatra"}
    assert _slugs(packages.search(destination="Shirdi", today=JUN)["packages"]) == {"shirdi-sai-baba"}
    chips = packages.search(today=JUN)["tags"]
    assert "vegetarian" in chips["meal_plan"] and "high altitude" in chips["accessibility"]


def test_char_dham_is_hidden_out_of_season_with_its_opening_month(seeded):
    found = packages.search(today=DEC)
    assert "char-dham-yatra" not in _slugs(found["packages"])
    [up] = found["upcoming"]
    assert up["slug"] == "char-dham-yatra"
    assert up["season"] == {"open": "2027-05-01", "close": "2027-11-10", "inSeason": False, "opensIn": "May"}
    assert packages.get("char-dham-yatra", today=DEC)["season"]["opensIn"] == "May"
    assert "char-dham-yatra" in _slugs(packages.search(today=JUN)["packages"])


def test_month_filter_uses_the_season_and_puts_best_months_first(seeded):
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


def test_plan_text_fits_the_planner_and_carries_the_settings(seeded):
    from traveldesk.plan import service

    for item in SEED:
        p = packages.get(item["slug"], today=JUN)
        assert p["planText"].startswith(item["planner_request"])
        assert len(p["planText"]) <= packages.MAX_PLAN_TEXT <= 300 - 90  # room left in the /plan box
        assert service._text(p["planText"]) == p["planText"]  # the planner takes it as it is
    v = packages.get("varanasi-kashi-vishwanath-ganga-aarti")["planText"]
    assert "Stay near the ghats." in v and "Food: vegetarian." in v
    assert "Relaxed pace." in v and "Mid-range stay." in v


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
        ({"planner_request": "x" * 400}, "planner_request"),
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


def test_api_lists_with_filters(api, monkeypatch):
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
    assert status == 200 and body["destinationSlug"] == "shirdi" and body["planText"]
    assert api.handle("GET", "/api/packages/nowhere", {})[0] == 404


def test_every_package_opens_the_planner_with_its_text(api, monkeypatch):
    """What /plan sends after "Plan this trip": the package's planText, through the existing
    /api/plan route to the existing planner start (mocked: no model or LetsFG call)."""
    from traveldesk.plan import service
    from traveldesk.web import booking

    started = []
    monkeypatch.setattr(booking, "require_traveller", lambda user: None)
    monkeypatch.setattr(service, "start", lambda user, text: started.append(text) or {"tripId": "T1"})
    for item in SEED:
        _, p = api.handle("GET", f"/api/packages/{item['slug']}", {})
        status, body = api.handle("POST", "/api/plan", {"user": "U1", "text": p["planText"]})
        assert (status, body) == (202, {"tripId": "T1"})
    assert started == [packages.get(i["slug"])["planText"] for i in SEED]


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
    assert "char-dham-yatra" in capsys.readouterr().out
    assert mod.main(["--delete", "shirdi-sai-baba"]) == 0
    assert mod.main(["--delete", "shirdi-sai-baba"]) == 1
