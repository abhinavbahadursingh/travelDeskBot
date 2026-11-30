"""Who may book more than one ticket.

A request books exactly one ticket: the requester's own. Booking for other people
is the travel admins' group flow (TRAVEL_ADMIN_SLACK_IDS; ops/group.py), started
in Slack by @mentioning every traveller. When a request asks for more tickets,
the traveller is warned before they confirm: the same rule on Slack and the web.
"""

from __future__ import annotations

from traveldesk import config


def is_admin(user: str) -> bool:
    return user in config.TRAVEL_ADMINS


def multi_ticket_warning(user: str, asked, *, slack: bool = False) -> str | None:
    """None for one ticket; otherwise the warning to show before confirming.
    `slack=True` uses Slack mentions and formatting."""
    if not isinstance(asked, int) or asked <= 1:
        return None
    many = f"*{asked} tickets*" if slack else f"{asked} tickets"
    if is_admin(user):
        if not slack:
            return (
                f"You asked for {many}. Under Your trip, use Add travellers to book a ticket for each person."
            )
        return (
            f"You asked for {many}, but this request books only your own ticket. To book for other "
            "people, @mention each traveller, e.g. `/traveldesk DEL to BOM 5 Dec for @asha @ravi`, "
            "or add them on the travel desk web page."
        )
    if slack and config.TRAVEL_ADMINS:
        admins = ", ".join(f"<@{a}>" for a in config.TRAVEL_ADMINS)
    else:
        admins = "a travel admin"
    return (
        f"You asked for {many}, but you can only book your own ticket. "
        f"Booking multiple tickets is only for travel admins. Ask {admins} to book for the others. "
        "This request books 1 ticket, for you."
    )
