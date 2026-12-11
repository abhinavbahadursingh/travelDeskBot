# Architecture

High-level map only. Call order lives in [FLOW.md](FLOW.md); decisions in
[DECISIONS.md](DECISIONS.md). Supplier research: [supplier-context.md](supplier-context.md),
[tbo/OPEN_QUESTIONS.md](tbo/OPEN_QUESTIONS.md).

## What it is

Wayvik (package `traveldesk`): a corporate travel desk. Travellers ask in Slack or on the web
page, the bot searches live fares and hotels, a model picks or plans, and the booking itself is
plain Python against a supplier (LetsFG today, TBO being built).

The web front end (dashboard, `/book`, `/plan`, `/hotels`, `/trips`, admin, `/gst`) is a
separate repo, `../traveldeskbot-UI`. Its Vite server proxies `/api/*` to this repo's web service.

## Processes

Three long-running processes share one SQLite file (`DATABASE_PATH`, default `traveldesk.db`).

| Process | Start | Role |
|---|---|---|
| Slack bot | `python -m traveldesk` | Socket Mode app: `/traveldesk`, DMs, confirm cards, booking, polling. Also books rows the web marked `web_confirmed` (background sweeper). |
| Web service | `python -m traveldesk.web` | Plain `http.server` JSON API (+ SSE for plan streams) for the UI repo. Never books flights itself: it hands confirmed rows to the bot. Runs the planner's watcher. |
| Ops scheduler | `python -m traveldesk.ops.scheduler` | APScheduler jobs: fare-drop/schedule watchdog, daily leakage digest, group-booking poll, ledger catch-up, TBO reconcile (every minute) + sector refresh. |

`deploy/launchd/` + `scripts/install-launchd.sh` keep them running on macOS.

## Modules (`src/traveldesk/`)

| Module | Responsibility |
|---|---|
| `slack/` | Slack UI. `app.py` is the bot (commands, actions, modals, booking threads, payment/ticket watchers). `plan.py`, `policy.py`, `round_trip.py`, `share.py`: Slack blocks for those features. |
| `web/` | HTTP API. `server.py` routes; one `*_api.py` / module per area: `searches`+`offers`+`booking` (/book), `plan_api`, `hotel_search_api`, `hotels_api`, `trips_api`, `policy_api`, `packages_api`, `admin*`, `user_auth`, `user_ids*`, `digilocker`, `passenger`. `slack_out.py` is the web's only Slack sender. |
| `agents/` | The model layer. `claude_agent.py`: route extraction, flight pick (Haiku ↔ Sonnet routing), usage accounting; `confirm()` hands off to deterministic booking. `local_llm.py`: optional local Qwen for extract/pick with fallback. `booking_rule.py`: the company pick rule. `get_agent()` selects the module. |
| `booking/` | Deterministic booking against LetsFG (`letsfg_booking.py`), traveller profiles + validation, trip shape (one-way/round/split), fare choice, ticket policy, city/country data. No model calls. |
| `plan/` | Trip planner: understand (model) → flights + stays + destination in parallel → itinerary (model) → checks → costs → plan. Hold / lock → cart → checkout. `store.py` persists trips + events. |
| `hotels/` | Standalone hotel search/booking (`search.py`) and hotel details (`details.py`). |
| `policy/` | Travel policy: versioned rules, evaluation of an offer against a traveller's grade, badges, ranking, and `guard.py` (server-side re-check right before any booking). |
| `trips/` | Saved & shared trips: snapshot, access checks, share links, rate limiting, events. |
| `packages.py` | Curated holiday/pilgrimage packages: tagged planner requests, no prices, no bookings. |
| `clients/` | External HTTP clients: `letsfg_rest.py` (LetsFG REST), `open_data.py` (Open-Meteo, Wikipedia). |
| `ops/` | Ops layer on SQLAlchemy + Alembic: `models.py`, `records.py` (requests → bookings → ledger), `flow.py`, `legacy.py` (mirror bot bookings into ops tables), `watchdog`, `digest`, `group`, `gst*`, `invoices`, `fx`, `notify`, `scheduler`, `settings`. |
| `ops/supplier/` | Supplier abstraction. `base.py` (`Supplier`, neutral `Offer`/`SearchQuery`…), `flight_provider.py` (multi-step `FlightProvider`), `hotel_base.py` (`HotelSupplier`). Impls: `letsfg.py`, `letsfg_hotels.py`, `tbo/` (TBO flights: client, search, quote, SSR, booking sessions, reconcile, post-booking, `cert` CLI; built against mocks, no staging run yet), `tbo_hotels.py` (stub). `compat.py` is a temporary bridge to LetsFG-shaped dicts. |
| `storage/` | `db.py`: raw sqlite3 for the bot's `bookings`, `ai_usage` and other bot tables. `secure_store.py`: encrypted passport/DOB (`TRAVELDESK_DATA_KEY`). |
| `config.py` | `.env` + `travellers.json` from the project root (`$TRAVELDESK_HOME` or cwd). `ops/settings.py` is the pydantic-settings equivalent for ops. |
| `activity.py`, `timing.py` | Observability: every outbound HTTP / model call into `activity_log`; per-search stage timings into `request_timings`. |

## Data stores

- **SQLite `traveldesk.db`**, two access styles in one file:
  - bot tables (`bookings`, `ai_usage`, plan/trip/hotel tables…) via `storage/db.py`, schema
    created/migrated in place on connect;
  - `ops_*` tables via SQLAlchemy, schema owned by Alembic (`migrations/versions/0001…0011`; 0011 = TBO flight sessions, tokens, API log, sectors).
    `OPS_DATABASE_URL` can point ops elsewhere.
- **`travellers.json`**: Slack user → traveller profile, grade, admin flag.
- **Secure store**: encrypted passport/DOB blobs; never in plain tables.
- `logs/`: file logs and timing log.

## External services

| Service | Used by | For |
|---|---|---|
| Slack (Socket Mode + Web API) | `slack/`, `web/slack_out.py`, `ops/notify.py` | UI, DMs, ops alerts |
| Anthropic API | `agents/claude_agent.py`, `plan/understand.py`, itinerary | extract, pick, plan |
| Local Qwen (optional) | `agents/local_llm.py` | extract/pick, falls back to Anthropic |
| LetsFG REST | `clients/letsfg_rest.py`, `ops/supplier/letsfg*.py` | flight + hotel search, book, status, pay links |
| TBO staging (no credentials yet) | `ops/supplier/tbo/` | flights: search → quote → SSR → book → ticket, cancel/reissue; `tbo-cert` |
| Open-Meteo, Wikipedia, Google Places | `clients/open_data.py`, `plan/sights.py`, hotel details | destination info |
| DigiLocker | `web/digilocker.py` | verified ID import (last 4 chars only) |

## How data moves (one paragraph per path)

**Flight request (Slack or `/book`).** Text → `agents` extracts the route → `ops/supplier`
searches (via `compat` for legacy readers) → policy evaluates offers → model picks (Slack) or
traveller picks (web) → a `bookings` row + confirm card → on confirm, `booking/letsfg_booking`
books with the validated profile → bot polls status → PNR/pay link back to Slack/web →
`ops/legacy` mirrors the ticket into the ops ledger.

**Trip plan (`/plan`).** Web → `plan/service` on a background thread → events in the plan store
→ SSE to the page. Lock builds a cart; checkout sends the flight through the normal booking path
(`web_confirmed` → bot) and queues the stay, booked by the web's watcher after the flight tickets.

**Ops.** Scheduler jobs read ops tables, call `get_supplier()` for price checks, write snapshots
and events, notify Slack.

## Boundaries worth knowing

- Money-affecting steps (book, ticket, pay) never go through a model.
- Only the Slack bot process issues LetsFG flight bookings; the web process marks rows and waits.
- Channels (Slack, web) talk to the supplier interfaces, never a supplier's wire API. TBO wire
  names exist only in `ops/supplier/tbo/models.py`.
- Policy badges shown to users are advisory; `policy/guard.py` re-evaluates on the server.
