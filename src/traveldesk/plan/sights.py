"""Closed days for the sights our trips go to, checked by hand against official pages.

Which 20: the planner's places come from Wikipedia's nearby search, and in the
saved trips (3–4 Dec 2026) most of them weren't sights (colleges, the stock
exchange, airports). So the list is the real sights that did appear (Fort St.
George, St Martin-in-the-Fields, Mount Harriet), the must-dos travellers named,
and the best-known sights in the cities our trips go to.

status:
  closed       closed on `closed` weekdays (0 = Monday … 6 = Sunday)
  open_daily   the official page says open every day, or lists hours for all 7
  hours_only   the official page gives hours but names no closed day
  unverified   no official page could be read: the plan says "check timings"

A row is trusted only as far as its source and last_checked date. Re-check
yearly, and whenever a traveller reports a closure.
"""

from __future__ import annotations

import re
from datetime import date

CHECKED = "2026-12-04"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _row(name, city, status, closed=(), hours="", source="", by="", quote="", note="", aliases=()):
    return {
        "name": name, "city": city, "status": status, "closed": tuple(closed), "hours": hours,
        "source": source, "by": by, "quote": quote, "note": note, "aliases": tuple(aliases),
        "last_checked": CHECKED,
    }  # fmt: skip


SIGHTS = [
    # --- an official page states it ---------------------------------------------------
    _row("Elephanta Caves", "Mumbai", "closed", closed=(0,),
         source="https://maharashtratourism.gov.in/cave/elephanta/", by="Maharashtra Tourism (Govt of Maharashtra)",
         quote="The caves are open to the public daily, except on Mondays",
         note="Quote taken from the fetch tool's summary of the page, not verbatim: confirm on the page."),
    _row("Shree Siddhivinayak Temple", "Mumbai", "open_daily",
         hours="Wed–Mon darshan 06:00–12:00, 12:30–19:00, 20:00–21:50; Tuesdays differ (from 03:15)",
         source="https://www.siddhivinayak.org/temple-schedule/", by="Shree Siddhivinayak Ganapati Mandir Trust",
         quote="Timings on Tuesdays", note="Schedule covers all seven days.", aliases=("Siddhivinayak",)),
    _row("Haji Ali Dargah", "Mumbai", "hours_only", hours="05:30–22:00",
         source="https://hajialidargah.in/", by="Haji Ali Dargah Trust",
         quote="Dargah Ziyarat Timings 5:30 a.m. to 10:00 p.m.", aliases=("Haji Ali",)),
    _row("Basilica of Bom Jesus", "Goa", "hours_only", hours="Mon–Sat 09:00–18:30, Sun 10:30–18:30",
         source="https://www.goa.gov.in/places/basilica-church-for-churches/", by="Government of Goa portal",
         quote="Sunday : 10.30 to 18.30 hrs · Weekdays : 9.00 to 18.30 hrs", aliases=("Bom Jesus",)),
    _row("Kapaleeshwarar Temple", "Chennai", "hours_only", hours="05:30–12:30, 16:00–21:30",
         source="https://mylaikapaleeswarar.hrce.tn.gov.in/", by="HR&CE Department, Govt of Tamil Nadu",
         quote="Morning 05:30 AM IST – 12:30 PM IST · Evening 04:00 PM IST – 09:30 PM IST",
         aliases=("Kapaleeswarar", "Kapaleeshwara")),
    _row("Natural History Museum", "London", "open_daily", hours="10:00–17:50 (last entry 17:30); closed 24–26 Dec",
         source="https://www.nhm.ac.uk/visit.html", by="Trustees of the Natural History Museum",
         quote="Open daily 10:00–17:50 (last entry 17:30) Closed 24–26 December",
         note="Closed 24–26 December.", aliases=("Natural History Museum, London",)),
    _row("Victoria Memorial", "Kolkata", "closed", closed=(0,),
         hours="Galleries 10:00–18:00 (closed Mondays and national holidays); gardens 06:00–18:00 daily",
         source="https://victoriamemorial-cal.org/", by="Victoria Memorial Hall",
         quote="The museum galleries remain closed on Mondays and designated National Holidays",
         note="Galleries also closed on national holidays; the gardens open every day."),
    # --- no official page could be read: check by hand --------------------------------
    _row("Gateway of India", "Mumbai", "unverified", note="gatewayofindia.com timed out twice."),
    _row("Chhatrapati Shivaji Maharaj Vastu Sangrahalaya", "Mumbai", "unverified",
         note="csmvs.in renders with JavaScript; /visit is 404.", aliases=("CSMVS", "Prince of Wales Museum")),
    _row("Fort Aguada", "Goa", "unverified", note="Goa portal page has no timings.", aliases=("Aguada Fort",)),
    _row("Fort St. George", "Chennai", "unverified", note="No readable ASI Chennai circle page.",
         aliases=("Fort St George", "Fort Museum")),
    _row("Government Museum, Chennai", "Chennai", "unverified", note="chennaimuseum.tn.gov.in doesn't resolve.",
         aliases=("Government Museum Egmore", "Egmore Museum")),
    _row("Cellular Jail", "Port Blair", "unverified", note="andamantourism.gov.in timed out; andaman.gov.in doesn't resolve.",
         aliases=("Cellular Jail National Memorial",)),
    _row("Mount Harriet National Park", "Port Blair", "unverified", note="No reachable official page.",
         aliases=("Mount Harriet", "Mount Manipur")),
    _row("Ross Island", "Port Blair", "unverified", note="No reachable official page.",
         aliases=("Netaji Subhas Chandra Bose Dweep",)),
    _row("British Museum", "London", "unverified", note="britishmuseum.org refuses automated reads (403)."),
    _row("St Martin-in-the-Fields", "London", "unverified", note="Official site refuses automated reads (403)."),
    _row("Tower of London", "London", "unverified", note="hrp.org.uk refuses automated reads (403)."),
    _row("Bangalore Palace", "Bengaluru", "unverified", note="No official site found."),
    _row("Lalbagh Botanical Garden", "Bengaluru", "unverified",
         note="horticulturedir.karnataka.gov.in has a broken TLS certificate.", aliases=("Lalbagh",)),
]  # fmt: skip


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def find(name: str) -> dict | None:
    """The row for a place or item title, by name or alias contained in it."""
    k = f" {_key(name)} "
    for row in SIGHTS:
        for n in (row["name"], *row["aliases"]):
            if f" {_key(n)} " in k:
                return row
    return None


def closed_on(row: dict | None, day: str) -> bool:
    """True when the official page says the sight is shut on that date."""
    if not row or row["status"] != "closed":
        return False
    try:
        return date.fromisoformat(day).weekday() in row["closed"]
    except ValueError:
        return False


def timing_note(row: dict | None) -> str:
    """A short line for the planner and the plan: the checked rule, or "check timings"."""
    if not row or row["status"] == "unverified":
        return "Check timings"
    if row["status"] == "closed":
        days = "s, ".join(WEEKDAYS[d] for d in row["closed"]) + "s"
        return f"Closed {days}" + (f" · {row['hours']}" if row["hours"] else "")
    return row["hours"] or "Open daily"


def unverified() -> list[dict]:
    return [r for r in SIGHTS if r["status"] == "unverified"]
