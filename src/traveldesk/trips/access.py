"""Who may do what on a saved trip. Checked on the server for every call (service.py);
the page only hides buttons the answer here would refuse anyway.

  owner   everything: edit the trip, manage members and share links, book
  editor  add / edit / remove items, comment, vote
  viewer  view, comment, vote
  anyone else  403 (a share link's preview is the only open view: service.preview)
"""

from __future__ import annotations

from enum import StrEnum

from traveldesk.ops.models import TripRole


class Action(StrEnum):
    VIEW = "view"
    COMMENT = "comment"
    VOTE = "vote"
    EDIT_ITEMS = "edit_items"
    EDIT_TRIP = "edit_trip"  # title, destination, dates, status
    MANAGE_MEMBERS = "manage_members"
    MANAGE_LINKS = "manage_links"
    BOOK = "book"
    SEE_CONTACTS = "see_contacts"  # what an invite was sent to (email / name typed by the owner)


_VIEWER = {Action.VIEW, Action.COMMENT, Action.VOTE}
_EDITOR = _VIEWER | {Action.EDIT_ITEMS}
ALLOWED: dict[TripRole, frozenset[Action]] = {
    TripRole.OWNER: frozenset(Action),
    TripRole.EDITOR: frozenset(_EDITOR),
    TripRole.VIEWER: frozenset(_VIEWER),
}

# Roles a share link or a member change may hand out. Ownership never moves through a link.
GRANTABLE = (TripRole.EDITOR, TripRole.VIEWER)


def can(role: TripRole | None, action: Action) -> bool:
    return role is not None and action in ALLOWED[role]


def allowed(role: TripRole | None) -> list[str]:
    """For the page: which buttons to show."""
    return sorted(a.value for a in ALLOWED[role]) if role else []
