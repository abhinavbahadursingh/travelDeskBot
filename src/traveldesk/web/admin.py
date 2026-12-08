"""Admin panel: manage travellers (passengers) — list, add, edit, remove.

Where each field lives:
  * travellers.json   — CONTACT_FIELDS (name, email, mobile). Shown to the admin.
                       POLICY_FIELDS: "grade" (which travel policy rules apply) and
                       "admin" (true: a travel admin who can edit the policy when signed in
                       as a traveller). The panel sends admin as "true"; clear it to remove.
  * secure_store      — SECURE_FIELDS (DOB, gender, passport, address …), encrypted.
    These are write-only from the panel: the API says whether each one is on
    file (and the passport's last 3 characters) but never returns a value,
    the same rule as the /book page. Setting one moves it out of
    travellers.json into the encrypted store.

Every route needs a signed-in admin session (web/admin_auth.py).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import date

from traveldesk import config
from traveldesk.booking import traveller_profile as tp
from traveldesk.storage import secure_store
from traveldesk.web.errors import BookingError

log = logging.getLogger("traveldesk.admin")

CONTACT_FIELDS = ("given_name", "middle_name", "family_name", "email", "phone")
SECURE_FIELDS = (
    "date_of_birth",
    "gender",
    "id_type",
    "nationality",
    "passport_number",
    "passport_country",
    "passport_expiry",
    "passport_issue",
    "address_line1",
    "address_city",
    "address_postal",
    "address_country",
    "phone_country",
)
POLICY_FIELDS = ("grade", "admin")
EDITABLE = CONTACT_FIELDS + SECURE_FIELDS + POLICY_FIELDS
_GRADE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")  # same as traveldesk.policy.rules
# Contact fields the traveller can also set from Slack (stored encrypted, and
# they win over travellers.json), so an admin edit must update both copies.
_SHADOWED = tuple(f for f in CONTACT_FIELDS if f in secure_store.ALLOWED_FIELDS)
_MAX_LEN = 100
_SLACK_ID = re.compile(r"^[UW][A-Z0-9]{6,20}$")
_file_lock = threading.Lock()


# ── read ────────────────────────────────────────────────────────────────


def _secure(user: str) -> dict:
    try:
        return secure_store.load(user)
    except secure_store.SecureStoreUnavailable:
        return {}


def _row(user: str) -> dict:
    profile = tp.load(user) or {}
    search = tp.validate(profile, for_booking=False)
    domestic = tp.validate(profile, for_booking=True, domestic=True)
    intl = tp.validate(profile, for_booking=True)
    return {
        "id": user,
        # Slack DMs carry the sender's member ID (U…/W…); any other key never matches.
        "id_problem": None
        if _SLACK_ID.match(user)
        else "Not a Slack member ID (those start with U or W), so the bot can't match this person. "
        "Edit and enter their member ID.",
        **{f: str(profile.get(f) or "") for f in CONTACT_FIELDS},
        "grade": _grade_of(user),
        "travel_admin": (config.TRAVELLERS.get(user) or {}).get("admin") is True,
        "travel_admin_env": user in config.TRAVEL_ADMINS,  # TRAVEL_ADMIN_SLACK_IDS: not editable here
        "on_file": {f: not tp._blank(profile.get(f)) for f in SECURE_FIELDS},
        "passport_hint": tp.mask_passport(profile["passport_number"])
        if not tp._blank(profile.get("passport_number"))
        else "",
        # Readiness + reasons: field labels and rules only, never values.
        "ready": {"search": search.ok, "domestic": domestic.ok, "international": intl.ok},
        "problems": {
            "search": search.summary(),
            "domestic": domestic.summary(),
            "international": intl.summary(),
        },
    }


def _grade_of(user: str) -> str:
    """The grade written in travellers.json ("" = the policy's default rules)."""
    return str((config.TRAVELLERS.get(user) or {}).get("grade") or "").strip().lower()


def _policy_grades() -> list[str]:
    """Grades the live travel policy has rules for (empty when there is no policy yet)."""
    try:
        from traveldesk.policy import service as policy_service

        snap = policy_service.live()
    except Exception:  # noqa: BLE001 — policy tables missing: no grades to offer
        snap = None
    return sorted((snap or {}).get("rules", {}).keys())


def list_travellers() -> dict:
    users = list(config.refresh_travellers())
    rows = sorted((_row(u) for u in users), key=lambda r: (r["given_name"] + " " + r["family_name"]).lower())
    return {
        "travellers": rows,
        "secure_storage": secure_store.is_configured(),
        "fields": {
            "contact": list(CONTACT_FIELDS),
            "secure": list(SECURE_FIELDS),
            "labels": {
                **{f: tp.LABELS.get(f, f) for f in CONTACT_FIELDS + SECURE_FIELDS},
                "grade": "Policy grade",
                "admin": "Travel admin",
            },
            "id_types": tp.ID_TYPES,
        },
        "grades": _policy_grades(),
    }


def get_traveller(user: str) -> dict:
    if user not in config.refresh_travellers():
        raise BookingError(404, "No such traveller.")
    return _row(user)


# ── write ───────────────────────────────────────────────────────────────


def _read_file() -> dict:
    return json.loads(config._travellers_file.read_text())


def _write_file(data: dict) -> None:
    path = config._travellers_file
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    config.refresh_travellers()


def _parse(body: dict) -> tuple[dict, list]:
    raw_set = body.get("set") or {}
    raw_clear = body.get("clear") or []
    if not isinstance(raw_set, dict) or not isinstance(raw_clear, list):
        raise BookingError(400, "Expected {set: {field: value}, clear: [field]}.")
    errors = {}
    typed = {}
    for k, v in raw_set.items():
        if k not in EDITABLE:
            errors[str(k)] = "Unknown field"
            continue
        if v is None:
            continue
        v = str(v).strip()
        if not v:
            continue
        if len(v) > _MAX_LEN:
            errors[k] = "Too long"
            continue
        typed[k] = v
    clear = [str(f) for f in raw_clear if str(f) in EDITABLE and str(f) not in typed]
    if errors:
        raise BookingError(422, "Check the highlighted fields.", field_errors=errors)
    return typed, clear


def _validate(typed: dict, merged: dict) -> dict:
    """Normalized values for the typed fields; 422 with per-field reasons otherwise."""
    today = date.today()
    errors, cleaned = {}, {}
    for name, raw in typed.items():
        # passport_months=0: the panel only refuses an expired passport; the
        # "valid 6 months after the trip" rule is checked at booking time.
        value, err = tp._check(
            name, raw, today=today, travel_date=today, last_flight=today, passport_months=0
        )
        cleaned[name] = value
        if err:
            errors[name] = err
    for name in tp.SEARCH_REQUIRED:
        if tp._blank({**merged, **cleaned}.get(name)):
            errors.setdefault(name, "Required")
    res = tp.ValidationResult(cleaned={**merged, **cleaned})
    for f in ("nationality", "passport_country"):
        if f in errors:
            res.invalid[f] = errors[f]
    tp._check_issuer(res)
    if "passport_country" in res.invalid and ("nationality" in typed or "passport_country" in typed):
        errors.setdefault("passport_country", res.invalid["passport_country"])
    if errors:
        raise BookingError(422, "Check the highlighted fields.", field_errors=errors)
    return cleaned


def _policy_fields(typed: dict) -> dict:
    """Pop and check grade / admin from the typed fields. 422 with per-field reasons."""
    errors, out = {}, {}
    if "grade" in typed:
        g = typed.pop("grade").lower()
        if g == "default":
            out["grade"] = None  # the default grade is the same as none
        elif _GRADE.match(g):
            out["grade"] = g
        else:
            errors["grade"] = "Letters, digits, - or _ (at most 40), e.g. senior"
    if "admin" in typed:
        v = typed.pop("admin").lower()
        if v in ("true", "yes", "1"):
            out["admin"] = True
        elif v in ("false", "no", "0"):
            out["admin"] = None
        else:
            errors["admin"] = "true or false"
    if errors:
        raise BookingError(422, "Check the highlighted fields.", field_errors=errors)
    return out


def _apply(user: str, entry: dict, typed: dict, clear: list) -> dict:
    """Validate and save. Returns the new travellers.json entry."""
    typed = dict(typed)
    policy = _policy_fields(typed)
    policy_clear = [f for f in clear if f in POLICY_FIELDS]
    clear = [f for f in clear if f not in POLICY_FIELDS]
    secure = _secure(user)
    merged = {**{k: v for k, v in entry.items() if not tp._blank(v)}, **secure}
    for f in clear:
        merged.pop(f, None)
    cleaned = _validate(typed, merged)

    touches_secure = any(f in SECURE_FIELDS for f in list(cleaned) + clear) or any(
        f in secure for f in _SHADOWED if f in cleaned or f in clear
    )
    if any(f in SECURE_FIELDS for f in cleaned) and not secure_store.is_configured():
        raise BookingError(
            409, "Passport and personal details can't be saved: set TRAVELDESK_DATA_KEY for the web service."
        )

    new_entry = dict(entry)
    for f in clear:
        new_entry.pop(f, None)
    for f, v in cleaned.items():
        if f in CONTACT_FIELDS:
            new_entry[f] = v
        else:
            new_entry.pop(f, None)  # sensitive values live only in the encrypted store
    if "date_of_birth" in cleaned or "date_of_birth" in clear:
        new_entry.pop("born_on", None)
        new_entry.pop("dob", None)
    for f in policy_clear:
        new_entry.pop(f, None)
    for f, v in policy.items():
        if v is None:
            new_entry.pop(f, None)
        else:
            new_entry[f] = v

    if touches_secure and secure_store.is_configured():
        new_secure = {k: v for k, v in secure.items() if k not in clear}
        for f, v in cleaned.items():
            if f in SECURE_FIELDS or (f in _SHADOWED and f in secure):
                new_secure[f] = v
        secure_store.replace(user, new_secure)
    return new_entry


def create_traveller(body: dict) -> dict:
    user = str(body.get("id") or "").strip().upper()
    if not _SLACK_ID.match(user):
        raise BookingError(
            422,
            "Check the highlighted fields.",
            field_errors={"id": "Slack member ID, e.g. U0123ABCDE (profile → ⋮ → Copy member ID)"},
        )
    typed, _ = _parse(body)
    with _file_lock:
        data = _read_file()
        if user in data:
            raise BookingError(
                409, "That Slack member is already a traveller.", field_errors={"id": "Already added"}
            )
        if _secure(user):
            secure_store.delete(user)  # stale record from an earlier removal
        data[user] = _apply(user, {}, typed, [])
        _write_file(data)
    log.info("admin added traveller %s", user)
    return _row(user)


def update_traveller(user: str, body: dict) -> dict:
    """Edit fields; `new_id` also moves the traveller to another Slack member ID."""
    typed, clear = _parse(body)
    new_id = str(body.get("new_id") or "").strip().upper() or user
    if new_id != user and not _SLACK_ID.match(new_id):
        raise BookingError(
            422,
            "Check the highlighted fields.",
            field_errors={"id": "Slack member ID, e.g. U0123ABCDE (profile → ⋮ → Copy member ID)"},
        )
    with _file_lock:
        data = _read_file()
        if user not in data or user.startswith("_"):
            raise BookingError(404, "No such traveller.")
        if new_id != user and new_id in data:
            raise BookingError(
                409, "That Slack member is already a traveller.", field_errors={"id": "Already added"}
            )
        entry = data[user] if isinstance(data[user], dict) else {}
        entry = _apply(user, entry, typed, clear)
        if new_id != user:
            secure = _secure(user)
            if secure:
                secure_store.replace(new_id, secure)
            # Rebuild in order so the entry keeps its place in the file.
            data = {(new_id if k == user else k): (entry if k == user else v) for k, v in data.items()}
        else:
            data[user] = entry
        _write_file(data)
        if new_id != user:
            secure_store.delete(user)
    log.info(
        "admin updated traveller %s%s (fields: %s)",
        user,
        f" → {new_id}" if new_id != user else "",
        ", ".join(sorted(list(typed) + clear)),
    )
    return _row(new_id)


def delete_traveller(user: str) -> dict:
    with _file_lock:
        data = _read_file()
        if user not in data or user.startswith("_"):
            raise BookingError(404, "No such traveller.")
        del data[user]
        _write_file(data)
        try:
            secure_store.delete(user)
        except Exception:  # noqa: BLE001 — the travellers.json entry is gone either way
            log.warning("could not delete secure record for %s", user)
    log.info("admin removed traveller %s", user)
    return {"deleted": user}
