"""Passenger validation, run locally before Book/Ticket. Returns field-level errors so the agent
layer can ask for exactly what's missing (it never sends a request TBO would bounce).

Rules (TBO_Flight_API_Analysis.pdf section 9, plus the FareQuote flags):
- Title, first/last name, gender, phone for everyone; date of birth for children and infants.
- No dots or special characters in names (dots are stripped; anything else is refused).
  SpiceJet: first name ≠ last name.
- Title matches gender (and passenger type): a male child/infant is "Mstr".
- Passport: every international booking; FlyDubai: all passengers; SpiceJet to DXB/RUH/SHJ: all;
  LCC to Nepal: adults and children; IsPassportRequiredAtBook/AtTicket; the full-detail flag (and
  NDC) adds issue date + issuing country. Air India international needs a real passport even in
  staging.
- PAN when IsPanRequiredAtBook/AtTicket: adults their own; children/infants a guardian with PAN.
- NDC: email, full passport, CellCountryCode, title from the fixed list.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date

from traveldesk.ops.supplier.flight_provider import FieldError, Gender, Passenger, PaxCounts, PaxKind
from traveldesk.ops.supplier.tbo.quote import Requirements
from traveldesk.ops.supplier.tbo.search import airport_country

TITLES: dict[PaxKind, dict[Gender, tuple[str, ...]]] = {
    PaxKind.ADULT: {Gender.MALE: ("Mr",), Gender.FEMALE: ("Ms", "Mrs", "Miss")},
    PaxKind.CHILD: {Gender.MALE: ("Mstr",), Gender.FEMALE: ("Miss",)},
    PaxKind.INFANT: {Gender.MALE: ("Mstr",), Gender.FEMALE: ("Miss",)},
}
NDC_TITLES = frozenset({"Mr", "Mrs", "Ms", "Miss", "Mstr"})
_TITLE_ALIASES = {"mr": "Mr", "mrs": "Mrs", "ms": "Ms", "miss": "Miss", "mstr": "Mstr", "master": "Mstr"}

FLYDUBAI = "FZ"
SPICEJET = "SG"
AIR_INDIA = "AI"
SPICEJET_PASSPORT_DESTS = frozenset({"DXB", "RUH", "SHJ"})

_NAME_OK = re.compile(r"^[A-Za-z]+(?: [A-Za-z]+)*$")
_PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
_PASSPORT = re.compile(r"^[A-Z0-9]{6,12}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


@dataclass(frozen=True)
class PaxContext:
    is_international: bool
    is_lcc: bool
    airline_code: str | None
    destinations: frozenset[str]  # every arrival airport
    first_travel_date: date
    last_travel_date: date
    requirements: Requirements = Requirements()
    stage: str = "ticket"  # book | ticket
    is_ndc: bool = False
    expected: PaxCounts | None = None
    gst_configured: bool = False
    staging: bool = True


def default_title(kind: PaxKind, gender: Gender) -> str:
    return TITLES[kind][gender][0]


def normalise_title(t: str | None) -> str | None:
    if not t:
        return None
    key = t.strip().rstrip(".").lower()
    return _TITLE_ALIASES.get(key, t.strip().rstrip("."))


def clean_name(s: str | None) -> tuple[str, bool]:
    """Dots stripped, spaces collapsed. ok=False when other special characters/digits remain."""
    cleaned = " ".join((s or "").replace(".", " ").split())
    return cleaned, bool(cleaned) and bool(_NAME_OK.match(cleaned))


def age_on(dob: date, day: date) -> int:
    return day.year - dob.year - ((day.month, day.day) < (dob.month, dob.day))


def passport_rule(ctx: PaxContext, kind: PaxKind) -> str | None:
    """None (not needed), "basic" (number, expiry, nationality) or "full" (+ issue date/country)."""
    req = ctx.requirements
    countries = {airport_country(a) for a in ctx.destinations}
    needed = ctx.is_international or req.passport_needed(ctx.stage)
    if (ctx.airline_code or "").upper() == FLYDUBAI:
        needed = True
    if (ctx.airline_code or "").upper() == SPICEJET and ctx.destinations & SPICEJET_PASSPORT_DESTS:
        needed = True
    if (
        needed
        and ctx.is_lcc
        and kind == PaxKind.INFANT
        and countries <= {"NP", "IN"}
        and not req.passport_needed(ctx.stage)
        and (ctx.airline_code or "").upper() != FLYDUBAI
    ):
        needed = False  # LCC to Nepal: adults and children only
    if not needed:
        return None
    return "full" if (ctx.is_ndc or req.passport_full_detail_at_book) else "basic"


def _looks_fake(passport_no: str) -> bool:
    p = passport_no.upper()
    return len(set(p)) <= 2 or "TEST" in p or p in {"A1234567", "12345678", "123456789"}


@dataclass(frozen=True)
class Validated:
    passengers: tuple[Passenger, ...]
    errors: tuple[FieldError, ...]

    @property
    def ok(self) -> bool:
        return not self.errors


def validate(passengers: list[Passenger] | tuple[Passenger, ...], ctx: PaxContext) -> Validated:
    errs: list[FieldError] = []
    out: list[Passenger] = []

    def err(i: int | None, f: str, code: str, msg: str) -> None:
        errs.append(FieldError(f, code, msg, i))

    if ctx.expected is not None:
        got = PaxCounts(
            sum(p.kind == PaxKind.ADULT for p in passengers),
            sum(p.kind == PaxKind.CHILD for p in passengers),
            sum(p.kind == PaxKind.INFANT for p in passengers),
        )
        if got != ctx.expected:
            err(
                None,
                "passengers",
                "count_mismatch",
                f"The fare is for {ctx.expected.adults} adult(s), {ctx.expected.children} child(ren), "
                f"{ctx.expected.infants} infant(s); {got.adults}/{got.children}/{got.infants} given.",
            )

    leads = [i for i, p in enumerate(passengers) if p.is_lead]
    adults = [i for i, p in enumerate(passengers) if p.kind == PaxKind.ADULT]
    if len(leads) > 1:
        err(leads[1], "is_lead", "multiple", "Only one lead passenger.")
    lead_i = leads[0] if leads else (adults[0] if adults else None)
    if lead_i is not None and passengers[lead_i].kind != PaxKind.ADULT:
        err(lead_i, "is_lead", "not_adult", "The lead passenger must be an adult.")
    lead = passengers[lead_i] if lead_i is not None else None
    req = ctx.requirements
    airline = (ctx.airline_code or "").upper()

    for i, p in enumerate(passengers):
        who = f"Passenger {i + 1}"
        upd: dict = {"is_lead": i == lead_i}

        # names (single-name passengers: FirstNameFormat/LastNameFormat, Q17)
        first, f_ok = clean_name(p.first_name)
        last, l_ok = clean_name(p.last_name)
        if not first and last and req.first_name_format:
            first, f_ok = req.first_name_format, True
        if not last and first and req.last_name_format:
            last, l_ok = req.last_name_format, True
        for field, value, ok in (("first_name", first, f_ok), ("last_name", last, l_ok)):
            if not value:
                err(i, field, "missing", f"{who}: {field.replace('_', ' ')} is needed.")
            elif not ok:
                err(
                    i,
                    field,
                    "invalid_characters",
                    f"{who}: {field.replace('_', ' ')} may contain letters and spaces only.",
                )
        if airline == SPICEJET and first and last and first.lower() == last.lower():
            err(
                i,
                "last_name",
                "same_as_first",
                f"{who}: SpiceJet needs a last name different from the first name.",
            )
        upd |= {"first_name": first or None, "last_name": last or None}

        # gender + title
        if p.gender is None:
            err(i, "gender", "missing", f"{who}: gender is needed.")
        title = normalise_title(p.title)
        if p.gender is not None:
            allowed = TITLES[p.kind][p.gender]
            if title is None:
                title = allowed[0]
            elif title not in allowed:
                err(
                    i,
                    "title",
                    "gender_mismatch",
                    f"{who}: title {title} doesn't fit a {p.gender.name.lower()} {p.kind.name.lower()} (use {'/'.join(allowed)}).",
                )
        elif title is None:
            err(i, "title", "missing", f"{who}: title is needed.")
        if ctx.is_ndc and title and title not in NDC_TITLES:
            err(i, "title", "ndc_list", f"{who}: title must be one of {', '.join(sorted(NDC_TITLES))}.")
        upd["title"] = title

        # date of birth / age band
        dob = p.date_of_birth
        if p.kind in (PaxKind.CHILD, PaxKind.INFANT) and dob is None:
            err(i, "date_of_birth", "missing", f"{who}: date of birth is needed for a {p.kind.name.lower()}.")
        if dob is not None:
            if p.kind == PaxKind.INFANT and age_on(dob, ctx.last_travel_date) >= 2:
                err(i, "date_of_birth", "not_infant", f"{who}: an infant must be under 2 on the last flight.")
            if p.kind == PaxKind.CHILD and not 2 <= age_on(dob, ctx.first_travel_date) < 12:
                err(i, "date_of_birth", "not_child", f"{who}: a child must be 2–11 on the day of travel.")
            if p.kind == PaxKind.ADULT and age_on(dob, ctx.first_travel_date) < 12:
                err(i, "date_of_birth", "not_adult", f"{who}: an adult must be 12 or older.")

        # contact
        phone = re.sub(r"[^\d]", "", p.phone or "")
        if not phone and p.kind != PaxKind.ADULT and lead is not None and lead.phone:
            phone = re.sub(r"[^\d]", "", lead.phone)
        if not 7 <= len(phone) <= 15:
            err(i, "phone", "missing" if not phone else "invalid", f"{who}: a phone number is needed.")
        upd["phone"] = phone or None
        email = (p.email or "").strip() or (lead.email if (lead and p.kind != PaxKind.ADULT) else None)
        if (i == lead_i or ctx.is_ndc) and not (email and _EMAIL.match(email)):
            err(i, "email", "missing" if not email else "invalid", f"{who}: an email address is needed.")
        upd["email"] = email or None
        if ctx.is_ndc and not (p.cell_country_code or (lead and lead.cell_country_code)):
            err(i, "cell_country_code", "missing", f"{who}: the phone's country code is needed (NDC).")
        upd["cell_country_code"] = p.cell_country_code or (lead.cell_country_code if lead else None)

        # passport
        rule = passport_rule(ctx, p.kind)
        if rule:
            pno = (p.passport_no or "").replace(" ", "").upper()
            if not pno:
                err(i, "passport_no", "missing", f"{who}: passport number is needed.")
            elif not _PASSPORT.match(pno):
                err(i, "passport_no", "invalid", f"{who}: the passport number looks wrong.")
            elif airline == AIR_INDIA and ctx.is_international and _looks_fake(pno):
                err(
                    i,
                    "passport_no",
                    "real_passport_needed",
                    f"{who}: Air India needs a real passport number, even for a test booking.",
                )
            if p.passport_expiry is None:
                err(i, "passport_expiry", "missing", f"{who}: passport expiry date is needed.")
            elif p.passport_expiry <= ctx.last_travel_date:
                err(i, "passport_expiry", "expired", f"{who}: the passport expires before the trip ends.")
            if not p.nationality:
                err(i, "nationality", "missing", f"{who}: nationality is needed.")
            if rule == "full":
                if p.passport_issue_date is None:
                    err(i, "passport_issue_date", "missing", f"{who}: passport issue date is needed.")
                if not p.passport_issue_country:
                    err(
                        i,
                        "passport_issue_country",
                        "missing",
                        f"{who}: the passport's issuing country is needed.",
                    )
            upd["passport_no"] = pno or None

        # PAN
        if req.pan_needed(ctx.stage):
            if p.kind == PaxKind.ADULT:
                pan = (p.pan or "").upper().replace(" ", "")
                if not _PAN.match(pan):
                    err(
                        i,
                        "pan",
                        "missing" if not pan else "invalid",
                        f"{who}: a PAN is needed for this fare.",
                    )
                upd["pan"] = pan or None
            else:
                g = p.guardian
                if g is None:
                    err(
                        i, "guardian", "missing", f"{who}: a guardian (name and PAN) is needed for this fare."
                    )
                else:
                    gpan = (g.pan or "").upper().replace(" ", "")
                    if not _PAN.match(gpan):
                        err(
                            i,
                            "guardian.pan",
                            "missing" if not gpan else "invalid",
                            f"{who}: the guardian's PAN is needed.",
                        )
                    for f in ("title", "first_name", "last_name"):
                        if not getattr(g, f):
                            err(
                                i,
                                f"guardian.{f}",
                                "missing",
                                f"{who}: the guardian's {f.replace('_', ' ')} is needed.",
                            )

        out.append(replace(p, **upd))

    if req.gst_mandatory and not ctx.gst_configured:
        err(
            None,
            "gst",
            "not_configured",
            "This fare needs company GST details: set COMPANY_GSTIN, COMPANY_NAME, COMPANY_EMAIL, COMPANY_PHONE, COMPANY_ADDRESS.",
        )
    return Validated(tuple(out), tuple(errs))
