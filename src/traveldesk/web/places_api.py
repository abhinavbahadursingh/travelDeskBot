"""/api/places: sample photos of a place in the planner's "Worth seeing" list.

  GET /api/places/photos?title=<Wikipedia article title>    open, rate-limited per caller

The places come from Wikipedia (clients/open_data.places), so the title is the article's.
→ 200 {"title", "photos": [{url, caption, page}], "summary", "article", "source": "Wikipedia"};
photos is [] and summary null when there is no article or Wikipedia can't be reached.
"""

from __future__ import annotations

from traveldesk.clients import open_data
from traveldesk.trips.ratelimit import RateLimiter

Response = tuple[int, dict | list]

PER_CLIENT = RateLimiter(limit=60, window_seconds=60)
MAX_TITLE = 200


def handles(path: str) -> bool:
    return path.startswith("/api/places/")


def handle(method: str, path: str, body: dict, client: str = "") -> Response:
    if method != "GET" or path != "/api/places/photos":
        return 404, {"error": "Not found"}
    title = " ".join(str(body.get("title") or "").split())
    if not title or len(title) > MAX_TITLE or any(c in title for c in "#<>[]{}|"):
        return 400, {"error": "title isn't valid.", "field": "title"}
    if not PER_CLIENT.allow(client or "?"):
        return 429, {"error": "Too many tries. Wait a minute and try again.", "code": "rate_limited"}
    info = open_data.place_info(title)
    return 200, {"title": title, **info, "source": "Wikipedia"}
