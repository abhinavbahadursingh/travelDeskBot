"""Saved & shared trips: everything web/trips_api.py and the Slack `share` command do.

Every call names the acting user (a Slack member id, from the web session) and is checked
against access.py here, never only in the page. Every change goes through events.changed.

Privacy: members are shown by name only. A member's Slack id, email, phone or passport details
are never returned; what an invite was sent to (`invite_contact`) only to the owner.

TODO(v2 group booking): book from a saved trip (approved items, every joined member as a
traveller, cost split per member). For now the owner books through the flow the trip came from
(the planner's lock → cart → checkout, or /book): see `book_url` in the trip view.
TODO(v2 external users): members are travellers.json people (the only accounts that can sign in).
An invite to anyone else stays `invited` until they are added; real accounts (email sign-in /
magic link) would let them join with `invite_contact` matched to the verified email.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from traveldesk import config
from traveldesk.ops import db as ops_db
from traveldesk.ops.models import (
    MemberStatus,
    SavedTrip,
    ShareLink,
    TripComment,
    TripItem,
    TripItemStatus,
    TripItemType,
    TripMember,
    TripRole,
    TripStatus,
    TripVote,
)
from traveldesk.ops.units import utcnow
from traveldesk.policy import badges as policy_badges
from traveldesk.trips import events, snapshot
from traveldesk.trips.access import GRANTABLE, Action, allowed, can
from traveldesk.web.errors import BookingError

DEFAULT_LINK_DAYS, MAX_LINK_DAYS = 7, 30
MAX_LINK_USES = 1000
MAX_COMMENT = 2000
MAX_PAYLOAD_BYTES = 8 * 1024
MAX_ITEMS = 300
MAX_CONTACT = 320
TOKEN_BYTES = 24  # secrets.token_urlsafe(24): 32 characters

_ROLE_RANK = {TripRole.VIEWER: 0, TripRole.EDITOR: 1, TripRole.OWNER: 2}


# --- small helpers ------------------------------------------------------------------------


def _iso(v: datetime | date | None) -> str | None:
    return v.isoformat() if v else None


def display_name(user: str | None) -> str:
    """travellers.json name only (no Slack call, no contact details)."""
    base = config.refresh_travellers().get(user or "") or {}
    name = " ".join(p for p in (base.get("given_name"), base.get("family_name")) if p)
    return name or "A traveller"


def _str(
    body: dict, key: str, limit: int, *, required: bool = False, default: str | None = None
) -> str | None:
    if key not in body or body[key] is None:
        if required:
            raise BookingError(400, f"{key} is required.", field=key)
        return default
    v = body[key]
    if not isinstance(v, str):
        raise BookingError(400, f"{key} must be text.", field=key)
    v = v.strip()
    if required and not v:
        raise BookingError(400, f"{key} can't be empty.", field=key)
    if len(v) > limit:
        raise BookingError(400, f"{key} is too long (at most {limit} characters).", field=key)
    return v


def _date(body: dict, key: str) -> date | None:
    v = body.get(key)
    if v in (None, ""):
        return None
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        raise BookingError(400, f"{key} must be a date (YYYY-MM-DD).", field=key) from None


def _int(v: Any, key: str, lo: int, hi: int, *, allow_none: bool = True) -> int | None:
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise BookingError(400, f"{key} must be a whole number.", field=key)
    if not lo <= v <= hi:
        raise BookingError(400, f"{key} must be from {lo} to {hi}.", field=key)
    return v


def _enum(cls, v: Any, key: str, choices=None):
    try:
        out = cls(v)
    except ValueError:
        out = None
    if out is None or (choices is not None and out not in choices):
        names = ", ".join(c.value for c in (choices or list(cls)))
        raise BookingError(400, f"{key} must be one of: {names}.", field=key)
    return out


def _payload(v: Any) -> dict:
    """An item payload from the page: an object, private keys dropped, size capped."""
    if v is None:
        return {}
    if not isinstance(v, dict):
        raise BookingError(400, "payload must be an object.", field="payload")
    clean = {str(k): val for k, val in v.items() if not str(k).startswith("_")}
    if len(json.dumps(clean, ensure_ascii=False, default=str).encode()) > MAX_PAYLOAD_BYTES:
        raise BookingError(400, "payload is too large.", field="payload")
    title = clean.get("title")
    if title is not None and (not isinstance(title, str) or len(title) > 200):
        raise BookingError(400, "payload.title must be text of at most 200 characters.", field="payload")
    for key in _TEXT_KEYS:  # the page shows these as text
        if clean.get(key) is not None and not isinstance(clean[key], str):
            raise BookingError(400, f"payload.{key} must be text.", field="payload")
    price = clean.get("price")
    if price is not None and (isinstance(price, bool) or not isinstance(price, (int, float)) or price < 0):
        raise BookingError(400, "payload.price must be a number, 0 or more.", field="payload")
    return clean


_TEXT_KEYS = ("sub", "time", "date", "currency", "priced_at", "kind", "bags")


def _public(payload: dict | None) -> dict:
    return {k: v for k, v in (payload or {}).items() if not str(k).startswith("_")}


def _hotel_id(i: TripItem) -> str | None:
    """The LetsFG hotel code of a hotel item, for the details popup (GET /api/hotels/<id>/details)."""
    if i.type != TripItemType.HOTEL:
        return None
    code = (((i.payload or {}).get("_rate") or {}).get("hotel") or {}).get("hotel_code")
    return str(code) if code not in (None, "") else None


def _dates_ok(start: date | None, end: date | None) -> None:
    if start and end and end < start:
        raise BookingError(400, "end_date can't be before start_date.", field="end_date")


# --- membership ---------------------------------------------------------------------------


def _member(s, trip_id: str, user: str) -> TripMember | None:
    if not user:
        return None
    return s.scalar(
        select(TripMember).where(
            TripMember.trip_id == trip_id,
            TripMember.user_id == user,
            TripMember.status == MemberStatus.JOINED,
        )
    )


def _trip_for(s, trip_id: str, user: str, action: Action) -> tuple[SavedTrip, TripRole]:
    """The trip and the user's role, or 404 / 403."""
    trip = s.get(SavedTrip, trip_id)
    if trip is None:
        raise BookingError(404, "Trip not found.")
    m = _member(s, trip_id, user)
    role = m.role if m else None
    if role is None:
        raise BookingError(
            403, "You're not a member of this trip. Ask its owner for a link.", code="not_member"
        )
    if not can(role, action):
        raise BookingError(
            403, _REFUSALS.get(action, "Your role on this trip can't do that."), code="forbidden"
        )
    return trip, role


_REFUSALS = {
    Action.EDIT_ITEMS: "Viewers can't change the plan. Ask the owner to make you an editor.",
    Action.EDIT_TRIP: "Only the trip's owner can change the trip's details.",
    Action.MANAGE_MEMBERS: "Only the trip's owner can manage members.",
    Action.MANAGE_LINKS: "Only the trip's owner can share or revoke links.",
    Action.BOOK: "Only the trip's owner can book.",
}


def _touch(trip: SavedTrip) -> None:
    trip.updated_at = utcnow()


# --- trips ----------------------------------------------------------------------------------


def _new_trip(
    s, owner: str, data: dict, source: str, source_ref: str | None, status: TripStatus
) -> SavedTrip:
    trip = SavedTrip(
        id=secrets.token_urlsafe(12),
        owner_id=owner,
        title=data["title"],
        destination=data.get("destination") or "",
        start_date=data.get("start_date"),
        end_date=data.get("end_date"),
        status=status,
        source=source,
        source_ref=source_ref,
    )
    s.add(trip)
    s.add(
        TripMember(
            trip=trip, user_id=owner, role=TripRole.OWNER, status=MemberStatus.JOINED, joined_at=utcnow()
        )
    )
    for it in data.get("items") or []:
        s.add(
            TripItem(
                trip=trip,
                type=TripItemType(it["type"]),
                day=it.get("day"),
                payload=it.get("payload") or {},
                status=TripItemStatus.SUGGESTED,
                added_by=owner,
            )
        )
    s.flush()
    return trip


def create(user: str, body: dict) -> dict:
    """A trip by hand: {title, destination?, start_date?, end_date?}."""
    data = {
        "title": _str(body, "title", 200, required=True),
        "destination": _str(body, "destination", 120, default=""),
        "start_date": _date(body, "start_date"),
        "end_date": _date(body, "end_date"),
    }
    _dates_ok(data["start_date"], data["end_date"])
    with ops_db.session_scope() as s:
        trip = _new_trip(s, user, data, "manual", None, TripStatus.DRAFT)
        events.changed(trip.id, "created", user, source="manual")
        return _view(s, trip, user, TripRole.OWNER)


def save_plan(user: str, plan_trip_id: str) -> dict:
    """Snapshot of one of the user's planner trips (the /plan page's "Save trip")."""
    from traveldesk.plan import service as plan_service

    t = plan_service._own(plan_trip_id, user)  # 404 / 403 like every planner change
    data = snapshot.from_plan(t, utcnow().isoformat(timespec="seconds"))
    _dates_ok(data["start_date"], data["end_date"])
    status = TripStatus.BOOKED if t["status"] == "booked" else TripStatus.PLANNING
    with ops_db.session_scope() as s:
        trip = _new_trip(s, user, data, "plan", plan_trip_id, status)
        events.changed(trip.id, "created", user, source="plan")
        return _view(s, trip, user, TripRole.OWNER)


def save_search(user: str, job, offer_id: str) -> dict:
    """Snapshot of one flight from the user's /book search. `job` None: it expired from memory."""
    if job is None:
        raise BookingError(
            410, "This search has expired. Please search again, then save the trip.", code="search_expired"
        )
    if job.user != user:
        raise BookingError(403, "This search belongs to someone else.")
    if not offer_id:
        raise BookingError(400, "offer is required.", field="offer")
    data = snapshot.from_search(job, offer_id, utcnow().isoformat(timespec="seconds"))
    with ops_db.session_scope() as s:
        trip = _new_trip(s, user, data, "book", job.id, TripStatus.PLANNING)
        events.changed(trip.id, "created", user, source="book")
        return _view(s, trip, user, TripRole.OWNER)


def get(trip_id: str, user: str) -> dict:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.VIEW)
        return _view(s, trip, user, role)


def update_trip(trip_id: str, user: str, body: dict) -> dict:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.EDIT_TRIP)
        if "title" in body:
            trip.title = _str(body, "title", 200, required=True)
        if "destination" in body:
            trip.destination = _str(body, "destination", 120, default="") or ""
        if "start_date" in body:
            trip.start_date = _date(body, "start_date")
        if "end_date" in body:
            trip.end_date = _date(body, "end_date")
        if "status" in body:
            trip.status = _enum(TripStatus, body["status"], "status")
        _dates_ok(trip.start_date, trip.end_date)
        _touch(trip)
        events.changed(
            trip.id,
            "updated",
            user,
            fields=sorted(set(body) & {"title", "destination", "start_date", "end_date", "status"}),
        )
        return _view(s, trip, user, role)


def list_trips(user: str) -> dict:
    with ops_db.session_scope() as s:
        rows = s.execute(
            select(SavedTrip, TripMember.role)
            .join(TripMember, TripMember.trip_id == SavedTrip.id)
            .where(TripMember.user_id == user, TripMember.status == MemberStatus.JOINED)
            .order_by(SavedTrip.updated_at.desc())
        ).all()
        ids = [t.id for t, _ in rows]
        members = (
            dict(
                s.execute(
                    select(TripMember.trip_id, func.count())
                    .where(TripMember.trip_id.in_(ids), TripMember.status == MemberStatus.JOINED)
                    .group_by(TripMember.trip_id)
                ).all()
            )
            if ids
            else {}
        )
        items = (
            dict(
                s.execute(
                    select(TripItem.trip_id, func.count())
                    .where(TripItem.trip_id.in_(ids))
                    .group_by(TripItem.trip_id)
                ).all()
            )
            if ids
            else {}
        )
        mine, shared = [], []
        for t, role in rows:
            card = {
                "id": t.id,
                "title": t.title,
                "destination": t.destination,
                "start_date": _iso(t.start_date),
                "end_date": _iso(t.end_date),
                "status": t.status.value,
                "role": role.value,
                "members": members.get(t.id, 0),
                "items": items.get(t.id, 0),
                "updated_at": _iso(t.updated_at),
            }
            if role == TripRole.OWNER:
                mine.append(card)
            else:
                shared.append({**card, "owner": display_name(t.owner_id)})
        return {"mine": mine, "shared": shared}


def _book_url(trip: SavedTrip) -> str | None:
    if trip.source == "plan" and trip.source_ref:
        return f"/plan/{trip.source_ref}"
    if trip.source == "book":
        return "/book"
    return None


def _view(s, trip: SavedTrip, user: str, role: TripRole) -> dict:
    items = list(
        s.scalars(
            select(TripItem)
            .where(TripItem.trip_id == trip.id)
            .order_by(TripItem.day.is_(None), TripItem.day, TripItem.id)
        )
    )
    ids = [i.id for i in items]
    tallies: dict[int, dict] = {i: {"up": 0, "down": 0, "mine": 0} for i in ids}
    if ids:
        for item_id, uid, vote in s.execute(
            select(TripVote.item_id, TripVote.user_id, TripVote.vote).where(TripVote.item_id.in_(ids))
        ):
            t = tallies[item_id]
            t["up" if vote > 0 else "down"] += 1
            if uid == user:
                t["mine"] = vote
    comment_counts = dict(
        s.execute(
            select(TripComment.item_id, func.count())
            .where(TripComment.trip_id == trip.id, TripComment.item_id.is_not(None))
            .group_by(TripComment.item_id)
        ).all()
    )
    return {
        "id": trip.id,
        "title": trip.title,
        "destination": trip.destination,
        "start_date": _iso(trip.start_date),
        "end_date": _iso(trip.end_date),
        "status": trip.status.value,
        "role": role.value,
        "can": allowed(role),
        "owner": display_name(trip.owner_id),
        # A snapshot: "Saved from plan on <date>"; later edits to the plan aren't followed.
        "saved_from": {"source": trip.source, "at": _iso(trip.created_at)},
        "book_url": _book_url(trip) if can(role, Action.BOOK) else None,
        "created_at": _iso(trip.created_at),
        "updated_at": _iso(trip.updated_at),
        "items": [_item_view(i, tallies[i.id], comment_counts.get(i.id, 0), trip) for i in items],
        "members": _members_view(s, trip, user, role),
    }


def _policy(i: TripItem, trip: SavedTrip | None) -> dict | None:
    """The travel policy badge, for the trip's owner (only the owner books)."""
    if trip is None or i.type not in (TripItemType.FLIGHT, TripItemType.HOTEL):
        return None
    nights = (trip.end_date - trip.start_date).days if trip.start_date and trip.end_date else None
    return policy_badges.trip_item(
        i.type.value, i.payload, trip.owner_id, nights=nights, city=trip.destination
    )


def _item_view(i: TripItem, votes: dict, comments: int, trip: SavedTrip | None = None) -> dict:
    return {
        "id": i.id,
        "type": i.type.value,
        "day": i.day,
        "status": i.status.value,
        "payload": _public(i.payload),
        "hotel_id": _hotel_id(i),
        "policy": _policy(i, trip if trip is not None else i.trip),
        "added_by": display_name(i.added_by),
        "created_at": _iso(i.created_at),
        "votes": votes,
        "comments": comments,
    }


# --- items ----------------------------------------------------------------------------------


def _item(s, trip: SavedTrip, item_id: int) -> TripItem:
    item = s.get(TripItem, item_id)
    if item is None or item.trip_id != trip.id:
        raise BookingError(404, "Item not found.")
    return item


def _status_for(role: TripRole, v: Any) -> TripItemStatus:
    status = _enum(TripItemStatus, v, "status")
    if status == TripItemStatus.BOOKED and role != TripRole.OWNER:
        raise BookingError(403, "Only the trip's owner can mark an item booked.", code="forbidden")
    return status


def add_item(trip_id: str, user: str, body: dict) -> dict:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.EDIT_ITEMS)
        if s.scalar(select(func.count()).where(TripItem.trip_id == trip.id)) >= MAX_ITEMS:
            raise BookingError(409, f"A trip can hold at most {MAX_ITEMS} items.")
        payload = _payload(body.get("payload"))
        if not str(payload.get("title") or "").strip():
            raise BookingError(400, "payload.title is required.", field="payload")
        item = TripItem(
            trip_id=trip.id,
            type=_enum(TripItemType, body.get("type"), "type"),
            day=_int(body.get("day"), "day", 1, 366),
            payload=payload,
            status=_status_for(role, body.get("status") or "suggested"),
            added_by=user,
        )
        s.add(item)
        _touch(trip)
        s.flush()
        events.changed(trip.id, "item_added", user, item_id=item.id)
        return _item_view(item, {"up": 0, "down": 0, "mine": 0}, 0)


def update_item(trip_id: str, item_id: int, user: str, body: dict) -> dict:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.EDIT_ITEMS)
        item = _item(s, trip, item_id)
        if item.status == TripItemStatus.BOOKED and role != TripRole.OWNER:
            raise BookingError(
                403, "A booked item can only be changed by the trip's owner.", code="forbidden"
            )
        if "type" in body:
            item.type = _enum(TripItemType, body["type"], "type")
        if "day" in body:
            item.day = _int(body["day"], "day", 1, 366)
        if "status" in body:
            item.status = _status_for(role, body["status"])
        if "payload" in body:
            new = _payload(body["payload"])
            if not str(new.get("title") or "").strip():
                raise BookingError(400, "payload.title is required.", field="payload")
            private = {k: v for k, v in (item.payload or {}).items() if str(k).startswith("_")}
            item.payload = {**new, **private}  # the offer snapshot stays with the item
        item.updated_at = utcnow()
        _touch(trip)
        events.changed(trip.id, "item_updated", user, item_id=item.id)
        s.flush()
        return _item_with_votes(s, item, user)


def _item_with_votes(s, item: TripItem, user: str) -> dict:
    votes = {"up": 0, "down": 0, "mine": 0}
    for uid, v in s.execute(select(TripVote.user_id, TripVote.vote).where(TripVote.item_id == item.id)):
        votes["up" if v > 0 else "down"] += 1
        if uid == user:
            votes["mine"] = v
    n = s.scalar(select(func.count()).where(TripComment.item_id == item.id)) or 0
    return _item_view(item, votes, n)


def _sorted_items(s, trip: SavedTrip) -> list[TripItem]:
    return list(
        s.scalars(
            select(TripItem)
            .where(TripItem.trip_id == trip.id)
            .order_by(TripItem.day.is_(None), TripItem.day, TripItem.id)
        )
    )


def delete_item(trip_id: str, item_id: int, user: str) -> dict:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.EDIT_ITEMS)
        item = _item(s, trip, item_id)
        if item.status == TripItemStatus.BOOKED and role != TripRole.OWNER:
            raise BookingError(
                403, "A booked item can only be removed by the trip's owner.", code="forbidden"
            )
        s.delete(item)
        _touch(trip)
        events.changed(trip.id, "item_removed", user, item_id=item_id)
        return {"ok": True}


# --- votes ----------------------------------------------------------------------------------


def vote(trip_id: str, item_id: int, user: str, body: dict) -> dict:
    """{vote: 1 | -1 | 0}. One vote per member per item: voting again replaces it, 0 takes it back."""
    v = body.get("vote")
    if isinstance(v, bool) or v not in (1, -1, 0):
        raise BookingError(400, "vote must be 1, -1 or 0.", field="vote")
    for attempt in range(2):
        try:
            with ops_db.session_scope() as s:
                trip, _ = _trip_for(s, trip_id, user, Action.VOTE)
                item = _item(s, trip, item_id)
                row = s.scalar(select(TripVote).where(TripVote.item_id == item.id, TripVote.user_id == user))
                if v == 0:
                    if row:
                        s.delete(row)
                elif row:
                    row.vote = v
                else:
                    s.add(TripVote(item_id=item.id, user_id=user, vote=v))
                s.flush()
                up = s.scalar(select(func.count()).where(TripVote.item_id == item.id, TripVote.vote == 1))
                down = s.scalar(select(func.count()).where(TripVote.item_id == item.id, TripVote.vote == -1))
                events.changed(trip.id, "voted", user, item_id=item.id)
                return {"item_id": item.id, "up": up, "down": down, "mine": v}
        except IntegrityError:
            if attempt:  # the same user's vote arrived twice at once: the second one updates
                raise
    raise AssertionError("unreachable")


# --- comments -------------------------------------------------------------------------------


def _comment_view(c: TripComment, user: str) -> dict:
    return {
        "id": c.id,
        "item_id": c.item_id,
        "author": display_name(c.user_id),
        "mine": c.user_id == user,
        "body": c.body,
        "created_at": _iso(c.created_at),
    }


def comments(trip_id: str, user: str, item_id: int | None = None) -> list[dict]:
    with ops_db.session_scope() as s:
        trip, _ = _trip_for(s, trip_id, user, Action.VIEW)
        q = select(TripComment).where(TripComment.trip_id == trip.id)
        if item_id is not None:
            q = q.where(TripComment.item_id == item_id)
        rows = list(s.scalars(q.order_by(TripComment.id.desc()).limit(500)))
        return [_comment_view(c, user) for c in reversed(rows)]


def add_comment(trip_id: str, user: str, body: dict) -> dict:
    text = _str(body, "body", MAX_COMMENT, required=True)
    item_id = _int(body.get("item_id"), "item_id", 1, 2**31 - 1)
    with ops_db.session_scope() as s:
        trip, _ = _trip_for(s, trip_id, user, Action.COMMENT)
        if item_id is not None:
            _item(s, trip, item_id)
        c = TripComment(trip_id=trip.id, item_id=item_id, user_id=user, body=text)
        s.add(c)
        s.flush()
        events.changed(trip.id, "commented", user, comment_id=c.id)
        return _comment_view(c, user)


# --- share links ----------------------------------------------------------------------------


def share_url(token: str) -> str:
    """The public preview page. Absolute when DASHBOARD_URL is set; else the page adds its origin."""
    try:
        from traveldesk.ops.settings import get_settings

        base = get_settings().dashboard_url
    except Exception:  # noqa: BLE001 — no ops settings: a relative link
        base = ""
    return f"{base.rstrip('/')}/t/{token}"


def _aware(v: datetime) -> datetime:
    return v if v.tzinfo else v.replace(tzinfo=UTC)


def link_state(link: ShareLink, now: datetime | None = None) -> str:
    now = now or utcnow()
    if link.revoked:
        return "revoked"
    if _aware(link.expires_at) <= now:
        return "expired"
    if link.max_uses is not None and link.uses >= link.max_uses:
        return "used_up"
    return "active"


def _link_view(link: ShareLink) -> dict:
    return {
        "token": link.token,
        "url": share_url(link.token),
        "role": link.role.value,
        "expires_at": _iso(link.expires_at),
        "max_uses": link.max_uses,
        "uses": link.uses,
        "revoked": link.revoked,
        "state": link_state(link),
        "created_at": _iso(link.created_at),
    }


def resolve_contact(contact: str) -> list[str]:
    """Slack ids in travellers.json for a typed email, name or Slack id (case-insensitive)."""
    from traveldesk.web import user_auth

    want = " ".join(str(contact or "").split()).lower()
    if not want:
        return []
    people = config.refresh_travellers()
    if "@" in want:
        return [
            u
            for u, b in people.items()
            if isinstance(b, dict) and str(b.get("email") or "").strip().lower() == want
        ]
    return user_auth._resolve(contact)


def create_link(trip_id: str, user: str, body: dict) -> dict:
    """{role?, expires_in_days?, max_uses?, invite?} → the link (+ the invite, when `invite` names someone).

    Defaults: viewer, 7 days, unlimited uses. Expiry is capped at 30 days."""
    role = _enum(TripRole, body.get("role") or "viewer", "role", GRANTABLE)
    raw_days = body.get("expires_in_days")
    days = _int(
        DEFAULT_LINK_DAYS if raw_days is None else raw_days,
        "expires_in_days",
        1,
        MAX_LINK_DAYS,
        allow_none=False,
    )
    max_uses = _int(body.get("max_uses"), "max_uses", 1, MAX_LINK_USES)
    contact = _str(body, "invite", MAX_CONTACT)
    with ops_db.session_scope() as s:
        trip, _ = _trip_for(s, trip_id, user, Action.MANAGE_LINKS)
        link = ShareLink(
            token=secrets.token_urlsafe(TOKEN_BYTES),
            trip_id=trip.id,
            role=role,
            created_by=user,
            expires_at=utcnow() + timedelta(days=days),
            max_uses=max_uses,
            uses=0,
            revoked=False,
        )
        s.add(link)
        out = _link_view(link)
        if contact:
            out["invite"] = _invite(s, trip, user, contact, role)
        if trip.status == TripStatus.DRAFT:
            trip.status = TripStatus.PLANNING
        _touch(trip)
        events.changed(trip.id, "link_created", user, role=role.value)
        return out


def _invite(s, trip: SavedTrip, user: str, contact: str, role: TripRole) -> dict:
    matches = resolve_contact(contact)
    for uid in matches:
        if _member(s, trip.id, uid):
            raise BookingError(409, "They're already a member of this trip.", code="already_member")
    row = s.scalar(
        select(TripMember).where(
            TripMember.trip_id == trip.id,
            TripMember.status == MemberStatus.INVITED,
            func.lower(TripMember.invite_contact) == contact.lower(),
        )
    )
    if row is None:
        row = TripMember(
            trip_id=trip.id, user_id=None, invite_contact=contact, role=role, status=MemberStatus.INVITED
        )
        s.add(row)
    else:
        row.role = role
    s.flush()
    # TODO(v2 notifications): send the link to them (Slack DM when matched, email otherwise).
    events.changed(trip.id, "invited", user, member_id=row.id)
    return {
        "contact": contact,
        "matched": len(matches) == 1,
        "name": display_name(matches[0]) if len(matches) == 1 else None,
        # Only travellers.json people can sign in (v1); anyone else waits until they're added.
        "can_join": bool(matches),
    }


def links(trip_id: str, user: str) -> list[dict]:
    with ops_db.session_scope() as s:
        trip, _ = _trip_for(s, trip_id, user, Action.MANAGE_LINKS)
        rows = s.scalars(
            select(ShareLink).where(ShareLink.trip_id == trip.id).order_by(ShareLink.created_at.desc())
        )
        return [_link_view(r) for r in rows]


def revoke_link(trip_id: str, token: str, user: str) -> dict:
    with ops_db.session_scope() as s:
        trip, _ = _trip_for(s, trip_id, user, Action.MANAGE_LINKS)
        link = s.get(ShareLink, token)
        if link is None or link.trip_id != trip.id:
            raise BookingError(404, "Link not found.")
        link.revoked = True
        events.changed(trip.id, "link_revoked", user)
        return _link_view(link)


_LINK_ERRORS = {
    "revoked": (410, "This link was turned off by the trip's owner. Ask them for a new one."),
    "expired": (410, "This link has expired. Ask the trip's owner for a new one."),
    "used_up": (410, "This link has been used as many times as allowed. Ask the trip's owner for a new one."),
}


def _usable_link(s, token: str) -> ShareLink:
    link = s.get(ShareLink, token) if token else None
    if link is None:
        raise BookingError(404, "This link isn't valid. Check you copied all of it.", code="invalid")
    state = link_state(link)
    if state != "active":
        status, msg = _LINK_ERRORS[state]
        raise BookingError(status, msg, code=state)
    return link


def preview(token: str) -> dict:
    """The open /t/<token> page: title, destination, dates, items by day with prices as of
    when they were saved. No comments, votes or member names."""
    with ops_db.session_scope() as s:
        link = _usable_link(s, token)
        trip = s.get(SavedTrip, link.trip_id)
        items = _sorted_items(s, trip)
        days: dict[int | None, list] = {}
        priced = []
        for i in items:
            p = _public(i.payload)
            if p.get("priced_at"):
                priced.append(str(p["priced_at"]))
            days.setdefault(i.day, []).append(
                {
                    "type": i.type.value,
                    "title": p.get("title") or "",
                    "sub": p.get("sub") or "",
                    "time": p.get("time") or "",
                    "price": p.get("price") if isinstance(p.get("price"), (int, float)) else None,
                    "currency": p.get("currency") or None,
                    "hotel_id": _hotel_id(i),
                }
            )
        return {
            "trip": {
                "title": trip.title,
                "destination": trip.destination,
                "start_date": _iso(trip.start_date),
                "end_date": _iso(trip.end_date),
            },
            "days": [{"day": d, "items": v} for d, v in days.items()],
            # Prices are a snapshot: "as of" the latest time one was saved, else when the trip was saved.
            "prices_as_of": max(priced) if priced else _iso(trip.created_at),
            "role": link.role.value,
            "expires_at": _iso(link.expires_at),
        }


def join(token: str, user: str) -> dict:
    """The signed-in user becomes a member with the link's role (a use of the link)."""
    if not user:
        raise BookingError(401, "Please sign in.", sign_in=True)
    for _ in range(3):
        with ops_db.session_scope() as s:
            link = _usable_link(s, token)
            trip_id, role = link.trip_id, link.role
            existing = _member(s, trip_id, user)
            if existing and _ROLE_RANK[existing.role] >= _ROLE_RANK[role]:
                return {"trip_id": trip_id, "role": existing.role.value, "already_member": True}
            # Count the use only if nobody else used the link meanwhile (no lost updates).
            done = s.execute(
                update(ShareLink)
                .where(ShareLink.token == token, ShareLink.uses == link.uses, ShareLink.revoked.is_(False))
                .values(uses=ShareLink.uses + 1)
            ).rowcount
            if done != 1:
                s.rollback()
                continue
            if existing:  # a better role from the link (viewer → editor); never a downgrade
                existing.role = role
            else:
                row = _invited_row(s, trip_id, user)
                if row is None:
                    row = TripMember(trip_id=trip_id, invite_contact=None)
                    s.add(row)
                row.user_id, row.role, row.status, row.joined_at = user, role, MemberStatus.JOINED, utcnow()
            trip = s.get(SavedTrip, trip_id)
            _touch(trip)
            s.flush()
            events.changed(trip_id, "joined", user, role=role.value)
            return {"trip_id": trip_id, "role": role.value, "already_member": False}
    raise BookingError(409, "That link is busy. Try again.")


def _invited_row(s, trip_id: str, user: str) -> TripMember | None:
    for row in s.scalars(
        select(TripMember).where(TripMember.trip_id == trip_id, TripMember.status == MemberStatus.INVITED)
    ):
        if user in resolve_contact(row.invite_contact or ""):
            return row
    return None


# --- members --------------------------------------------------------------------------------


def _members_view(s, trip: SavedTrip, user: str, role: TripRole) -> list[dict]:
    owner_view = can(role, Action.SEE_CONTACTS)
    out = []
    for m in s.scalars(select(TripMember).where(TripMember.trip_id == trip.id).order_by(TripMember.id)):
        if m.status == MemberStatus.INVITED and not owner_view:
            continue  # invites are the owner's business
        v = {
            "id": m.id,
            "name": display_name(m.user_id) if m.user_id else "Invited guest",
            "role": m.role.value,
            "status": m.status.value,
            "you": m.user_id == user,
        }
        if owner_view and m.invite_contact:
            v["contact"] = m.invite_contact
        out.append(v)
    return out


def members(trip_id: str, user: str) -> list[dict]:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.VIEW)
        return _members_view(s, trip, user, role)


def _member_row(s, trip: SavedTrip, member_id: int) -> TripMember:
    m = s.get(TripMember, member_id)
    if m is None or m.trip_id != trip.id:
        raise BookingError(404, "Member not found.")
    if m.role == TripRole.OWNER:
        raise BookingError(409, "The owner's role can't be changed or removed.")
    return m


def update_member(trip_id: str, member_id: int, user: str, body: dict) -> list[dict]:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.MANAGE_MEMBERS)
        m = _member_row(s, trip, member_id)
        m.role = _enum(TripRole, body.get("role"), "role", GRANTABLE)
        _touch(trip)
        events.changed(trip.id, "member_changed", user, member_id=m.id, role=m.role.value)
        s.flush()
        return _members_view(s, trip, user, role)


def remove_member(trip_id: str, member_id: int, user: str) -> list[dict]:
    with ops_db.session_scope() as s:
        trip, role = _trip_for(s, trip_id, user, Action.MANAGE_MEMBERS)
        m = _member_row(s, trip, member_id)
        s.delete(m)
        _touch(trip)
        events.changed(trip.id, "member_removed", user, member_id=member_id)
        s.flush()
        return _members_view(s, trip, user, role)


# --- Slack ----------------------------------------------------------------------------------


def find_owned(user: str, query: str) -> list[SavedTrip]:
    """The user's own trips matching an id or part of the title / destination (newest first)."""
    q = " ".join(str(query or "").split()).lower()
    with ops_db.session_scope() as s:
        rows = list(
            s.scalars(
                select(SavedTrip).where(SavedTrip.owner_id == user).order_by(SavedTrip.updated_at.desc())
            )
        )
    if not q:
        return rows[:1]
    exact = [t for t in rows if t.id.lower() == q]
    return exact or [t for t in rows if q in t.title.lower() or q in (t.destination or "").lower()]
