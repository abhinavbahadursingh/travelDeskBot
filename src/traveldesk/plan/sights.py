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

verified: True only when the hours and closed days were read from the official
page in `source`. A row with verified=False holds candidate times for a person
to check (its note says where they came from): the planner never shows them or
acts on them, it says "Check timings" instead. Set verified=True once checked.

crowds: festival and crowd warnings, shown with the timings once verified.
season: for shrines open only part of the year (Char Dham); the dates change yearly.
"""

from __future__ import annotations

import re
from datetime import date

CHECKED = "2026-12-04"
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _row(
    name,
    city,
    status,
    closed=(),
    hours="",
    source="",
    by="",
    quote="",
    note="",
    aliases=(),
    verified=None,
    crowds="",
    season="",
    checked=CHECKED,
):
    return {
        "name": name, "city": city, "status": status, "closed": tuple(closed), "hours": hours,
        "source": source, "by": by, "quote": quote, "note": note, "aliases": tuple(aliases),
        "verified": status != "unverified" if verified is None else verified,
        "crowds": crowds, "season": season, "last_checked": checked,
    }  # fmt: skip


PILGRIM_ADDED = "2026-12-07"
_NOT_READ = "TODO-VERIFY: times from general knowledge, not read from the source; check them there."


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
    _row("Gateway of India", "Mumbai", "unverified", note="gatewayofindia.com timed out twice. Tried again 2026-12-07: timed out again."),
    _row("Chhatrapati Shivaji Maharaj Vastu Sangrahalaya", "Mumbai", "unverified",
         note="csmvs.in renders with JavaScript; /visit is 404. Tried again 2026-12-07: /visit-us is 404, home page has no text.", aliases=("CSMVS", "Prince of Wales Museum")),
    _row("Fort Aguada", "Goa", "unverified", note="Goa portal page has no timings. Tried again 2026-12-07: goa.gov.in/places/fort-aguada/ is 404.", aliases=("Aguada Fort",)),
    _row("Fort St. George", "Chennai", "unverified", note="No readable ASI Chennai circle page. Tried again 2026-12-07: asi.nic.in has an expired TLS certificate.",
         aliases=("Fort St George", "Fort Museum")),
    _row("Government Museum, Chennai", "Chennai", "unverified", note="chennaimuseum.tn.gov.in doesn't resolve. Tried again 2026-12-07: museums.tn.gov.in doesn't resolve either.",
         aliases=("Government Museum Egmore", "Egmore Museum")),
    _row("Cellular Jail", "Port Blair", "unverified", note="andamantourism.gov.in timed out; andaman.gov.in doesn't resolve. Tried again 2026-12-07: timed out again.",
         aliases=("Cellular Jail National Memorial",)),
    _row("Mount Harriet National Park", "Port Blair", "unverified", note="No reachable official page.",
         aliases=("Mount Harriet", "Mount Manipur")),
    _row("Ross Island", "Port Blair", "unverified", note="No reachable official page.",
         aliases=("Netaji Subhas Chandra Bose Dweep",)),
    _row("British Museum", "London", "unverified", note="britishmuseum.org refuses automated reads (403), again on 2026-12-07."),
    _row("St Martin-in-the-Fields", "London", "unverified",
         note="Official site refuses automated reads (403), again on 2026-12-07."),
    _row("Tower of London", "London", "unverified", note="hrp.org.uk refuses automated reads (403), again on 2026-12-07."),
    _row("Bangalore Palace", "Bengaluru", "unverified", note="No official site found. Tried again 2026-12-07: bangalorepalace.in doesn't resolve."),
    _row("Lalbagh Botanical Garden", "Bengaluru", "open_daily", checked=PILGRIM_ADDED,
         source="https://karnatakatourism.org/en/attractions/lalbagh-botanical-garden/",
         by="Department of Tourism, Government of Karnataka",
         quote="Lalbagh Botanical Garden is open every day of the year, including Sundays and public holidays.",
         note="Hours left out: the same page gives both 06:00–18:00 and 09:00–18:00 (gates close 19:00). "
              "horticulturedir.karnataka.gov.in still has a broken TLS certificate.", aliases=("Lalbagh",)),
    # --- pilgrimage packages (packages_seed.py): candidate times, verified=False --------
    # Every time, closed day, crowd and season line below is TODO-VERIFY. Check each against
    # its `source` (the temple's or board's own site), then set verified=True and fill `quote`.
    _row("Shri Kashi Vishwanath Temple", "Varanasi", "hours_only", verified=False, checked=PILGRIM_ADDED,
         hours="Mangala aarti about 03:00; darshan about 04:00–23:00 with breaks for the Bhog (about 11:15), "
               "Sandhya (about 19:00), Shringar (about 21:00) and Shayana (about 22:30) aartis",
         source="https://shrikashivishwanath.org/", by="Shri Kashi Vishwanath Temple Trust",
         crowds="Very crowded on Mondays of Shravan (Jul–Aug), Maha Shivaratri and Dev Deepawali.",
         note="shrikashivishwanath.org refused an automated read (403) on 2026-12-07. " + _NOT_READ,
         aliases=("Kashi Vishwanath", "Vishwanath Temple")),
    _row("Ganga Aarti, Dashashwamedh Ghat", "Varanasi", "open_daily", verified=False, checked=PILGRIM_ADDED,
         hours="Every evening at sunset (about 18:00 in winter, about 19:00 in summer), about 45 minutes",
         source="https://gangasevanidhi.in/about/divineaarti", by="Ganga Seva Nidhi",
         quote="Daily Ganga Aarti is performed by us every morning and evening",
         crowds="Packed on Dev Deepawali (Kartik Purnima); in monsoon floods it may move to higher ground.",
         note="The source (read 2026-12-07) says every morning and evening but gives no clock times. "
              + _NOT_READ, aliases=("Ganga aarti", "Dashashwamedh Ghat", "Dashashwamedh")),
    _row("Sri Venkateswara Temple, Tirumala", "Tirupati", "hours_only", verified=False, checked=PILGRIM_ADDED,
         hours="Suprabhatam 02:30–03:00; darshan 07:00–19:00 and 20:00–00:30; Ekanta Seva 00:45 "
               "(TTD's schedule for 7 Dec 2026; it changes day to day)",
         source="https://www.tirumala.org/", by="Tirumala Tirupati Devasthanams (TTD)",
         crowds="Longest queues at Brahmotsavam (Sep–Oct), Vaikunta Ekadasi, weekends and summer holidays.",
         quote="02:30-03:00 hrs / Suprabhatam … 07:00 - 19:00 hrs / Darshanam … 20:00 - 00:30 hrs / Darshanam",
         note="Times are from TTD's home page 'Day Schedules' for 07-12-2026 only: one day, not a standing "
              "timetable, so verified stays False. Crowd line: TODO-VERIFY.", aliases=("Tirumala", "Venkateswara Temple", "Srivari Temple", "Balaji Temple")),
    _row("Sri Padmavathi Ammavari Temple", "Tirupati", "unverified", verified=False, checked=PILGRIM_ADDED,
         source="https://www.tirumala.org/", by="Tirumala Tirupati Devasthanams (TTD)",
         note="No times added: check the TTD site.", aliases=("Padmavathi Temple", "Tiruchanur")),
    _row("Sri Harmandir Sahib", "Amritsar", "open_daily", verified=False, checked=PILGRIM_ADDED,
         hours="Complex open day and night; Prakash (Palki Sahib, early morning, about 04:00–05:00) and "
               "Sukhasan (about 21:00–22:00) times shift with the season",
         source="https://sgpc.net/", by="Shiromani Gurdwara Parbandhak Committee (SGPC)",
         crowds="Very crowded at Guru Nanak Gurpurab, Baisakhi and Bandi Chhor Divas (Diwali).",
         note="sgpc.net/daily-routine/ (read 2026-12-07) has the schedule only as an image (maryada_11.jpg); "
              "read it there. " + _NOT_READ, aliases=("Golden Temple", "Harmandir Sahib", "Darbar Sahib")),
    _row("Jallianwala Bagh", "Amritsar", "unverified", verified=False, checked=PILGRIM_ADDED,
         note="No times added: no official page checked yet."),
    _row("Attari–Wagah border ceremony", "Amritsar", "open_daily", verified=False, checked=PILGRIM_ADDED,
         hours="Daily before sunset (about 16:15 in winter, about 17:15 in summer); arrive well before",
         source="https://bsf.gov.in/", by="Border Security Force",
         note=_NOT_READ + " BSF's own site was not checked for a timing page.",
         aliases=("Wagah border", "Attari border", "Beating Retreat")),
    _row("Shri Saibaba Samadhi Mandir", "Shirdi", "open_daily", verified=False, checked=PILGRIM_ADDED,
         hours="Kakad aarti about 04:30, Madhyan aarti 12:00, Dhoop aarti at sunset, Shej aarti about 22:00; "
               "darshan between the aartis",
         source="https://sai.org.in/", by="Shri Saibaba Sansthan Trust, Shirdi",
         crowds="Very crowded on Thursdays, Ram Navami, Guru Purnima and Vijayadashami.",
         note="sai.org.in refused an automated read (403) on 2026-12-07. " + _NOT_READ,
         aliases=("Sai Baba Samadhi Mandir", "Sai Baba Temple", "Samadhi Mandir")),
    _row("Dwarkamai", "Shirdi", "unverified", verified=False, checked=PILGRIM_ADDED,
         source="https://sai.org.in/", note="No times added: check the Sansthan's site."),
    _row("Kedarnath Temple", "Char Dham", "hours_only", verified=False, checked=PILGRIM_ADDED,
         hours="About 04:00–21:00 with an afternoon break (about 15:00–17:00) while open for the season",
         source="https://badrinath-kedarnath.gov.in/", by="Shri Badarinath-Kedarnath Temple Committee",
         season="Opens around late April or May, closes around Bhai Dooj (Oct–Nov); dates announced yearly.",
         crowds="Busiest May–June; Jul–Aug monsoon landslides can close the roads.",
         note="The committee's site (read 2026-12-07) says only 'Yatra is closed', no dates or hours. "
              + _NOT_READ, aliases=("Kedarnath",)),
    _row("Badrinath Temple", "Char Dham", "hours_only", verified=False, checked=PILGRIM_ADDED,
         hours="About 04:30–13:00 and 16:00–21:00 while open for the season",
         source="https://badrinath-kedarnath.gov.in/", by="Shri Badarinath-Kedarnath Temple Committee",
         season="Opens around late April or May, closes around November; dates announced yearly.",
         crowds="Busiest May–June; Jul–Aug monsoon landslides can close the roads.",
         note="The committee's site (read 2026-12-07) says only 'Yatra is closed', no dates or hours. "
              + _NOT_READ, aliases=("Badrinath", "Badri Vishal")),
    _row("Yamunotri Temple", "Char Dham", "unverified", verified=False, checked=PILGRIM_ADDED,
         source="https://registrationandtouristcare.uk.gov.in/", by="Uttarakhand Tourism Development Board",
         season="Opens around Akshaya Tritiya (Apr–May), closes around Bhai Dooj; dates announced yearly.",
         note="No daily times added. " + _NOT_READ, aliases=("Yamunotri",)),
    _row("Gangotri Temple", "Char Dham", "unverified", verified=False, checked=PILGRIM_ADDED,
         source="https://registrationandtouristcare.uk.gov.in/", by="Uttarakhand Tourism Development Board",
         season="Opens around Akshaya Tritiya (Apr–May), closes around Diwali; dates announced yearly.",
         note="No daily times added. " + _NOT_READ, aliases=("Gangotri",)),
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
    if not row or row["status"] != "closed" or not row["verified"]:
        return False
    try:
        return date.fromisoformat(day).weekday() in row["closed"]
    except ValueError:
        return False


def timing_note(row: dict | None) -> str:
    """A short line for the planner and the plan: the checked rule, or "check timings"."""
    if not row or row["status"] == "unverified" or not row["verified"]:
        return "Check timings"
    if row["status"] == "closed":
        days = "s, ".join(WEEKDAYS[d] for d in row["closed"]) + "s"
        note = f"Closed {days}" + (f" · {row['hours']}" if row["hours"] else "")
    else:
        note = row["hours"] or "Open daily"
    return note + (f" · {row['crowds']}" if row["crowds"] else "")


def unverified() -> list[dict]:
    """Rows a person still has to check (no official page read, or candidate times)."""
    return [r for r in SIGHTS if not r["verified"]]
