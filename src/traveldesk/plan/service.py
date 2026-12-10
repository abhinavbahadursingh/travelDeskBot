"""The trip planner: one set of services for the web page and Slack.

  start(user, text)            new trip; plans on a background thread
  answer(trip, user, answer)   resumes after a question
  refine(trip, user, text)     re-runs only the parts the change affects
  choose_flight(trip, user, id)  switch to an alternative or a cheaper fare found by the watch
  hold(trip, user)             re-checks the fare and starts watching its price
  lock(trip, user)             makes the plan final: re-checks the fare, builds the cart
  unlock(trip, user)           back to a plan that can change (the cart goes away)
  cart_item(trip, user, id, included)  leave the stay out of the cart, or put it back
  book(trip, user, details)    checks out the cart: the flight through the normal booking
                               flow, the stay queued (a locked plan only)
  view(trip)                   the public plan (shape.Plan), booking progress included
  watch_once()                 the background job: price re-checks, then the queued stays

Every step writes an event (store.add_event); the page's SSE stream reads them.

Pipeline: understand (Claude) → flights + stays + destination side by side, each
with a timeout, a failed one reported as an error item → itinerary (Claude) →
checks (plan.checks; a failed itinerary check lays the days out once more) →
the plan, with the whole-trip cost table (plan.costs) and a heads-up list.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta

from traveldesk import config
from traveldesk.booking import traveller_profile, trip
from traveldesk.ops.supplier import SupplierError, get_hotel_supplier, hotel_store, new_trace_id
from traveldesk.ops.supplier import compat as supplier_compat
from traveldesk.ops.supplier.hotel_base import Guest, HotelBookingRequest, HotelQuery
from traveldesk.ops.units import IST
from traveldesk.plan import checks, costs, events, itinerary, steps, store
from traveldesk.plan import understand as und
from traveldesk.policy import badges as policy_badges
from traveldesk.policy import guard as policy_guard
from traveldesk.policy import rank as policy_rank
from traveldesk.policy import service as policy_service
from traveldesk.storage import db
from traveldesk.web import booking as web_booking
from traveldesk.web import offers as offer_logic
from traveldesk.web.errors import BookingError
from traveldesk.web.searches import Search

log = logging.getLogger("traveldesk.plan")

STEPS = ("flights", "stays", "destination")
_POOL = ThreadPoolExecutor(max_workers=12, thread_name_prefix="plan-step")
_RUNS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="plan-run")
MAX_TEXT = 500

# Events that end a planning run (the stream closes after one, unless it follows).
TERMINAL = ("question", "plan", "error")


# --- entry points ------------------------------------------------------------------


def start(
    user: str,
    text: str,
    *,
    source: str = "web",
    slack: tuple[str, str] | None = None,
    on_done=None,
    package: dict | None = None,
) -> dict:
    """package: packages.for_planner() of the package the trip starts from. Its request is
    read after the traveller's words (theirs win), and its settings fill only what the
    traveller left open (packages.apply_settings). The text may then be empty."""
    text = _text(text) if not package or str(text or "").strip() else ""
    if package:
        from traveldesk import packages

        conversation = packages.conversation(package, text)
    else:
        conversation = [text]
    t = store.create(user, text or package["title"], source)
    state: dict = {"conversation": conversation}
    if package:
        state["package"] = {
            "slug": package["slug"],
            "title": package["title"],
            "settings": package["settings"],
        }
    fields = {"state": state}
    if slack:
        fields |= {"slack_channel": slack[0], "slack_ts": slack[1]}
    store.update(t["id"], **fields)
    run = store.claim_run(t["id"], (store.PLANNING,))
    _spawn(t["id"], run, "start", text, on_done)
    return {"tripId": t["id"]}


def answer(trip_id: str, user: str, text: str, on_done=None) -> dict:
    text = _text(text)
    t = _own(trip_id, user)
    if t["status"] != store.QUESTION:
        raise BookingError(409, "This trip isn't waiting for an answer.")
    return _rerun(t, "answer", text, (store.QUESTION,), on_done)


def refine(trip_id: str, user: str, text: str, on_done=None) -> dict:
    text = _text(text)
    t = _own(trip_id, user)
    if t["status"] in (store.BOOKING, store.BOOKED):
        raise BookingError(409, "This trip is being booked. Plan a new trip to change it.")
    if t["status"] == store.LOCKED:
        raise BookingError(409, "This plan is locked. Unlock it to change it.")
    if t["status"] == store.QUESTION:
        return _rerun(t, "answer", text, (store.QUESTION,), on_done)
    if not (t["state"].get("understanding")):
        raise BookingError(409, "There's no plan to change yet.")
    return _rerun(t, "refine", text, (store.PLANNED, store.FAILED), on_done)


def choose_flight(trip_id: str, user: str, flight_id: str) -> dict:
    """Switch to one of the alternatives, or to the cheaper fare the watch found.
    Only the itinerary is laid out again."""
    t = _own(trip_id, user)
    if t["status"] == store.LOCKED:
        raise BookingError(409, "This plan is locked. Unlock it to switch flights.")
    if t["status"] not in (store.PLANNED,):
        raise BookingError(409, "Only a finished plan can switch flights.")
    known = _known_offers(t["state"])
    if str(flight_id) not in known:
        raise BookingError(404, "That flight isn't in this plan any more.")
    return _rerun(t, "switch", str(flight_id), (store.PLANNED,))


def _rerun(t: dict, mode: str, text: str, from_statuses: tuple[str, ...], on_done=None) -> dict:
    run = store.claim_run(t["id"], from_statuses)
    if run is None:
        raise BookingError(409, "The plan is still being worked on. Try again in a moment.")
    _spawn(t["id"], run, mode, text, on_done)
    return {"tripId": t["id"], "run": run}


def _spawn(trip_id: str, run: int, mode: str, text: str, on_done=None) -> None:
    """Plan on a background thread; on_done(trip) runs when it ends (Slack posts the outcome)."""
    _RUNS.submit(_run_safely, trip_id, run, mode, text, on_done)


def _text(text) -> str:
    text = str(text or "").strip()
    if not text or len(text) > MAX_TEXT:
        raise BookingError(400, f"Describe the trip in 1–{MAX_TEXT} characters.")
    return text


def _own(trip_id: str, user: str) -> dict:
    t = store.get(trip_id)
    if not t:
        raise BookingError(404, "Trip not found.")
    if t["user_id"] != user:
        raise BookingError(403, "This trip belongs to someone else.")
    return t


def get(trip_id: str) -> dict:
    t = store.get(trip_id)
    if not t:
        raise BookingError(404, "Trip not found.")
    return t


# --- planning run -----------------------------------------------------------------------


def _run_safely(trip_id: str, run: int, mode: str, text: str, on_done=None) -> None:
    t = store.get(trip_id)
    had_plan = bool(t and t["state"].get("understanding") and t["plan"] and t["plan"].get("days"))
    try:
        _run(trip_id, run, mode, text)
    except Exception as e:  # noqa: BLE001 — the page and Slack get a sentence, the log the traceback
        log.exception("planning trip %s (%s) failed", trip_id, mode)
        message = (
            str(e) if isinstance(e, (und.UnderstandError, steps.StepError)) else "Planning failed. Try again."
        )
        store.add_event(trip_id, run, "error", {"message": message})
        # A failed change leaves the earlier plan in place.
        store.update(trip_id, status=store.PLANNED if had_plan else store.FAILED)
    if on_done:
        try:
            on_done(store.get(trip_id))
        except Exception:  # noqa: BLE001
            log.exception("trip %s: run-done hook failed", trip_id)


def _run(trip_id: str, run: int, mode: str, text: str) -> None:
    t = store.get(trip_id)
    state = t["state"]
    state["owner"] = t["user_id"]  # whose travel policy grade applies (policy/rank.py, badges.py)
    before = state.get("understanding")
    seen_days = (state.get("itinerary") or {}).get("days") or []
    emit = lambda kind, data=None: store.add_event(trip_id, run, kind, data)  # noqa: E731

    if mode == "switch":
        u = before
        todo: set[str] = set()
        _switch_flight(state, text)
        change = (
            f"Switched to the {state['flights']['public']['chosen']['name']} flight; keep everything else."
        )
        emit("understood", {"facts": u["facts"], "trip": _trip_info(u), "reply": "", "steps": []})
        emit("flights", {"flights": state["flights"]["public"]})
    else:
        state.setdefault("conversation", [])
        if mode != "start":
            state["conversation"].append(text)
        u = und.understand([text] if mode != "start" else state["conversation"], previous=before)
        if mode == "start" and state.get("package"):
            from traveldesk import packages

            u = packages.apply_settings(u, state["package"]["settings"])
        todo = set(STEPS) if mode != "refine" or not state.get("flights_ok") else und.changed_steps(before, u)
        if _edits_only(mode, before, u, seen_days):
            todo = set()  # nothing is searched for a change to the days, even after a failed search
        state["understanding"] = u
        emit(
            "understood",
            {"facts": u["facts"], "trip": _trip_info(u), "reply": u["reply"], "steps": sorted(todo)},
        )
        if u["question"] and (u["missing"] or mode != "refine"):
            question = {"text": u["question"], "options": u["options"], "all": u.get("questions") or []}
            plan = _plan(trip_id, store.QUESTION, state, question=question)
            store.update(trip_id, status=store.QUESTION, state=state, plan=plan)
            emit("question", question)
            return
        if mode == "refine":
            state.pop("price_drop", None)  # a new search replaces any earlier suggestion
        change = text if mode == "refine" else ""

    errors = [e for e in state.get("errors", []) if e["step"] not in todo and e["step"] != "itinerary"]
    results = _run_steps(u, todo, emit, state, errors)
    state.update(results)
    state["errors"] = errors
    note = u.get("reply") or ""
    if mode != "switch" and _edits_only(mode, before, u, seen_days):
        _edit_days(trip_id, state, u, text, seen_days, emit)
        return
    problems: list[str] | None = None
    for attempt in range(2):  # lay out, check, and once more with the problems
        try:
            state["itinerary"] = itinerary.build(
                u,
                (state.get("flights") or {}).get("public"),
                (state.get("stay") or {}).get("public"),
                (state.get("destination") or {}).get("places") or [],
                errors,
                note if mode != "start" else "",
                weather=(state.get("destination") or {}).get("weather") or [],
                problems=problems,
                change=change if seen_days else "",
                previous_days=seen_days,
            )
        except steps.StepError as e:
            if attempt == 0 or not state.get("itinerary"):
                errors.append({"step": "itinerary", "message": str(e)})
                state.setdefault("itinerary", {"days": [], "tips": [], "reply": ""})
            break
        plan = _plan(trip_id, store.PLANNED, state)
        problems = [
            f"{r['label']}: {r['detail']}"
            for r in checks.failed(plan["checks"])
            if r["id"] in checks.ITINERARY_CHECKS
        ]
        if not problems:
            break
        log.info("trip %s: itinerary failed checks, laying out again: %s", trip_id, problems)
    plan = _plan(trip_id, store.PLANNED, state)
    store.update(trip_id, status=store.PLANNED, state=state, plan=plan)
    emit("plan", plan)


def _edits_only(mode: str, before: dict | None, u: dict, seen_days: list[dict]) -> bool:
    """A change that asks for no new flight, stay or dates is made as edits to the
    days the traveller has, so nothing else in them moves. What the change asks
    decides it, not what failed before: a flight search that failed at planning
    is searched again only when the traveller asks for something that needs it."""
    return (
        mode == "refine"
        and bool(seen_days)
        and bool(before)
        and not und.changed_steps(before, u)
        and (before["start_date"], before["end_date"]) == (u["start_date"], u["end_date"])
    )


def _edit_days(trip_id: str, state: dict, u: dict, text: str, seen_days: list[dict], emit) -> None:
    laid = state.get("itinerary") or {}
    try:
        e = itinerary.edit(
            u,
            seen_days,
            text,
            (state.get("flights") or {}).get("public"),
            (state.get("stay") or {}).get("public"),
            (state.get("destination") or {}).get("places") or [],
        )
    except steps.StepError as err:
        e = {
            "days": seen_days,
            "reply": "",
            "notDone": f"Couldn't change the days right now ({err}). Try again.",
        }
    state["itinerary"] = {
        "days": e["days"],
        "tips": laid.get("tips") or [],
        "reply": e["reply"] or u.get("reply") or "",
        "notDone": e["notDone"],
    }
    plan = _plan(trip_id, store.PLANNED, state)
    store.update(trip_id, status=store.PLANNED, state=state, plan=plan)
    emit("plan", plan)


def _run_steps(u: dict, todo: set[str], emit, state: dict, errors: list[dict]) -> dict:
    """Flights, stays and the destination side by side, each with a timeout.
    Events go out as each finishes; the stay is chosen once the flight price is
    known (it gets what the budget leaves). Steps not in `todo` keep their result."""
    out: dict = {}
    user = state.get("owner")
    # Travel policy: the best in-policy flight is chosen (None: no policy, the order is left alone).
    prefer = policy_rank.flight_preference(user) if "flights" in todo else None

    def step(name: str):
        return (
            functools.partial(steps.flights, prefer=prefer)
            if name == "flights" and prefer
            else getattr(steps, name)
        )

    futures = {_POOL.submit(step(name), u): name for name in STEPS if name in todo}
    deadline = time.monotonic() + config.PLAN_STEP_TIMEOUT
    stays_found = None
    pending = set(futures)
    while pending:
        done, pending = wait(
            pending, timeout=max(0.0, deadline - time.monotonic()), return_when=FIRST_COMPLETED
        )
        if not done:
            break
        for f in done:
            name = futures[f]
            try:
                result = f.result()
            except steps.StepError as e:
                errors.append({"step": name, "message": str(e)})
                emit(name, {"error": str(e)})
                _clear(out, name)
                continue
            except Exception:  # noqa: BLE001 — one failed step never stops the others
                log.exception("plan step %s failed", name)
                errors.append({"step": name, "message": f"Couldn't get the {_STEP_NAME[name]}. Try again."})
                emit(name, {"error": errors[-1]["message"]})
                _clear(out, name)
                continue
            if name == "flights":
                out["flights"], out["flights_ok"] = result, True
                emit("flights", {"flights": result["public"]})
            elif name == "stays":
                stays_found = result
            else:
                out["destination"] = {
                    "weather": result["weather"],
                    "places": result["places"],
                    "note": steps.forecast_note(u, result["weather"]),
                }
                emit("destination", {"weather": result["weather"], "places": result["places"]})
    for f, name in futures.items():
        if f in pending:
            f.cancel()
            errors.append({"step": name, "message": f"The {_STEP_NAME[name]} took too long. Try again."})
            emit(name, {"error": errors[-1]["message"]})
            _clear(out, name)
    flights_state = out.get("flights", state.get("flights"))
    if stays_found is not None or ("stays" not in todo and "flights" in todo and state.get("stay")):
        out["stay"] = _pick_stay(
            u, stays_found or (state.get("stay") or {}).get("found"), flights_state, errors, user
        )
        if "stays" in todo or out["stay"] != state.get("stay"):
            emit("stays", {"stay": (out["stay"] or {}).get("public")})
    return out


def _clear(out: dict, step: str) -> None:
    """A failed step leaves no earlier result behind (it would no longer match the trip)."""
    if step == "flights":
        out["flights"], out["flights_ok"] = None, False
    elif step == "stays":
        out["stay"] = None
    else:
        out["destination"] = None


_STEP_NAME = {"flights": "flights", "stays": "hotels", "destination": "weather and places"}


def _pick_stay(
    u: dict, found: dict | None, flights_state: dict | None, errors: list[dict], user: str | None = None
) -> dict | None:
    if not found:
        return None
    flight_price = _flight_price(flights_state)
    left = u.get("budget")
    if left:
        # The hotel gets what the budget leaves after flights, the buffer and,
        # when the budget covers the whole trip, the estimated food, local
        # transport and entries (the airport transfer at its 20 km default).
        left = left / (1 + costs.BUFFER_SHARE) - (flight_price or 0)
        if (u.get("budget_covers") or "all") == "all":
            left -= costs.other_costs(u)
    style = u.get("stay_style") or "any"
    best = steps.choose_stay(found["rates"], style, left)
    rate, alt = best, None
    status = policy_rank.stay_status(user, steps._nights(u), u.get("destination_city"))
    if status and best is not None and status(best) != "in":
        # Travel policy: the best in-policy hotel; the overall best is shown after it.
        inside = steps.choose_stay([r for r in found["rates"] if status(r) == "in"], style, left)
        if inside is not None:
            rate, alt = inside, best
    if not rate:
        errors.append({"step": "stays", "message": "No hotel fits what's left of the budget after flights."})
        return {"found": found, "public": None, "rate": None}
    out = {"found": found, "public": steps.stay_view(rate, u, found["searched_at"]), "rate": rate}
    if alt is not None:
        out["policy_alt"] = {"rate": alt, "view": steps.stay_view(alt, u, found["searched_at"])}
    return out


def _flight_price(flights_state: dict | None) -> float | None:
    chosen = ((flights_state or {}).get("public") or {}).get("chosen")
    return chosen.get("price") if chosen else None


# --- the public plan -------------------------------------------------------------------


def _trip_info(u: dict) -> dict:
    nights = None
    if u.get("start_date") and u.get("end_date"):
        nights = (date.fromisoformat(u["end_date"]) - date.fromisoformat(u["start_date"])).days
    return {
        "from": u.get("origin_city") or "",
        "to": u.get("destination_city") or "",
        "start": u.get("start_date"),
        "end": u.get("end_date"),
        "pax": u.get("pax") or 1,
        "nights": nights,
    }


def _plan(trip_id: str, status: str, state: dict, *, question: dict | None = None) -> dict:
    u = state.get("understanding") or {}
    flights_public = (state.get("flights") or {}).get("public") or {"chosen": None, "alternatives": []}
    stay = (state.get("stay") or {}).get("public")
    dest = state.get("destination") or {}
    laid = state.get("itinerary") or {"days": [], "tips": [], "reply": ""}
    fare = _flight_price(state.get("flights"))  # one traveller's fare: see costs.flight_cost
    flights_cost = None if fare is None else costs.flight_cost(fare, u.get("pax") or 1)
    parts = [p for p in (flights_cost, stay and stay.get("price")) if p is not None]
    drop = state.get("price_drop")
    cost = None
    if u.get("start_date") and status != store.QUESTION:
        chosen = flights_public.get("chosen")
        airport = steps.airport_point((chosen.get("out") or {}).get("destination")) if chosen else None
        cost = costs.table(
            u, chosen, stay, airport, flights_public.get("alternatives") or [],
            ((state.get("stay") or {}).get("found") or {}).get("rates") or [],
        )  # fmt: skip
    plan = {
        "tripId": trip_id,
        "status": status,
        "facts": u.get("facts") or [],
        "question": question,
        "trip": _trip_info(u),
        "budget": u.get("budget"),
        # The whole trip (live prices + labelled estimates) once dates are known.
        "total": cost["total"] if cost else (sum(parts) if parts else None),
        "currency": config.CURRENCY,
        "days": laid["days"],
        "flights": flights_public,
        "stay": stay,
        "weather": dest.get("weather") or [],
        "weatherNote": dest.get("note"),
        "places": itinerary.mark_in_plan(dest.get("places") or [], laid["days"]),
        "tips": laid["tips"],
        "hold": state.get("hold"),
        "priceDrop": drop and {"flightId": drop["id"], "price": drop["price"], "was": drop["was"]},
        "booking": None,
        "errors": state.get("errors") or [],
        "reply": question["text"] if question else (laid.get("reply") or u.get("reply") or ""),
        "refines": question["options"] if question else [],
        "questions": [{"text": q["text"], "options": q["options"]} for q in (question or {}).get("all") or []]
        or ([{"text": question["text"], "options": question["options"]}] if question else []),
        "costs": cost,
        "headsUp": _heads_up(u, cost) if status != store.QUESTION else [],
        "checks": [],
        # What the last change asked for that the layout couldn't do.
        "notDone": laid.get("notDone") or "",
        "layoutRequests": u.get("layout_requests") or [],
        "cart": state.get("cart") if status in (store.LOCKED, store.BOOKING, store.BOOKED) else None,
    }
    if plan["notDone"]:
        plan["headsUp"].insert(0, "Not changed: " + plan["notDone"])
    if status != store.QUESTION and laid["days"]:
        plan["checks"] = checks.run(u, plan)
        plan["headsUp"] += [ln for ln in checks.heads_up(plan["checks"]) if ln not in plan["headsUp"]]
    if question:
        plan["question"] = {"text": question["text"], "options": question["options"]}
    return policy_badges.plan(plan, state, _owner(trip_id, state), _known_offers(state))


def _owner(trip_id: str, state: dict) -> str | None:
    """The traveller whose policy grade applies: the plan's owner."""
    if state.get("owner"):
        return state["owner"]
    t = store.get(trip_id)
    return t["user_id"] if t else None


_COST_FACTS = ("origin", "dates", "pax", "budget", "trip_type", "budget_covers")


def _heads_up(u: dict, cost: dict | None) -> list[str]:
    """What the traveller should know or confirm before booking, most important first."""
    out = events.warnings(u)  # holidays and festivals: season risks go at the top
    if cost and cost.get("overBy"):
        fixes = "; ".join(f"{f['text']} (saves ₹{f['saves']:,})" for f in cost["fixes"])
        out.append(
            f"Over budget by ₹{cost['overBy']:,}."
            + (f" Cheapest changes: {fixes}." if fixes else " Nothing cheaper was found.")
        )
    if cost and cost.get("missing"):
        out.append(f"{' and '.join(cost['missing'])} not priced yet, so the total is incomplete.")
    assumed = [f["label"] for f in u.get("facts") or [] if not f.get("said") and f.get("key") in _COST_FACTS]
    if assumed:
        out.append("Assumed: " + ", ".join(assumed) + ". Please confirm or tell me what to change.")
    if (u.get("destination_country") or "IN") != "IN":
        out.append("Visa and entry rules aren't checked here: check them for your passport before booking.")
    return out


def view(trip_id: str, user: str | None = None) -> dict:
    """The stored plan with the booking's current progress. Any signed-in traveller
    may open a shared link (read only); booking details only for the owner.
    TODO(security): restrict to the owner once accounts go beyond travellers.json (web/plan_api.py)."""
    t = get(trip_id)
    plan = t["plan"] or _plan(trip_id, t["status"], t["state"])
    # Badges against the live policy (a stored plan may date from an older version).
    plan = policy_badges.plan(plan, t["state"], t["user_id"], _known_offers(t["state"]))
    plan = {**plan, "status": t["status"], "owner": t["user_id"] == user}
    if user and t["user_id"] == user:
        plan["booking"] = _booking_view(t)
    return plan


# --- flights: switching, hold, watch ------------------------------------------------------


def _known_offers(state: dict) -> dict[str, dict]:
    f = (state.get("flights") or {}).get("private") or {}
    out = {str(o.get("id")): o for o in f.get("offers") or []}
    if f.get("split"):
        out[str(f["split"]["id"])] = f["split"]
    if drop := state.get("price_drop"):
        out[str(drop["id"])] = drop["offer"]
    return out


def _switch_flight(state: dict, flight_id: str) -> None:
    f = state["flights"]
    priv = f["private"]
    drop = state.get("price_drop")
    if drop and str(drop["id"]) == flight_id:
        offer = drop["offer"]
        priv["search_id"] = drop["search_id"]  # booked from the search that found it
        others = [o for o in priv["offers"] if str(o.get("id")) != priv["chosen_id"]][:2]
        priv["offers"] = [offer, *others]
        priv["split"] = None
        state.pop("price_drop", None)
    else:
        offer = _known_offers(state)[flight_id]
    is_split = bool(priv.get("split")) and offer is priv["split"]
    alternatives = [o for o in priv["offers"] if str(o.get("id")) != flight_id][:2]
    priv["chosen_id"] = flight_id
    f["public"] = {
        "chosen": steps.flight_view(offer, priv["split"] if is_split else None),
        "alternatives": [steps.flight_view(o) for o in alternatives],
    }
    if hold := state.get("hold"):
        hold["checked_at"] = 0  # watch the new fare from the next round


def _signature(offer: dict) -> tuple:
    """The same flights at the same times, whatever the offer id of the search."""
    return tuple(
        (str(s.get("flight_no") or ""), str(s.get("departure") or "")[:16])
        for s in steps.flight_scope.segments(offer)
    )


def _search_again(priv: dict) -> dict:
    """The planned route searched again for the whole party. Each offer's price is one
    adult's fare (compat.as_offer_dict), as the planner's first search gave it, so the
    fares compare and costs.flight_cost multiplies it by the travellers once."""
    r = priv["route"]
    return supplier_compat.search_flights(
        r["origin"],
        r["destination"],
        r["date_from"],
        return_from=r.get("return_from"),
        adults=r.get("passengers") or 1,
    )


def hold(trip_id: str, user: str) -> dict:
    """LetsFG can't hold a flight fare: the fare is searched again now (so booking
    uses a fresh search), its price is watched until the trip is booked, and the
    stay's rate keeps the 6-hour price hold LetsFG gives every searched rate."""
    t = _own(trip_id, user)
    if t["status"] != store.PLANNED:
        raise BookingError(409, "Only a finished plan can be held.")
    state = t["state"]
    message = _recheck_fare(state, "hold")
    held = _start_watching(state)
    plan = _plan(trip_id, store.PLANNED, state)
    plan["reply"] = message or "Watching the flight price. I'll tell you if it drops."
    store.update(trip_id, state=state, plan=plan)
    store.add_event(trip_id, t["run"], "hold", {"hold": held, "message": plan["reply"]})
    return {"heldUntil": held["heldUntil"], "watching": True, "message": plan["reply"], "plan": plan}


def _recheck_fare(state: dict, doing: str) -> str:
    """Search the chosen flight again so booking uses a fresh search. The fare
    message when its price moved; 409 when it isn't on sale any more."""
    priv = ((state.get("flights") or {}).get("private")) or {}
    if not priv.get("chosen_id"):
        raise BookingError(409, f"This plan has no flight to {doing}.")
    message = ""
    chosen = _known_offers(state).get(priv["chosen_id"])
    if chosen and not (priv.get("split") and chosen is priv["split"]):
        fresh = _search_again(priv)
        if fresh.get("status") != "ok":
            raise BookingError(502, fresh.get("message") or "Couldn't check the fare right now.")
        same = next((o for o in fresh["offers"] if _signature(o) == _signature(chosen)), None)
        if not same:
            raise BookingError(
                409, f"That flight isn't on sale any more. Pick another flight, then {doing} the plan."
            )
        was, now = offer_logic.price(chosen), offer_logic.price(same)
        priv["search_id"] = fresh["search_id"]
        priv["offers"] = [same, *[o for o in priv["offers"] if str(o.get("id")) != priv["chosen_id"]]]
        priv["chosen_id"] = str(same.get("id"))
        state["flights"]["public"]["chosen"] = steps.flight_view(same)
        if was and now and abs(now - was) >= 1:
            message = f"The fare is now {_money(now)} (was {_money(was)})."
    return message


def _start_watching(state: dict) -> dict:
    stay = (state.get("stay") or {}).get("public")
    held = {
        "heldUntil": stay.get("rateHeldUntil") if stay else None,
        "watching": True,
        "since": datetime.now().isoformat(timespec="seconds"),
        "checked_at": time.time(),
    }
    state["hold"] = held
    return held


# --- lock and cart ------------------------------------------------------------------------


def lock(trip_id: str, user: str) -> dict:
    """Make the plan final: the fare is searched again (so checkout books a fresh
    fare), its price is watched, and the plan becomes a cart. Nothing in the plan
    changes until it is unlocked."""
    t = _own(trip_id, user)
    if t["status"] == store.LOCKED:
        return {"plan": view(trip_id, user), "message": "This plan is already locked."}
    if t["status"] != store.PLANNED:
        raise BookingError(409, "Only a finished plan can be locked.")
    state = t["state"]
    message = _recheck_fare(state, "lock")
    _start_watching(state)
    state["cart"] = _cart(state)
    plan = _plan(trip_id, store.LOCKED, state)
    plan["reply"] = " ".join(p for p in (message, "Plan locked. Review your cart, then check out.") if p)
    store.update(trip_id, status=store.LOCKED, state=state, plan=plan)
    store.add_event(trip_id, t["run"], "locked", {"plan": plan})
    return {"plan": view(trip_id, user), "message": plan["reply"]}


def unlock(trip_id: str, user: str) -> dict:
    t = _own(trip_id, user)
    if t["status"] == store.PLANNED:
        return {"plan": view(trip_id, user), "message": "This plan isn't locked."}
    if t["status"] != store.LOCKED:
        raise BookingError(409, "This trip is being booked and can't be unlocked.")
    state = t["state"]
    state.pop("cart", None)
    plan = _plan(trip_id, store.PLANNED, state)
    plan["reply"] = "Plan unlocked. Tell me what to change."
    store.update(trip_id, status=store.PLANNED, state=state, plan=plan)
    store.add_event(trip_id, t["run"], "unlocked", {"plan": plan})
    return {"plan": view(trip_id, user), "message": plan["reply"]}


def cart_item(trip_id: str, user: str, item_id: str, included: bool) -> dict:
    """Leave the stay out of the cart (book only the flight) or put it back.
    The flight can't be left out: it is what the stay is booked after."""
    t = _own(trip_id, user)
    if t["status"] != store.LOCKED:
        raise BookingError(409, "Lock the plan first to change the cart.")
    state = t["state"]
    cart = state.get("cart") or _cart(state)
    item = next((i for i in cart["items"] if i["id"] == item_id), None)
    if not item:
        raise BookingError(404, "That isn't in the cart.")
    if item["required"] and not included:
        raise BookingError(409, f"The {item['kind']} can't be left out of the cart.")
    item["included"] = bool(included)
    _cart_total(cart)
    state["cart"] = cart
    plan = _plan(trip_id, store.LOCKED, state)
    plan["reply"] = (
        ("Added " if included else "Left out ")
        + item["title"]
        + ("." if included else ". Book it yourself later if you still need it.")
    )
    store.update(trip_id, state=state, plan=plan)
    store.add_event(trip_id, t["run"], "cart", {"plan": plan})
    return {"plan": view(trip_id, user), "message": plan["reply"]}


def _cart(state: dict) -> dict:
    """What checkout books, priced from the plan: the flight (fare just re-checked)
    and the stay. Food, transport and entries are paid on the trip."""
    u = state.get("understanding") or {}
    info = _trip_info(u)
    chosen = ((state.get("flights") or {}).get("public") or {}).get("chosen")
    stay = (state.get("stay") or {}).get("public")
    pax = info["pax"]
    who = f"{pax} traveller" + ("s" if pax != 1 else "")
    items = []
    if chosen:
        route = f"{info['from']} → {info['to']}" + (" and back" if chosen.get("back") else "")
        items.append(
            {
                "id": "flight",
                "kind": "flight",
                "title": f"{route} · {chosen['name']}",
                "sub": " · ".join(p for p in (chosen.get("sub"), who) if p),
                "price": chosen.get("price"),
                "required": True,
                "included": True,
                "note": "Booked first, with the usual approval and payment."
                + (" Two tickets." if chosen.get("twoTickets") else ""),
            }
        )
    if stay and (state.get("stay") or {}).get("rate"):
        nights = stay.get("nights")
        items.append(
            {
                "id": "stay",
                "kind": "stay",
                "title": stay["name"],
                "sub": " · ".join(
                    p
                    for p in (
                        f"{nights} night{'s' if nights != 1 else ''}" if nights else "",
                        stay.get("sub"),
                    )
                    if p
                ),
                "price": stay.get("price"),
                "required": False,
                "included": True,
                "note": "Booked 24 hours after the flight is ticketed (LetsFG sells them a day apart).",
            }
        )
    cart = {
        "items": items,
        "currency": config.CURRENCY,
        "lockedAt": datetime.now().isoformat(timespec="seconds"),
        "notInCart": "Food, local transport and entry tickets are paid during the trip.",
    }
    return _cart_total(cart)


def _cart_total(cart: dict) -> dict:
    cart["total"] = round(sum(i["price"] or 0 for i in cart["items"] if i["included"]), 2)
    return cart


def _money(v: float) -> str:
    return f"₹{v:,.0f}" if config.CURRENCY == "INR" else f"{v:,.0f} {config.CURRENCY}"


def check_price(t: dict, slack_client=None) -> dict | None:
    """One watch round for a held trip: a cheaper fare on the same route (no more
    stops than the chosen one; nonstop if that was asked) is saved as a suggestion
    and pushed to the page and Slack. Nothing is switched without the traveller."""
    state = t["state"]
    priv = ((state.get("flights") or {}).get("private")) or {}
    chosen = (state["flights"]["public"] or {}).get("chosen") if state.get("flights") else None
    if not chosen or not priv.get("route"):
        return None
    state["hold"]["checked_at"] = time.time()
    fresh = _search_again(priv)
    drop = None
    if fresh.get("status") == "ok":
        max_stops = (chosen.get("out") or {}).get("stops") or 0
        fits = [
            o
            for o in fresh["offers"]
            if offer_logic.price(o) is not None and offer_logic.stops(o) <= max_stops
        ]
        best = min(fits, key=lambda o: offer_logic.price(o), default=None)
        was = chosen.get("price")
        if best and was and offer_logic.price(best) <= was - config.PLAN_DROP_MIN_INR:
            drop = {
                "id": str(best.get("id")),
                "price": offer_logic.price(best),
                "was": was,
                "offer": best,
                "search_id": fresh["search_id"],
            }
    if drop and (state.get("price_drop") or {}).get("price") != drop["price"]:
        state["price_drop"] = drop
        plan = _plan(t["id"], t["status"], state)
        plan["reply"] = (
            f"Price drop: the {steps.flight_view(drop['offer'])['name']} fare is {_money(drop['price'])} (yours is {_money(drop['was'])})."
        )
        store.update(t["id"], state=state, plan=plan)
        store.add_event(t["id"], t["run"], "price_drop", {"priceDrop": plan["priceDrop"], "plan": plan})
        _tell_slack(t, plan["reply"] + " Open the plan to switch, or keep your fare.", slack_client)
        return drop
    store.update(t["id"], state=state)
    return None


def keep_fare(trip_id: str, user: str) -> dict:
    """The traveller keeps their fare: the suggestion goes away, watching goes on."""
    t = _own(trip_id, user)
    state = t["state"]
    state.pop("price_drop", None)
    plan = _plan(trip_id, t["status"], state)
    store.update(trip_id, state=state, plan=plan)
    return plan


# --- booking --------------------------------------------------------------------------


def book(trip_id: str, user: str, details: dict | None = None, policy_reason: str | None = None) -> dict:
    """Book the chosen flight the way the /book page does (the bot books it after
    the usual checks and approvals; a missing passenger detail answers 409
    `needs`). LetsFG sells a flight and a stay for the same traveller at least 24
    hours apart, so the stay is queued and booked once the flight is ticketed and
    the gap has passed."""
    t = _own(trip_id, user)
    if t["status"] == store.PLANNED:
        raise BookingError(409, "Lock the plan first, then check out the cart.")
    if t["status"] != store.LOCKED:
        raise BookingError(
            409,
            "This trip can't be booked now."
            if t["status"] != store.BOOKING
            else "This trip is already being booked.",
        )
    state = t["state"]
    cart = state.get("cart") or _cart(state)
    with_stay = any(i["id"] == "stay" and i["included"] for i in cart["items"])
    priv = ((state.get("flights") or {}).get("private")) or {}
    if not priv.get("chosen_id") or not (priv.get("search_id") or priv.get("split")):
        raise BookingError(409, "This plan has no flight to book.")
    search = Search(
        id=f"plan-{trip_id}",
        user=user,
        text=f"{priv.get('request') or t['request']} (planned trip {trip_id})",
        status="ok",
        route=priv["route"],
        search_id=priv.get("search_id") or (priv.get("split") or {}).get("outbound", {}).get("_search_id"),
        offers=[o for o in priv["offers"] if o is not priv.get("split")],
        found=priv.get("found") or 0,
        split=priv.get("split"),
    )
    # Travel policy, checked now on the server: the stay here, the flight in confirm_and_book.
    # One reason covers both; nothing is booked unless both may go ahead.
    stay = state.get("stay") or {}
    u = state.get("understanding") or {}
    stay_ev = None
    if stay.get("rate") and with_stay:
        stay_ev = policy_service.rate(
            stay["rate"], user, nights=steps._nights(u), city=u.get("destination_city")
        )
        policy_guard.check(stay_ev, policy_reason, what="The stay")
    row_id = web_booking.confirm_and_book(
        search,
        priv["chosen_id"],
        user,
        details,
        **({"policy_reason": policy_reason} if policy_reason else {}),
    )
    if stay_ev:
        policy_service.record(
            ref_type="plan_stay",
            ref_id=trip_id,
            kind="hotel",
            user=user,
            evaluation=stay_ev,
            reason=policy_guard.clean_reason(policy_reason) if stay_ev["status"] != "in" else None,
            summary=f"{(stay.get('public') or {}).get('name') or 'Stay'} · {u.get('destination_city') or ''}",
        )
    state["flight_booking"] = row_id
    if stay.get("rate") and with_stay:
        state["stay_booking"] = {
            "status": "queued",
            "message": "Booked once the flight is ticketed and LetsFG allows it (24 hours later).",
        }
    state.setdefault("hold", {})["watching"] = False
    store.update(trip_id, status=store.BOOKING, state=state)
    t = store.get(trip_id)
    store.add_event(trip_id, t["run"], "booking", {"booking": _booking_view(t)})
    return {"booking": _booking_view(t)}


def _booking_view(t: dict) -> dict | None:
    state = t["state"]
    row_id = state.get("flight_booking")
    if not row_id:
        return None
    try:
        f = web_booking.booking_status(row_id, t["user_id"])
        flight = {
            "bookingId": row_id,
            "status": f["status"],
            "message": f["message"],
            "pnr": f.get("pnr"),
            "ticketUrl": f.get("ticket_url"),
            "payUrl": f.get("pay_url") or f.get("approve_url"),
        }
    except BookingError as e:
        flight = {"bookingId": row_id, "status": "unknown", "message": e.message}
    sb = state.get("stay_booking")
    stay = (
        {k: sb.get(k) for k in ("status", "message", "confirmation")} | {"bookAfter": sb.get("book_after")}
        if sb
        else None
    )
    return {"flight": flight, "stay": stay}


def advance_stay(t: dict, now: float | None = None) -> None:
    """Move a queued stay along: wait for the flight's ticket, then the 24-hour gap,
    then book (or, with DRY_RUN on, say what would be booked), then poll."""
    now = now or time.time()
    state = t["state"]
    sb = state.get("stay_booking")
    if not sb or sb["status"] in ("booked", "failed", "cancelled", "dry_run", "needs_you"):
        return
    row = db.get(state["flight_booking"]) or {}
    flight_status = row.get("status")
    changed = False
    if sb["status"] == "queued":
        if flight_status in (
            "failed",
            "cancelled",
            "expired",
            "payment_blocked",
            "approval_expired",
            "no_match",
        ):
            sb |= {"status": "cancelled", "message": "The flight wasn't booked, so the stay wasn't either."}
            changed = True
        elif flight_status == "picked" and config.DRY_RUN:
            sb |= {
                "status": "dry_run",
                "message": "DRY_RUN is on: the stay would be booked 24 hours after the flight.",
            }
            changed = True
        elif flight_status == "completed":
            when = datetime.fromtimestamp(now) + timedelta(hours=config.PLAN_HOTEL_GAP_HOURS)
            sb |= {
                "status": "waiting",
                "book_after": when.isoformat(timespec="minutes"),
                "message": f"Books after {when:%d %b %H:%M} (LetsFG sells the stay 24 hours after the flight).",
            }
            changed = True
    elif sb["status"] == "waiting" and now >= datetime.fromisoformat(sb["book_after"]).timestamp():
        sb |= _book_stay(t)
        changed = True
    elif sb["status"] == "booking" and sb.get("job_id"):
        hotels = get_hotel_supplier(hotel_store.supplier_of((state.get("stay") or {}).get("rate")))
        try:
            r = hotels.get_booking(sb["job_id"], trace_id=new_trace_id())
        except SupplierError as e:
            if not e.retryable:
                raise
            r = None  # status not readable right now: asked again next round
        if r and r.state == "confirmed":
            sb |= {
                "status": "booked",
                "confirmation": r.confirmation,
                "message": f"Stay booked: {r.hotel_name or ''} {r.room or ''}".strip(),
            }
            changed = True
        elif r and r.state in ("failed", "needs_attention"):
            sb |= {
                "status": "failed",
                "message": r.message or "The stay couldn't be booked. Nothing was charged.",
            }
            changed = True
    if changed:
        state["stay_booking"] = sb
        status = store.BOOKED if sb["status"] == "booked" and flight_status == "completed" else t["status"]
        store.update(t["id"], state=state, status=status)
        t = store.get(t["id"])
        store.add_event(t["id"], t["run"], "booking", {"booking": _booking_view(t)})
        _tell_slack(t, f"Your stay: {sb['message']}")


def _book_stay(t: dict) -> dict:
    state = t["state"]
    u, stay = state["understanding"], state["stay"]
    rate, city = stay["rate"], stay["found"]["city"]
    if u["pax"] > 1:
        return {
            "status": "needs_you",
            "message": "The stay needs every guest's name. Book it from LetsFG for the group.",
        }
    if config.DRY_RUN:
        return {"status": "dry_run", "message": "DRY_RUN is on: the stay would be booked now."}
    # Travel policy again, just before the booking call: a block since checkout stops it here.
    ev = policy_service.rate(rate, t["user_id"], nights=steps._nights(u), city=u.get("destination_city"))
    if ev and ev["status"] == "out" and ev.get("mode") == "block":
        return {
            "status": "needs_you",
            "message": "The stay is out of the travel policy now: "
            + "; ".join(policy_guard.messages(ev))
            + ". Change the stay in the plan.",
        }
    p = traveller_profile.load(t["user_id"]) or {}
    title = {"m": "Mr", "f": "Ms"}.get(str(p.get("gender") or "").lower()[:1], "Mr")
    found = stay["found"]
    supplier = hotel_store.supplier_of(rate)
    hotel, room = hotel_store.read_rate(rate, found, currency=config.CURRENCY)
    req = HotelBookingRequest(
        hotel=hotel,
        rate=room,
        query=HotelQuery(
            city=hotel_store.city_from_stored(city, supplier),
            check_in=date.fromisoformat(u["start_date"]),
            check_out=date.fromisoformat(u["end_date"]),
            adults=1,
        ),
        guests=(Guest(title, p.get("given_name"), p.get("family_name"), p.get("date_of_birth")),),
        email=p.get("email"),
        phone=p.get("phone"),
        idempotency_key=f"plan-{t['id']}-stay",
    )
    r = get_hotel_supplier(supplier).book(req, trace_id=new_trace_id())
    if r.state == "pending":
        return {"status": "booking", "job_id": r.supplier_ref, "message": "Booking the stay…"}
    if r.state == "blocked" and r.available_from:
        # book_after is read as the server's local time, as LetsFG's IST time always was.
        local = r.available_from.astimezone(IST).replace(tzinfo=None)
        return {
            "status": "waiting",
            "book_after": local.isoformat(timespec="minutes"),
            "message": r.message or "LetsFG allows the stay later.",
        }
    if r.state == "price_changed":
        now = r.new_total_paise / 100 if r.new_total_paise is not None else None
        return {
            "status": "needs_you",
            "message": f"The stay costs more now ({_money(now) if now else 'a new price'}). Change the stay in the plan to book it.",
        }
    return {"status": "failed", "message": r.message or "The stay couldn't be booked."}


# --- background job -------------------------------------------------------------------


def watch_once(slack_client=None) -> None:
    """Price checks for held trips that are due, then the queued stays."""
    now = time.time()
    for t in store.watched():
        try:
            hold_ = t["state"].get("hold") or {}
            start_date = (t["state"].get("understanding") or {}).get("start_date")
            if (
                t["status"] in (store.PLANNED, store.LOCKED)
                and hold_.get("watching")
                and start_date
                and date.fromisoformat(start_date) > trip.today()
                and now - (hold_.get("checked_at") or 0) >= config.PLAN_WATCH_HOURS * 3600
            ):
                check_price(t, slack_client)
            if t["state"].get("stay_booking"):
                advance_stay(store.get(t["id"]), now)
        except Exception:  # noqa: BLE001 — one trip never stops the watch
            log.exception("plan watch failed for trip %s", t["id"])


def start_watcher(stop: threading.Event | None = None, interval: float = 60.0) -> threading.Thread:
    stop = stop or threading.Event()

    def loop():
        while not stop.wait(interval):
            watch_once()

    th = threading.Thread(target=loop, daemon=True, name="plan-watch")
    th.start()
    return th


# --- Slack -----------------------------------------------------------------------------


def _tell_slack(t: dict, text: str, slack_client=None) -> None:
    if t.get("source") != "slack" or not t.get("slack_channel"):
        return
    try:
        if slack_client is None:
            from traveldesk.web import slack_out

            slack_client = slack_out.client()
        slack_client.chat_postMessage(channel=t["slack_channel"], thread_ts=t["slack_ts"], text=text)
    except Exception:  # noqa: BLE001 — Slack being down never stops planning
        log.warning("couldn't post trip %s update to Slack", t["id"])
