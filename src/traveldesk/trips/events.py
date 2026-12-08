"""One place every change to a saved trip goes through (service.py calls `changed`).

v1 only records it in the activity feed. This is the extension point for:
  TODO(v2 realtime): publish {trip_id, kind, data} to the trip's subscribers (SSE like
      plan_api.stream, or a websocket) so open trip pages update without a reload.
  TODO(v2 notifications): fan out to members' channels (Slack DM, push, WhatsApp), with
      per-member preferences and quiet hours; `invited` should message the invitee.
  TODO(v2 price watch): an `item_added` flight/hotel could start a watch (plan/service.check_price).
"""

from __future__ import annotations

import logging

from traveldesk import activity

log = logging.getLogger("traveldesk.trips")

# kinds: created, updated, item_added, item_updated, item_removed, voted, commented,
#        link_created, link_revoked, invited, joined, member_changed, member_removed
_subscribers: list = []  # callables (trip_id, kind, actor, data); tests and v2 transports hook in here


def subscribe(fn) -> None:
    _subscribers.append(fn)


def unsubscribe(fn) -> None:
    if fn in _subscribers:
        _subscribers.remove(fn)


def changed(trip_id: str, kind: str, actor: str, **data) -> None:
    # Ids and kinds only: no comment text, contacts or prices in the activity feed.
    activity.record("trip", service="Trips", target=trip_id, message=f"trip {trip_id}: {kind} by {actor}")
    for fn in list(_subscribers):
        try:
            fn(trip_id, kind, actor, data)
        except Exception:  # noqa: BLE001 — a listener never breaks the change itself
            log.exception("trip listener failed for %s %s", trip_id, kind)
