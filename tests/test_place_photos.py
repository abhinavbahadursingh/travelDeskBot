"""GET /api/places/photos (web/places_api.py, clients/open_data.place_info): the place popup's
sample photos and short description. Wikipedia is stubbed: no network."""

from __future__ import annotations

import pytest

from traveldesk.clients import open_data
from traveldesk.web import places_api, server


def _file(name, mime="image/jpeg", w=1600, h=1000):
    return {
        "title": "File:" + name,
        "imageinfo": [
            {
                "mime": mime,
                "width": w,
                "height": h,
                "url": "https://upload.example/" + name,
                "thumburl": "https://thumb.example/" + name,
                "descriptionurl": "https://commons.example/" + name,
            }
        ],
    }


def _fake_wiki(monkeypatch, articles: dict, search_hits=(), fail=False, lead=None, extract="A fort."):
    """articles: {title: [file names]}."""
    open_data._photo_cache.clear()
    seen = []

    def fake_get(name, url, params):
        seen.append(params.get("titles") or "search:" + params.get("srsearch", ""))
        if fail:
            return None
        if params.get("list") == "search":
            return {"query": {"search": [{"title": t} for t in search_hits]}}
        t = params["titles"]
        if params.get("generator") == "images":
            return {"query": {"pages": [_file(f) for f in articles.get(t, [])]}}
        if t not in articles:
            return {"query": {"pages": [{"title": t, "missing": True}]}}
        return {
            "query": {
                "pages": [
                    {
                        "title": t,
                        "pageimage": lead,
                        "extract": extract,
                        "fullurl": "https://en.wikipedia.org/wiki/" + t,
                    }
                ]
            }
        }

    monkeypatch.setattr(open_data, "_get", fake_get)
    places_api.PER_CLIENT.reset()
    return seen


def _api():
    return server.Api.__new__(server.Api)


FILES = ["Fort_gate.jpg", "Fort_main.jpg"]


def test_photos_lead_first_with_summary_and_article(monkeypatch):
    _fake_wiki(
        monkeypatch,
        {"Aguada Fort": FILES},
        lead="Fort_main.jpg",
        extract="Fort Aguada is a fort. It has a lighthouse.",
    )
    status, out = _api().handle("GET", "/api/places/photos", {"title": "Aguada Fort"}, None, "1.2.3.4")
    assert status == 200
    assert out["source"] == "Wikipedia"
    assert [p["caption"] for p in out["photos"]] == ["Fort main", "Fort gate"]
    assert out["photos"][0]["url"] == "https://thumb.example/Fort_main.jpg"
    assert out["summary"] == "Fort Aguada is a fort. It has a lighthouse."
    assert out["article"] == "https://en.wikipedia.org/wiki/Aguada Fort"


def test_skips_maps_icons_svg_and_tiny(monkeypatch):
    open_data._photo_cache.clear()

    def fake_get(name, url, params):
        if params.get("generator") == "images":
            return {"query": {"pages": [
                _file("Fort.jpg"),
                _file("India_location_map.png", "image/png"),
                _file("Commons-logo.svg", "image/svg+xml"),
                _file("Tiny.jpg", w=120, h=90),
            ]}}  # fmt: skip
        return {"query": {"pages": [{"title": params["titles"]}]}}

    monkeypatch.setattr(open_data, "_get", fake_get)
    assert [p["caption"] for p in open_data.place_photos("Fort")] == ["Fort"]


def test_long_summary_cut_at_a_sentence():
    text = ("This is a sentence about the fort. " * 30).strip()
    out = open_data._summary(text)
    assert len(out) <= open_data.SUMMARY_CHARS and out.endswith(".")
    assert open_data._summary("") is None


def test_cached(monkeypatch):
    seen = _fake_wiki(monkeypatch, {"Aguada Fort": FILES})
    open_data.place_info("Aguada Fort")
    open_data.place_info("aguada  fort ")
    assert len(seen) == 2  # one lookup (two Wikipedia calls), then the cache


def test_itinerary_line_uses_the_place_name_in_it(monkeypatch):
    seen = _fake_wiki(monkeypatch, {"Fort Aguada": ["Aguada.jpg"], "Basilica of Bom Jesus": ["Bom.jpg"]})
    assert [p["caption"] for p in open_data.place_photos("Sunset at Fort Aguada")] == ["Aguada"]
    assert [p["caption"] for p in open_data.place_photos("Visit the Basilica of Bom Jesus")] == ["Bom"]
    assert not any(s.startswith("search:") for s in seen)


def test_search_hit_only_when_its_title_is_in_the_text(monkeypatch):
    _fake_wiki(
        monkeypatch,
        {"Bom Jesus": ["Brazil.jpg"], "Old Goa": ["OldGoa.jpg"]},
        search_hits=["Bom Jesus", "Old Goa"],
    )
    assert open_data.place_photos("Churches of Old Goa")[0]["caption"] == "OldGoa"
    _fake_wiki(monkeypatch, {"Mumbai": ["Mumbai.jpg"]}, search_hits=["Mumbai"])
    assert open_data.place_info("Dinner at a beach shack") == {"photos": [], "summary": None, "article": None}


def test_failed_lookup_not_cached(monkeypatch):
    _fake_wiki(monkeypatch, {}, fail=True)
    assert open_data.place_photos("Sunset at Fort Aguada") == []
    assert open_data._photo_cache == {}


@pytest.mark.parametrize("title", ["", "   ", "a" * 201, "Fort|x", "<script>"])
def test_bad_title(monkeypatch, title):
    _fake_wiki(monkeypatch, {})
    status, out = _api().handle("GET", "/api/places/photos", {"title": title}, None, "1.2.3.4")
    assert status == 400 and out["field"] == "title"


def test_rate_limited(monkeypatch):
    _fake_wiki(monkeypatch, {"Aguada Fort": FILES})
    for _ in range(places_api.PER_CLIENT.limit):
        _api().handle("GET", "/api/places/photos", {"title": "Aguada Fort"}, None, "9.9.9.9")
    status, out = _api().handle("GET", "/api/places/photos", {"title": "Aguada Fort"}, None, "9.9.9.9")
    assert status == 429 and out["code"] == "rate_limited"


def test_other_paths_404(monkeypatch):
    _fake_wiki(monkeypatch, {})
    assert _api().handle("POST", "/api/places/photos", {"title": "x"}, None, "1")[0] == 404
