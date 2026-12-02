"""City names → airport codes, for checking the airport code the model chose.

The check after a search asks: is the code the model used an airport of the
city the traveller meant? Codes are compared first (CITY_AIRPORTS); city names
only when the city isn't listed here, and then old and new names count as the
same city (Bangalore = Bengaluru), so a renamed city never looks like a wrong
airport and never costs a second extraction and LetsFG search.
"""

from __future__ import annotations

import unicodedata

# Canonical city → its commercial airports (IATA). Keys are city_key() form.
CITY_AIRPORTS: dict[str, tuple[str, ...]] = {
    "delhi": ("DEL",),
    "mumbai": ("BOM", "NMI"),
    "navimumbai": ("NMI",),
    "bengaluru": ("BLR",),
    "chennai": ("MAA",),
    "kolkata": ("CCU",),
    "hyderabad": ("HYD",),
    "pune": ("PNQ",),
    "ahmedabad": ("AMD",),
    "goa": ("GOI", "GOX"),
    "kochi": ("COK",),
    "thiruvananthapuram": ("TRV",),
    "kozhikode": ("CCJ",),
    "mangaluru": ("IXE",),
    "mysuru": ("MYQ",),
    "vadodara": ("BDQ",),
    "varanasi": ("VNS",),
    "prayagraj": ("IXD",),
    "visakhapatnam": ("VTZ",),
    "guwahati": ("GAU",),
    "tiruchirappalli": ("TRZ",),
    "puducherry": ("PNY",),
    "belagavi": ("IXG",),
    "hubballi": ("HBX",),
    "jaipur": ("JAI",),
    "lucknow": ("LKO",),
    "chandigarh": ("IXC",),
    "dubai": ("DXB", "DWC"),
    "london": ("LHR", "LGW", "STN", "LTN", "LCY", "SEN"),
    "singapore": ("SIN",),
    "baku": ("GYD",),
    "hochiminhcity": ("SGN",),
    "yangon": ("RGN",),
    "beijing": ("PEK", "PKX"),
}

# Other names for a city (old names, spellings, satellite cities an airport serves) → canonical.
ALIASES: dict[str, str] = {
    "newdelhi": "delhi",
    "gurgaon": "delhi",
    "gurugram": "delhi",
    "noida": "delhi",
    "ghaziabad": "delhi",
    "faridabad": "delhi",
    "bombay": "mumbai",
    "thane": "mumbai",
    "bangalore": "bengaluru",
    "madras": "chennai",
    "calcutta": "kolkata",
    "poona": "pune",
    "panaji": "goa",
    "panjim": "goa",
    "dabolim": "goa",
    "vasco": "goa",
    "vascodagama": "goa",
    "mopa": "goa",
    "cochin": "kochi",
    "ernakulam": "kochi",
    "trivandrum": "thiruvananthapuram",
    "calicut": "kozhikode",
    "mangalore": "mangaluru",
    "mysore": "mysuru",
    "baroda": "vadodara",
    "benares": "varanasi",
    "banaras": "varanasi",
    "allahabad": "prayagraj",
    "vizag": "visakhapatnam",
    "gauhati": "guwahati",
    "trichy": "tiruchirappalli",
    "tiruchi": "tiruchirappalli",
    "pondicherry": "puducherry",
    "belgaum": "belagavi",
    "hubli": "hubballi",
    "saigon": "hochiminhcity",
    "rangoon": "yangon",
    "peking": "beijing",
}


def city_key(name) -> str:
    """'Şanlıurfa' → 'sanliurfa'; letters only, for loose city-name matching."""
    text = unicodedata.normalize("NFKD", str(name or "").replace("ı", "i"))
    return "".join(c for c in text.lower() if c.isalpha())


def canonical(name) -> str:
    key = city_key(name)
    return ALIASES.get(key, key)


def airports(city) -> tuple[str, ...]:
    """Known airport codes for a city name (any listed spelling); () if not listed."""
    return CITY_AIRPORTS.get(canonical(city), ())


def same_city(a, b) -> bool:
    """Loose match after aliases: 'Delhi' fits 'New Delhi', 'Bangalore' is 'Bengaluru'."""
    x, y = canonical(a), canonical(b)
    return bool(x and y) and (x in y or y in x)
