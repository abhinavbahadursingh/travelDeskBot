"""Travellers, and the web's ways into the booking flow:

  * send_to_slack     — post the standard Slack card; confirm in Slack or on the page
  * confirm_and_book  — confirm and book on the page; it stays there (no Slack to the traveller)
  * confirm_on_web    — confirm on the page a request already sent to Slack
  * booking_status    — what the page polls: stage, payment link, PNR / ticket

Confirming only marks the row `web_confirmed`; the Slack bot books it within
seconds exactly as after a Slack Confirm click (slack/app.py start_web_confirmed).
A confirm_and_book row is marked confirmed_via=web_only, so the bot sends the
traveller nothing in Slack; its payment link and ticket are read here instead.
"""

from __future__ import annotations

import json
import logging

from traveldesk import config
from traveldesk.booking import ticket_policy, traveller_profile
from traveldesk.policy import guard as policy_guard
from traveldesk.policy import picks as policy_picks
from traveldesk.policy import service as policy_service
from traveldesk.storage import db
from traveldesk.web import offers as offer_logic
from traveldesk.web import passenger, slack_out, user_auth
from traveldesk.web.errors import BookingError
from traveldesk.web.searches import Search

__all__ = [
    "BookingError",
    "book_group",
    "booking_status",
    "confirm_and_book",
    "submit_documents",
    "confirm_on_web",
    "require_traveller",
    "return_leg_action",
    "send_to_slack",
    "travellers",
]

log = logging.getLogger("traveldesk.web.booking")


def _name(profile: dict, user: str) -> str:
    return " ".join(p for p in (profile.get("given_name"), profile.get("family_name")) if p) or user


def travellers() -> list[dict]:
    """Everyone in travellers.json: Slack ID, name, and whether their profile can
    search (field names only, never values)."""
    out = []
    for user, base in list(config.refresh_travellers().items()):
        check = traveller_profile.validate(traveller_profile.load(user), for_booking=False)
        out.append(
            {
                "id": user,
                "name": _name(base, user),
                # what the sign-in box is filled with: their Slack name (web/user_auth.py)
                "username": user_auth.username(user, base),
                "ready": check.ok,
                "problems": check.summary(),
                # yes/no only: the passport number never leaves the server
                "passport_on_file": bool(str(base.get("passport_number") or "").strip()),
                # travel admins may add other travellers to a booking (book_group)
                "admin": ticket_policy.is_admin(user),
            }
        )
    return sorted(out, key=lambda t: t["name"].lower())


def require_traveller(user: str) -> dict:
    """The same checks as a Slack request before it may search."""
    profile = traveller_profile.load(user) if user in config.refresh_travellers() else None
    if not profile:
        raise BookingError(403, "This person isn't set up in travellers.json.")
    check = traveller_profile.validate(profile, for_booking=False)
    if not check.ok:
        raise BookingError(422, f"Their travellers.json entry needs fixing first — {check.summary()}.")
    return profile


def _chosen(search: Search, offer_id: str, user: str) -> tuple[dict, dict]:
    """(profile, pick record) for a new request, after the checks a Slack request gets."""
    if search.user != user:
        raise BookingError(403, "This search belongs to someone else.")
    if search.status != "ok" or not search.search_id:
        raise BookingError(409, "This search has no flights to book.")
    split = search.is_split(offer_id)
    offer = search.split if split else search.offer(offer_id)
    if not offer:
        raise BookingError(404, "That flight isn't in this search any more.")
    profile = require_traveller(user)
    dup = db.recent_pending_for(user, search.text)
    if dup:
        raise BookingError(
            409, f"You already have a request in flight for this (#{dup['id']}, {dup['status']})."
        )
    if split:  # two one-way tickets: outbound first, then the return
        return profile, offer_logic.split_record(search.route, offer, offers_found=search.found)
    return profile, offer_logic.pick_record(search.route, search.search_id, offer, offers_found=search.found)


def _trip_columns(search: Search) -> dict:
    """The trip's columns on the booking row, and the hotel nights if asked (recorded
    only: no hotel is booked)."""
    t = search.route.get("trip") or {}
    out = {k: t.get(k) for k in ("trip_type", "return_date", "return_time_pref", "flex_days")} if t else {}
    if stay := search.hotel_stay():
        out |= {"hotel_check_in": stay["check_in"], "hotel_check_out": stay["check_out"]}
    return out


def _ready_to_book(user: str, profile: dict, picked: dict, details: dict | None) -> bool:
    """Save typed passenger details (if any), then insist the profile can book this
    trip: 409 with `needs` (the form) while details are missing. True if saved."""
    saved = False
    if details:
        profile = passenger.save(user, profile, picked, details)
        saved = True
    needs = passenger.form(profile, picked)
    if needs:
        raise BookingError(409, "Passenger details are needed to book this flight.", needs=needs)
    return saved


def send_to_slack(search: Search, offer_id: str, user: str, slack_client=None) -> int:
    """Create the request row and post the Slack confirmation card for the chosen offer."""
    profile, picked = _chosen(search, offer_id, user)
    slack_client = slack_client or slack_out.client()
    dm = slack_out.open_dm(slack_client, user)
    thread_ts = slack_out.post_intro(slack_client, dm, search.text)
    row_id, _key = db.new_request(user, search.text, config.AI_PROVIDER, thread_ts=thread_ts)
    db.update(
        row_id,
        status="awaiting_confirm",
        price=picked["price"],
        currency=picked["currency"],
        details=picked,
        **_trip_columns(search),
    )
    slack_out.post_card(
        slack_client, row_id, user, search.text, picked, dm, traveller_profile.public_view(profile)
    )
    log.info("web request #%s for %s sent to Slack for confirmation", row_id, user)
    return row_id


def _policy_check(picked: dict, user: str, reason) -> tuple[dict | None, str]:
    """The travel policy, checked now from the server's copy of the offer (policy/guard.py).
    Raises BookingError (409 policy_reason_required / 403 policy_blocked). (evaluation, reason)."""
    ev = policy_picks.evaluate(picked, user)
    reason = policy_guard.clean_reason(reason or picked.get("policy_reason"))
    policy_guard.check(ev, reason, what="This flight")
    return ev, reason


def _policy_record(row_id: int, user: str, picked: dict, ev: dict | None, reason: str) -> None:
    policy_service.record(
        ref_type="booking",
        ref_id=row_id,
        kind="flight",
        user=user,
        evaluation=ev,
        reason=reason if ev and ev["status"] != "in" else None,
        summary=policy_picks.summary(picked),
    )


def confirm_and_book(
    search: Search,
    offer_id: str,
    user: str,
    details: dict | None = None,
    slack_client=None,
    policy_reason: str | None = None,
) -> int:
    """Confirm the chosen flight on the page and keep it there: nothing goes to the
    traveller's Slack. The bot books it (marked WEB_ONLY) and the page follows it,
    payment link and ticket included, with booking_status().
    `policy_reason`: why an out-of-policy flight is needed (require_reason mode)."""
    del slack_client  # kept for callers; a web-only booking posts nothing to Slack
    profile, picked = _chosen(search, offer_id, user)
    _ready_to_book(user, profile, picked, details)
    ev, reason = _policy_check(picked, user, policy_reason)
    if reason and ev and ev["status"] == "out":
        picked["policy_reason"] = reason
    row_id, _key = db.new_request(user, search.text, config.AI_PROVIDER)
    db.update(
        row_id,
        status="awaiting_confirm",
        price=picked["price"],
        currency=picked["currency"],
        details=picked,
        **_trip_columns(search),
    )
    db.confirm_from_web(row_id, user, via=db.WEB_ONLY)  # the bot books rows in this state
    _policy_record(row_id, user, picked, ev, reason)
    log.info("web request #%s for %s confirmed on the web page (web only)", row_id, user)
    return row_id


def book_group(
    search: Search,
    offer_id: str,
    admin: str,
    members: list,
    slack_client=None,
    policy_reason: str | None = None,
) -> list[dict]:
    """A travel admin books the chosen flight for several travellers from travellers.json.

    Each traveller gets their own booking (one passenger each, like the Slack group
    flow), so one problem never blocks the rest:
      * details complete for this trip → booked now, web only (pay link / ticket on the page)
      * details missing → invited: the standard Slack confirmation card goes to them,
        and its Confirm asks for exactly what's missing (or they confirm on the web page)
      * not set up / already booking this trip → skipped, with the reason
    Returns one entry per traveller: {traveller, name, booking_id, state, message}."""
    if not ticket_policy.is_admin(admin):
        raise BookingError(403, "Only travel admins can book for other people.")
    if search.user != admin:
        raise BookingError(403, "This search belongs to someone else.")
    if search.status != "ok" or not search.search_id:
        raise BookingError(409, "This search has no flights to book.")
    if search.is_split(offer_id):
        raise BookingError(409, "Two separate tickets can't be booked for a group. Pick a round-trip fare.")
    offer = search.offer(offer_id)
    if not offer:
        raise BookingError(404, "That flight isn't in this search any more.")
    people = list(dict.fromkeys(str(m) for m in members or [] if m))
    if not people:
        raise BookingError(400, "Choose at least one traveller.")
    if len(people) > config.GROUP_MAX:  # GROUP_MAX in .env, shared with Slack group booking
        raise BookingError(400, f"Book at most {config.GROUP_MAX} travellers at once.")
    listed = config.refresh_travellers()
    unknown = [p for p in people if p not in listed]
    if unknown:
        raise BookingError(404, "Not in travellers.json: " + ", ".join(unknown))

    base = offer_logic.pick_record(search.route, search.search_id, offer, offers_found=search.found)
    admin_name = _name(listed.get(admin, {}), admin)
    # Travel policy per traveller (their own grade): a blocked traveller is skipped; a reason,
    # when one is needed, is asked for before anyone is booked.
    checks: dict[str, tuple[dict | None, str]] = {}
    blocked: dict[str, str] = {}
    for member in people:
        try:
            checks[member] = _policy_check({**base, "passengers_requested": 1}, member, policy_reason)
        except BookingError as e:
            if e.extra.get("code") != policy_guard.BLOCKED:
                raise
            blocked[member] = e.message
    out = []
    for member in people:
        name = _name(listed[member], member)
        entry = {"traveller": member, "name": name, "booking_id": None}
        if member in blocked:
            out.append({**entry, "state": "skipped", "message": blocked[member]})
            continue
        profile = traveller_profile.load(member)
        check = traveller_profile.validate(profile, for_booking=False) if profile else None
        if not check or not check.ok:
            out.append({**entry, "state": "skipped",
                        "message": "Their travellers.json entry needs fixing first"
                        + (f": {check.summary()}." if check else ".")})  # fmt: skip
            continue
        dup = db.recent_pending_for(member, search.text)
        if dup:
            out.append({**entry, "state": "skipped", "booking_id": dup["id"],
                        "message": f"Already has a request in flight for this (#{dup['id']}, {dup['status']})."})  # fmt: skip
            continue
        picked = {**base, "booked_by": admin, "passengers_requested": 1}
        ev, reason = checks[member]
        if reason and ev and ev["status"] == "out":
            picked["policy_reason"] = reason  # their own Confirm (Slack or page) won't ask again
        try:
            needs = passenger.form(profile, picked)
        except BookingError as e:  # only the admin can fix it (travellers.json / storage)
            out.append({**entry, "state": "skipped", "message": e.message})
            continue
        row_id, _key = db.new_request(member, search.text, config.AI_PROVIDER)
        db.update(
            row_id,
            status="awaiting_confirm",
            price=picked["price"],
            currency=picked["currency"],
            details=picked,
            **_trip_columns(search),
        )
        if needs is None:
            db.confirm_from_web(row_id, member, via=db.WEB_ONLY)
            _policy_record(row_id, member, picked, ev, reason)
            out.append({**entry, "booking_id": row_id, "state": "booking",
                        "message": "Booking now. The payment link appears here."})  # fmt: skip
        else:
            out.append({**entry, "booking_id": row_id, "state": "invited",
                        "message": _invite(row_id, member, admin_name, search.text, picked, profile, slack_client)})  # fmt: skip
    log.info(
        "group booking by %s for %s: %s",
        admin,
        ", ".join(people),
        ", ".join(f"{e['traveller']}={e['state']}" for e in out),
    )
    return out


def _invite(row_id, member, admin_name, text, picked, profile, slack_client) -> str:
    """Ask a traveller with missing details to confirm their seat: the standard Slack
    card (Confirm collects what's missing). Returns the line the admin sees."""
    try:
        slack_client = slack_client or slack_out.client()
        dm = slack_out.open_dm(slack_client, member)
        ts = slack_out.post_note(
            slack_client,
            dm,
            f":airplane: *{admin_name}* added you to a trip: *{text}*\n"
            "Confirm it below. You'll be asked only for the passenger details LetsFG still needs.",
        )
        db.update(row_id, slack_thread_ts=ts)
        slack_out.post_card(
            slack_client, row_id, member, text, picked, dm, traveller_profile.public_view(profile)
        )
        return "Invited: their details are missing, so they were sent the booking to confirm in Slack."
    except Exception as e:  # noqa: BLE001 — the row stays awaiting_confirm; they can confirm on the web
        log.warning("could not send group invite for #%s to %s: %s", row_id, member, type(e).__name__)
        return "Their details are missing and Slack couldn't reach them. They can confirm it on the web page."


def submit_documents(row_id: int, user: str, details: dict | None = None) -> dict:
    """LetsFG asked for more passenger details (need_documents). Without `details`:
    409 with `needs` (the form). With them: save encrypted and hand the row back to
    the bot, which retries the same flight (then payment link / ticket as usual)."""
    row = db.get(row_id)
    if not row:
        raise BookingError(404, "Booking not found.")
    if row["slack_user"] != user:
        raise BookingError(403, "Only the traveller can add their details.")
    if row["status"] != "need_documents":
        raise BookingError(409, f"It's {row['status'].replace('_', ' ')} now, so no details are needed.")
    picked = json.loads(row["details"] or "{}")
    profile = require_traveller(user)
    if not details:
        raise BookingError(
            409,
            "Passenger details are needed to book this flight.",
            needs=passenger.documents_form(profile, picked),
        )
    passenger.save_documents(user, profile, picked, details)
    if not db.transition(row_id, "need_documents", db.WEB_DOCS_READY):
        raise BookingError(409, "It changed meanwhile. Refresh and try again.")
    log.info("web request #%s: missing details added on the web page by %s; retrying", row_id, user)
    return {"booking_id": row_id, "status": db.WEB_DOCS_READY}


# What the page says at each stage of a web booking.
_STAGE_TEXT = {
    "awaiting_confirm": "Waiting for confirmation.",
    db.WEB_CONFIRMED: "Confirmed. Starting the booking…",
    "confirmed": "Booking with the airline…",
    "picked": "Dry run: nothing was booked (DRY_RUN=true).",
    "awaiting_payment": "Payment needed: pay on the secure page to finish the booking.",
    "awaiting_approval": "Approve the payment on LetsFG to finish the booking.",
    "booking_in_progress": "Payment received. LetsFG is booking it (usually 4–11 minutes).",
    "pending": "Booking with the airline…",
    "completed": "Ticket issued.",
    "need_documents": "LetsFG needs more passenger details. Add them to finish the booking.",
    db.WEB_DOCS_READY: "Details saved. Retrying the booking…",
    "booking_started": "Booking with the airline…",
    "needs_attention": "This booking needs the travel admin. Nothing was booked or charged unless LetsFG says so.",
    "payment_blocked": "Payment was blocked after repeated declines. Nothing was charged.",
    "expired": "The payment link expired. Nothing was booked or charged.",
    "timeout": "Still not ticketed. Still checking with LetsFG; this page updates when it's settled.",
    "cancelled": "Cancelled.",
}
# Stages after which nothing more will happen to the booking.
_FINAL = {
    "picked", "completed", "needs_attention", "payment_blocked", "expired",
    "cancelled", "failed", "no_match", "need_info", "setup_required",
    "approval_expired", "not_started",
}  # fmt: skip


def booking_status(row_id: int, user: str) -> dict:
    """The traveller's view of their booking for the page to poll: stage, the
    payment link while it's payable, and the PNR / ticket once issued."""
    row = db.get(row_id)
    if not row:
        raise BookingError(404, "Booking not found.")
    if row["slack_user"] != user:
        raise BookingError(403, "This booking belongs to someone else.")
    try:
        details = json.loads(row.get("details") or "{}")
    except ValueError:
        details = {}
    status = row["status"]
    payable = status == "awaiting_payment" and row.get("payment_status") == "awaiting_payment"
    out = {
        "booking_id": row_id,
        "status": status,
        "final": status in _FINAL,
        "message": _STAGE_TEXT.get(status) or f"Not booked ({status.replace('_', ' ')}).",
        "detail": details.get("message") or details.get("need_info_message") or "",
        "summary": details.get("summary") or row.get("request") or "",
        "price": row.get("price"),
        "currency": row.get("currency"),
        "pay_url": row.get("pay_url") if payable else None,
        "pay_expires_at": row.get("pay_expires_at") if payable else None,
        "approve_url": details.get("approve_url") if status not in _FINAL else None,
        "pnr": row.get("pnr"),
        "ticket_url": details.get("ticket_url") if status == "completed" else None,
        "charged_amount": row.get("charged_amount"),
    }
    return out


def _note(row: dict, text: str, slack_client=None) -> None:
    """A short line in the request's Slack thread. Never blocks the web action."""
    try:
        slack_client = slack_client or slack_out.client()
        dm = slack_out.open_dm(slack_client, row["slack_user"])
        slack_out.post_note(slack_client, dm, text, thread_ts=row.get("slack_thread_ts"))
    except Exception as e:  # noqa: BLE001
        log.warning("could not post Slack note for #%s: %s", row["id"], type(e).__name__)


def confirm_on_web(
    row_id: int, user: str, details: dict | None = None, slack_client=None, policy_reason: str | None = None
) -> dict:
    """Confirm on the page a request that was first sent to Slack. The bot posts
    the "confirmed" note when it starts booking; saved details are noted here."""
    row = db.get(row_id)
    if not row:
        raise BookingError(404, "Booking not found.")
    if row["slack_user"] != user:
        raise BookingError(403, "Only the traveller can confirm this booking.")
    if row["status"] != "awaiting_confirm":
        raise BookingError(409, f"It's {row['status'].replace('_', ' ')} now, so it can't be confirmed here.")
    age = db.quote_age_minutes(row)
    if config.CONFIRM_CARD_MINUTES > 0 and age is not None and age > config.CONFIRM_CARD_MINUTES:
        raise BookingError(
            409,
            f"This fare was quoted over {config.CONFIRM_CARD_MINUTES:g} minutes ago and may have changed. "
            "Press Confirm on the Slack card to re-check the price, or search again.",
        )
    picked = json.loads(row["details"] or "{}")
    saved = _ready_to_book(user, require_traveller(user), picked, details)
    ev, reason = _policy_check(picked, user, policy_reason)
    if reason and ev and ev["status"] == "out" and reason != picked.get("policy_reason"):
        db.update(row_id, details={**picked, "policy_reason": reason})
    # A web-only booking re-priced at book time comes back here ("Continue?"): it stays web only.
    via = db.WEB_ONLY if row.get("confirmed_via") == db.WEB_ONLY else "web"
    if not db.confirm_from_web(row_id, user, via=via):
        raise BookingError(409, "It changed meanwhile. Refresh and try again.")
    _policy_record(row_id, user, picked, ev, reason)
    if saved and via != db.WEB_ONLY:  # web only: nothing goes to the traveller's Slack
        _note(row, ":lock: Passenger details saved securely on the travel desk website.", slack_client)
    log.info("web request #%s confirmed on the web page by %s", row_id, user)
    return {"booking_id": row_id, "status": db.WEB_CONFIRMED}


# The return of two one-way tickets could not be booked after the outbound was issued.
RETURN_FAILED = ("failed", "no_match", "need_info", "setup_required", "needs_attention")
RETURN_ACTIONS = ("retry", "alternative", "cancel_outbound")
_DECIDED = "The return flight isn't waiting for a decision any more."


def return_leg_action(row_id: int, user: str, action: str, slack_client=None) -> dict:
    """The page's choices when the return leg failed, as in Slack: retry it, search
    another return flight, or ask the travel desk to cancel the outbound (it alerts
    ops; nothing is cancelled automatically: LetsFG has no cancel call)."""
    if action not in RETURN_ACTIONS:
        raise BookingError(400, "`action` must be retry, alternative or cancel_outbound.")
    row = db.get(row_id)
    if not row:
        raise BookingError(404, "Booking not found.")
    if row["slack_user"] != user:
        raise BookingError(403, "This booking belongs to someone else.")
    if row.get("leg") != "return":
        raise BookingError(409, "This booking isn't the return flight of two separate tickets.")
    if action == "retry":
        # The bot books web_confirmed rows within seconds (slack.app.start_web_confirmed).
        if not db.claim_status(row_id, RETURN_FAILED, db.WEB_CONFIRMED):
            raise BookingError(409, _DECIDED)
        log.info("web: retrying return leg row %s for %s", row_id, user)
        return {"booking_id": row_id, "status": db.WEB_CONFIRMED}
    if action == "alternative":
        if not db.claim_status(row_id, RETURN_FAILED, "replaced"):
            raise BookingError(409, _DECIDED)
        d = json.loads(row.get("details") or "{}")
        text = f"{d.get('origin')} to {d.get('destination')} {d.get('depart_date')} one way"
        return {"booking_id": row_id, "status": "replaced", "search_text": text}
    if not db.claim_status(row_id, RETURN_FAILED, "cancelled"):
        raise BookingError(409, _DECIDED)
    from traveldesk.slack import app as slack_app  # the bot's own alerts, as the Slack button

    try:
        told = slack_app.ask_ops_to_cancel_outbound(slack_client or slack_out.client(), db.get(row_id))
    except Exception as e:  # noqa: BLE001 — the decision is recorded; ops can still be told by hand
        log.warning("could not alert ops about the outbound of row %s: %s", row_id, type(e).__name__)
        told = False
    log.warning("web: %s asks to cancel the outbound of return row %s (ops told: %s)", user, row_id, told)
    return {"booking_id": row_id, "status": "cancelled", "ops_told": told}
