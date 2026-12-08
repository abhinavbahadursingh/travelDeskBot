"""In-policy options first: the planner's flight and stay, and Slack's automatic pick.

The best in-policy option is chosen. When the overall best one is out of policy it comes right
after it (an alternative, with its badge), so the traveller still sees it.
"""

from __future__ import annotations

from collections.abc import Callable

from traveldesk.policy import service


def prefer_in_policy(order: list, status: Callable[[object], str | None]) -> list:
    """`order`: best first. Returns the best in-policy option first, then the overall best (if it
    was moved), then the rest in their order. Unchanged when nothing is in policy."""
    if not order:
        return order
    first_in = next((o for o in order if status(o) == "in"), None)
    if first_in is None or first_in is order[0]:
        return order
    best = order[0]
    return [first_in, best, *[o for o in order if o is not first_in and o is not best]]


def flight_preference(user: str | None, pax: int = service.FARE_PAX) -> Callable[[list], list] | None:
    """For steps.choose_flights; None when no policy applies (the order is left alone)."""
    snap = service.live()
    if not snap or snap["mode"] == "off":
        return None
    cache: dict[int, str | None] = {}

    def status(o) -> str | None:
        if id(o) not in cache:
            ev = service.flight(o, user, pax=pax)
            cache[id(o)] = ev["status"] if ev else None
        return cache[id(o)]

    return lambda order: prefer_in_policy(order, status)


def stay_status(
    user: str | None, nights: int | None, city: str | None
) -> Callable[[dict], str | None] | None:
    snap = service.live()
    if not snap or snap["mode"] == "off":
        return None

    def status(rate: dict) -> str | None:
        ev = service.rate(rate, user, nights=nights, city=city)
        return ev["status"] if ev else None

    return status
