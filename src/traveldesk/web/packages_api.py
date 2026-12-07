"""/api/packages: holiday and pilgrimage packages for the /packages page (traveldesk.packages).

  GET /api/packages?type=&tags=a,b&destination=&month=
        → {packages, upcoming, tags}. type: holiday | pilgrimage; tags: comma-separated,
          every one must match; month: 1–12 (open that month; default: open today).
          Out-of-season packages come back in `upcoming` with season.opensIn.
  GET /api/packages/<slug>
        → the package. "Plan this trip" sends its slug as package_slug to POST /api/plan.

Read-only and open (no sign-in): browsing books nothing. Packages carry no price;
the planner prices each trip live. Create/update: scripts/seed_packages.py.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from traveldesk import packages

Response = tuple[int, dict | list]

_LIST = re.compile(r"^/api/packages$")
_ONE = re.compile(r"^/api/packages/([a-z0-9-]+)$")


def routes() -> list[tuple[str, re.Pattern, Callable]]:
    return [("GET", _LIST, list_packages), ("GET", _ONE, get_package)]


def list_packages(_m, body) -> Response:
    month = str(body.get("month") or "").strip()
    if month and not month.isdigit():
        return 400, {"error": "month must be a number from 1 to 12.", "field": "month"}
    try:
        return 200, packages.search(
            type=str(body.get("type") or "").strip() or None,
            tags=[t for t in str(body.get("tags") or "").split(",") if t.strip()],
            destination=str(body.get("destination") or "").strip() or None,
            month=int(month) if month else None,
        )
    except packages.PackageError as e:
        return 400, {"error": f"{e.field} {e.message}.", "field": e.field}


def get_package(m, _body) -> Response:
    p = packages.get(m.group(1))
    if p is None:
        return 404, {"error": "Package not found."}
    return 200, p
