"""Only travel admins may book more than one ticket; everyone else is warned."""

from __future__ import annotations

from traveldesk import config
from traveldesk.booking import ticket_policy
from traveldesk.slack import app as bot_app
from traveldesk.web.searches import Search

ADMIN, EMP = "UADMIN1", "UEMP1"


def _admins(monkeypatch):
    monkeypatch.setattr(config, "TRAVEL_ADMINS", [ADMIN])


def test_one_ticket_needs_no_warning(monkeypatch):
    _admins(monkeypatch)
    assert ticket_policy.multi_ticket_warning(EMP, 1) is None
    assert ticket_policy.multi_ticket_warning(EMP, None) is None


def test_non_admin_is_told_only_admins_book_multiple_tickets(monkeypatch):
    _admins(monkeypatch)
    w = ticket_policy.multi_ticket_warning(EMP, 2)
    assert "2 tickets" in w and "only book your own ticket" in w and "only for travel admins" in w
    assert f"<@{ADMIN}>" in ticket_policy.multi_ticket_warning(EMP, 2, slack=True)


def test_admin_is_pointed_to_the_group_flow(monkeypatch):
    _admins(monkeypatch)
    w = ticket_policy.multi_ticket_warning(ADMIN, 3)
    assert "3 tickets" in w and "Add travellers" in w and "only for travel admins" not in w
    assert "@mention each traveller" in ticket_policy.multi_ticket_warning(ADMIN, 3, slack=True)


def test_slack_card_carries_the_warning(monkeypatch):
    _admins(monkeypatch)
    picked = {"summary": "DEL→BOM", "price": 5000, "currency": "INR", "passengers_requested": 2}
    blocks = bot_app._confirm_blocks(1, EMP, "2 tickets DEL to BOM", picked, {"given_name": "Test"})
    text = " ".join(b.get("text", {}).get("text", "") for b in blocks if b["type"] == "section")
    assert "only for travel admins" in text


def test_web_search_carries_the_warning(monkeypatch):
    _admins(monkeypatch)
    job = Search(id="s", user=EMP, text="2 tickets", status="need_info", route={"passengers": 2})
    assert "only for travel admins" in job.to_json()["ticket_warning"]
    job.route = {"passengers": 1}
    assert job.to_json()["ticket_warning"] is None
