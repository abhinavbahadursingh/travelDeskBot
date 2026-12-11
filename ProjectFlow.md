<a id="top"></a>

<div align="center">

# 🧭 ProjectFlow

### The Wayvik backend, end to end

`traveldesk-bot` · 🐍 Python 3.12 · 💬 Slack bot · 🖥️ JSON API · ⏱️ ops scheduler · 🗄️ one SQLite file

</div>

> [!NOTE]
> This is the full reference for this repository (Python package `traveldesk`). Every statement
> points at the code it came from as `path::function`. Paths are relative to `src/traveldesk/`
> unless they start with `tests/`, `migrations/`, `deploy/`, `scripts/` or `docs/`.

### 🏷️ How to read this file

| Marker | Meaning |
|---|---|
| **[UNVERIFIED]** | Could not be confirmed from the code alone |
| **[DEAD CODE?]** | Defined, but no caller found in `src/` (tests may still use it) |
| ✅ / ❌ / ⚠️ | Built and working / not built / works with a caveat |
| 🔓 🧑 🔒 🛡️ 🧑‍💼 | API auth: open · signed-in traveller · always signed in · admin panel · travel admin |
| 🤖 💬 🖥️ ⏱️ | Bot process · Slack · web service · ops scheduler |

### 📊 At a glance

| | | | |
|:-:|:-:|:-:|:-:|
| **3**<br/>long-running processes | **1**<br/>SQLite file, shared | **137**<br/>Python files (~36.7k lines) | **1,624**<br/>tests, no network |
| **2**<br/>flight suppliers (LetsFG ✅, TBO ⚠️ built, not live) | **6**<br/>scheduled ops jobs | **11**<br/>Alembic migrations | **6**<br/>kinds of model call |

### 🗺️ The whole system in one picture

```mermaid
flowchart LR
    U(["🧑 Traveller"]) --> SL["💬 Slack"]
    U --> UI["🖥️ Web pages<br/>(UI repo)"]
    SL --> BOT["🤖 Bot"]
    UI --> WEB["🖥️ Web API"]
    BOT --> AI["🧠 Models<br/>read + pick"]
    WEB --> AI
    BOT --> SUP["✈️🏨 Suppliers<br/>LetsFG · TBO"]
    WEB --> SUP
    WEB -. "web_confirmed row" .-> BOT
    BOT --> DB[("🗄️ traveldesk.db")]
    WEB --> DB
    OPS["⏱️ Ops scheduler"] --> DB
    OPS --> SUP
    OPS --> SL
```

> [!IMPORTANT]
> 🔐 **The three safety rules that shape everything:**
> 1. No model is ever in the money path: book, ticket, pay and cancel are plain Python.
> 2. Only the 🤖 bot books flights. The 🖥️ web service marks a row and the bot picks it up.
> 3. Prices and offers are always re-read on the server; nothing from the browser or a Slack card is trusted.

## 📑 Table of contents

| | | |
|---|---|---|
| 🧭 [1. Overview](#1-overview) | 🏗️ [2. Architecture](#2-architecture-diagram) | 🗂️ [3. Folder structure](#3-folder-structure) |
| 🔄 [4. Request lifecycle](#4-request-lifecycle) | ⚙️ [5. Core flows](#5-core-flows-step-by-step) | 🗄️ [6. Data model](#6-data-model) |
| 🔌 [7. API reference](#7-api-reference) | 🧠 [8. LLM / AI layer](#8-llm--ai-layer) | 🌐 [9. Integrations](#9-external-integrations) |
| ⏱️ [10. Background jobs](#10-background-jobs--async) | 🔐 [11. Auth](#11-auth--permissions) | 💾 [12. State & caching](#12-state--caching) |
| 🎛️ [13. Configuration](#13-configuration) | 🚨 [14. Errors & logging](#14-error-handling--logging) | 🚀 [15. Deployment](#15-deployment--environments) |
| 🧪 [16. Testing](#16-testing) | ⚠️ [17. Known issues](#17-known-issues-tech-debt--risks) | ❓ [18. FAQ](#18-faq) |
| 📖 [19. Glossary](#19-glossary) | | |

**⚙️ Core flows:**
💬 [5.1 Slack search](#51-slack-flight-request--pick--confirm-card) ·
🎫 [5.2 Confirm → ticket](#52-confirm--book--ticket-letsfg) ·
🖥️ [5.3 Web /book](#53-web-book-search-choose-book) ·
🗺️ [5.4 Planner](#54-trip-planner-plan-and-traveldesk-plan) ·
🏨 [5.5 Hotels](#55-standalone-hotels-hotels) ·
👥 [5.6 Group](#56-group-booking-admins) ·
📒 [5.7 Ops ledger](#57-ops-ledger-watchdog-digest) ·
✈️ [5.8 TBO](#58-tbo-flights-built-not-live) ·
🔗 [5.9 Saved trips](#59-saved--shared-trips) ·
🪪 [5.10 IDs](#510-ids-and-digilocker)

---

<a id="1-overview"></a>

## 🧭 1. Overview

> [!TIP]
> **In short:** Wayvik takes a travel request in Slack or on the web, finds fares and hotels, lets a model read the request and suggest a pick, then books with plain Python.

```mermaid
mindmap
  root((🧭 Wayvik))
    💬 Ask
      Slack command and DMs
      Web book page
      Web plan page
    ✈️ Book
      Flights via LetsFG
      Hotels via LetsFG
      TBO flights, built not live
    📏 Control
      Travel policy guard
      Requester-only confirm
      DRY_RUN on by default
    📒 Ops
      Ledger and GST
      Fare watchdog
      Daily leakage digest
      Group bookings
    🔗 Share
      Saved trips
      Share links and votes
```

**What it does.** Wayvik is a corporate travel desk. Employees ask for a flight in Slack
(`/traveldesk Delhi to Mumbai Tuesday morning` or a DM) or on a web page. The backend:
1. reads the request with a model;
2. searches live fares with plain Python;
3. picks a flight by the company rule, in Python first and with a model only when the rule is unclear;
4. asks the traveller to confirm;
5. books through a supplier (LetsFG today) with deterministic Python.

It also plans whole trips (flights + stay + day-by-day itinerary), books standalone hotels, enforces
a travel policy, saves and shares trips, and keeps an ops ledger with GST, a fare watchdog and a
daily "leakage" digest. Sources: `slack/app.py` module help text (`HELP`), `agents/claude_agent.py`
docstring, `docs/ARCHITECTURE.md`.

**Who uses it.**

| User | Where | Code |
|---|---|---|
| Travellers (employees listed in `travellers.json`) | Slack bot; web pages `/book`, `/plan`, `/hotels`, `/trips`, ID's page | `slack/app.py`, `web/server.py` |
| Travel admins (`TRAVEL_ADMIN_SLACK_IDS` or `"admin": true`) | Group bookings, travel policy, GST summary | `ops/group.py`, `web/policy_api.py`, `slack/app.py::start_request` |
| Admin-panel accounts | `/admin` console: travellers, activity feed, policy | `web/admin.py`, `web/admin_auth.py` |
| Ops | Slack ops channel: alerts, daily digest | `ops/notify.py`, `ops/digest.py` |

The web front end is a **separate repo** (`../traveldeskbot-UI`); its Vite server proxies `/api/*`
to this backend (`web/server.py` docstring: "the page reaches it through the UI's dev/preview server
proxy").

**Tech stack** (versions from `requirements.lock` / `requirements-dev.lock`, runtime from `.venv`):

| Layer | Choice | Version |
|---|---|---|
| Language | Python | 3.12 (`.python-version`; `.venv` runs 3.12.16; `pyproject.toml` requires `>=3.12,<3.13`) |
| Slack | slack-bolt (Socket Mode), slack-sdk | 1.30.0, 3.47.0 |
| Web server | stdlib `http.server.ThreadingHTTPServer` (no framework) | stdlib (`web/server.py::main`) |
| HTTP client | httpx | 0.28.1 |
| LLM SDK | anthropic | 0.125.0 |
| Database | SQLite (WAL), one file `traveldesk.db` | SQLite 3.54.1 |
| ORM / migrations (ops tables) | SQLAlchemy, Alembic | 2.1.9, 1.20.1 |
| Settings | python-dotenv (bot), pydantic-settings (ops) | 1.2.4, 2.16.3 (pydantic 2.13.5) |
| Scheduler | APScheduler (BlockingScheduler) | 3.11.3 |
| Crypto | cryptography (Fernet) | 50.0.2 |
| Data | airportsdata (airport → tz), holidays (festival warnings) | 20261126, 0.83 |
| Tests / lint | pytest, ruff | 8.4.2, 0.17.5 |
| Cache / queue | **None**: in-process memory + SQLite tables + threads | — |
| Hosting | One macOS machine under launchd (`deploy/launchd/`) | — |

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="2-architecture-diagram"></a>

## 🏗️ 2. Architecture diagram

> [!TIP]
> **In short:** Three processes share one SQLite file. Slack talks to the 🤖 bot, the web pages talk to the 🖥️ web API, and the ⏱️ scheduler runs ops jobs.

```mermaid
flowchart LR
    subgraph Clients
        SL["Slack workspace<br/>/traveldesk, DMs, buttons"]
        UI["traveldeskbot-UI (separate repo)<br/>Vite proxy → /api/*"]
    end

    subgraph Host["One machine (launchd)"]
        BOT["Slack bot process<br/>python -m traveldesk<br/>slack/app.py::main"]
        WEB["Web service process<br/>python -m traveldesk.web<br/>web/server.py::main<br/>127.0.0.1:8787"]
        OPS["Ops scheduler process<br/>python -m traveldesk.ops.scheduler<br/>ops/scheduler.py::main"]
        DB[("SQLite traveldesk.db (WAL)<br/>bot tables (raw sqlite3)<br/>+ ops_* tables (SQLAlchemy/Alembic)")]
        FILES[["travellers.json · .env · logs/"]]
        LLM_LOCAL["Local Qwen (optional)<br/>mlx_lm.server :8080"]
    end

    subgraph External
        ANTH["Anthropic API<br/>Haiku / Sonnet"]
        LFG["LetsFG REST<br/>flights + hotels"]
        TBO["TBO Air API (staging)<br/>built, no credentials"]
        METEO["Open-Meteo"]
        WIKI["Wikipedia"]
        FX["Frankfurter (ECB FX)"]
        DL["DigiLocker OAuth"]
    end

    SL <-- "Socket Mode (websocket)" --> BOT
    UI -- "HTTP JSON + SSE" --> WEB
    WEB -- "chat.postMessage (web/slack_out.py)" --> SL
    OPS -- "alerts, digest (ops/notify.py)" --> SL

    BOT <--> DB
    WEB <--> DB
    OPS <--> DB
    BOT --- FILES
    WEB --- FILES

    BOT --> ANTH
    WEB --> ANTH
    BOT -.-> LLM_LOCAL
    WEB -.-> LLM_LOCAL
    BOT --> LFG
    WEB --> LFG
    OPS --> LFG
    OPS -.-> TBO
    WEB --> METEO
    WEB --> WIKI
    OPS --> FX
    BOT --> FX
    WEB --> DL

    WEB -. "row status web_confirmed<br/>(polled every 5 s)" .-> BOT
```

Key point: **the web service never books flights itself.** It writes a `bookings` row in status
`web_confirmed`; the bot's watcher thread picks it up within `_WEB_SWEEP_SECONDS = 5` and books it
(`web/booking.py` docstring; `slack/app.py::_web_actions_watcher`, `start_web_confirmed`). Hotels
are the exception: the web service books stays itself (`hotels/search.py::book`,
`plan/service.py::_book_stay`).

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="3-folder-structure"></a>

## 🗂️ 3. Folder structure

> [!TIP]
> **In short:** Channels (`slack/`, `web/`) sit on top; models live only in `agents/` and `plan/`; anything that spends money is in `booking/` and `ops/supplier/`.

**🧱 How the layers depend on each other** (simplified: arrows show the usual direction of calls):

```mermaid
flowchart TB
    subgraph CH["📣 Channels"]
        slack["💬 slack/"]
        web["🖥️ web/"]
    end
    subgraph THINK["🧠 Decide"]
        agents["agents/<br/>models + pick rule"]
        plan["plan/<br/>trip planner"]
        policy["policy/<br/>rules + guard"]
    end
    subgraph DO["🛠️ Do · deterministic"]
        booking["booking/"]
        hotels["hotels/"]
        trips["trips/"]
    end
    subgraph EDGE["🔌 Outside world"]
        sup["ops/supplier/<br/>LetsFG · TBO"]
        clients["clients/<br/>REST, open data"]
    end
    subgraph KEEP["🗄️ Keep"]
        storage["storage/<br/>bot tables, secure store"]
        ops["ops/<br/>ledger, jobs"]
    end
    CH --> THINK
    CH --> DO
    THINK --> EDGE
    DO --> EDGE
    DO --> KEEP
    CH --> KEEP
```

```
traveldesk-bot/
├── src/traveldesk/
│   ├── __main__.py            # `python -m traveldesk` → slack.app.main
│   ├── config.py              # .env + travellers.json for the bot/web (module-level constants)
│   ├── activity.py            # activity_log: every outbound HTTP call, model call, inbound request
│   ├── timing.py              # per-search stage timings → request_timings, logs/timing.log
│   ├── packages.py, packages_seed.py  # curated holiday/pilgrimage packages (no prices)
│   ├── agents/                # the model layer: claude_agent (extract, pick), local_llm, booking_rule
│   ├── booking/               # deterministic LetsFG booking, traveller profile, trip shape, fare choice
│   ├── clients/               # letsfg_rest (LetsFG REST), open_data (Open-Meteo, Wikipedia)
│   ├── slack/                 # the Slack bot (app.py) + block builders (plan, policy, round_trip, share)
│   ├── web/                   # JSON API: server.py router + one module per area
│   ├── plan/                  # trip planner: understand → steps → itinerary → checks → costs; store
│   ├── hotels/                # standalone hotel search/booking; hotel details popup
│   ├── policy/                # travel policy: rules, evaluate, guard, badges, service, models
│   ├── trips/                 # saved & shared trips: service, access, snapshot, ratelimit, events
│   ├── storage/               # db.py (raw sqlite3 bot tables), secure_store.py (Fernet blobs)
│   └── ops/                   # ops layer on SQLAlchemy: models, records, ledger, GST, FX, jobs
│       ├── scheduler.py       # APScheduler process and job list
│       └── supplier/          # Supplier protocol + LetsFG / TBO adapters
│           └── tbo/           # TBO Universal Air API (flights), built against mocks
├── migrations/                # Alembic (ops_* tables only), versions 0001–0011
├── tests/                     # pytest (72 test_*.py files incl. tests/ops/, tests/ops/tbo/); eval/ harness
├── deploy/launchd/            # plist templates: bot + ops scheduler
├── scripts/                   # install-launchd.sh, seed_packages.py, compare_local_vs_sonnet.py
├── docs/                      # ARCHITECTURE, FLOW, DECISIONS, CONSTRAINTS, CHANGELOG, tbo/
├── pyproject.toml, requirements*.lock, uv.lock, alembic.ini, .pre-commit-config.yaml
└── .env.example, travellers.example.json   # templates (real .env / travellers.json are git-ignored)
```

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="4-request-lifecycle"></a>

## 🔄 4. Request lifecycle

> [!TIP]
> **In short:** A plain `http.server` thread reads the body, routes by path, checks the session header, runs the handler and logs the call. There is no framework and no middleware stack.

**🚦 Routing and auth decisions in `web/server.py`:**

```mermaid
flowchart TD
    A["📨 HTTP request"] --> B{"Body ≤ 16 KB<br/>and a JSON object?"}
    B -- no --> E1["❌ 413 / 400"]
    B -- yes --> C{"Prefix module?<br/>trips · hotels · places<br/>policy · digilocker · ids"}
    C -- yes --> MOD["module.handle<br/>(does its own sign-in check)"]
    C -- no --> D{"Matches Api.routes?"}
    D -- no --> E2["❌ 404 Not found"]
    D -- yes --> F{"Which area?"}
    F -- "/api/admin/*" --> G["🛡️ admin_auth.require<br/>X-Admin-Session"]
    F -- "/api/book/*, /api/plan*" --> H["🧑 user_auth.require<br/>X-User-Session<br/>body.user = session user"]
    F -- "open paths" --> I["handler"]
    G --> I
    H --> I
    MOD --> J
    I --> J{"Result"}
    J -- "BookingError" --> K["⚠️ 4xx {error, …}"]
    J -- "other exception" --> L["💥 500, generic message"]
    J -- ok --> N["✅ JSON · no-store"]
```

One web request traced end to end: `POST /api/book/searches` (start a flight search on the /book page).

1. **Entry.** `ThreadingHTTPServer` gives each connection a thread; `Handler.do_POST` →
   `_timed("POST")` → `_dispatch` (`web/server.py::make_handler`).
2. **Body parsing / limits.** `_dispatch` reads at most `_MAX_BODY = 16 KB` (ID uploads: larger,
   signed-in only), returns 413 / 400 for oversize or invalid JSON, requires a JSON object.
3. **Routing.** `Api.handle` first tries the prefix-routed modules (`trips_api`, `hotel_search_api`,
   `hotels_api`, `places_api`, `policy_api`, `digilocker`, `/api/ids`), then the regex table
   `Api.routes`.
4. **Auth middleware (inline, not a framework).** `/api/admin/*` → `admin_auth.require(headers)`
   (`X-Admin-Session`). `/api/book/*` (except `/travellers`, `/login`) and `/api/plan*` →
   `_as_signed_in` → `user_auth.require` (`X-User-Session`), which **overwrites `body["user"]` with
   the session's user** and refuses a different one (403). Off when `WEB_LOGIN_REQUIRED=false`.
5. **Rate limiting.** No global limiter. Per-route in-memory limiters: `/api/join` and hotel-details
   share links (`trips_api.JOIN_PER_CLIENT` 30/min, `JOIN_PER_TOKEN` 60/min), `/api/places` (60/min per
   client), hotel search 12/min and hotel book 6/min per user (`web/hotel_search_api.py`), sign-in
   lockout 5 failures → 300 s (`user_auth`, `admin_auth`).
6. **Handler.** `Api.start_search` validates text length (1–300), `_trip_fields`, that the user is a
   traveller (`web/booking.py::require_traveller`), then `SearchStore.start` → returns **202** with a
   job id.
7. **Service (background).** The job runs on the `web-search` thread pool (`SEARCH_WORKERS`, default
   16): `web/searches.py::find_offers` → `agents.claude_agent.extract_trip` (Haiku or local model) →
   supplier search → `web/offers` picks; results kept in memory for 30 min.
8. **Logging.** `_timed` records an `http_in` row in `activity_log` and a `http method= path=
   status= ms=` line in `logs/timing.log` (`activity.record`, `traveldesk.timing` logger).
9. **Response.** `_send`: JSON, `Cache-Control: no-store`. Uncaught exceptions → 500 with a generic
   message; the traceback goes to the log only.
10. The page then polls `GET /api/book/searches/<id>` until `status != "running"`.

```mermaid
sequenceDiagram
    autonumber
    participant P as /book page (UI repo)
    participant H as Handler (_timed/_dispatch)
    participant A as Api.handle
    participant U as user_auth
    participant S as SearchStore (web-search pool)
    participant AG as claude_agent.extract_trip
    participant M as Haiku / local model
    participant SUP as ops.supplier (LetsFG)
    participant DB as SQLite

    P->>H: POST /api/book/searches {text, trip?} + X-User-Session
    H->>A: handle(method, path, body, headers)
    A->>U: _as_signed_in → require(headers)
    U-->>A: slack id (body.user overwritten)
    A->>S: start(user, text, trip)
    S-->>P: 202 {id, status: "running"}
    S->>AG: find_offers(text)
    AG->>M: route extraction (JSON schema)
    M-->>AG: {origin, destination, date_from, …}
    AG->>DB: ai_usage row
    AG->>SUP: search (combined fare + one-way legs if round trip)
    SUP-->>S: offers
    H->>DB: activity_log http_in row
    loop until status ≠ running
        P->>H: GET /api/book/searches/<id>
        H-->>P: 200 picks + all bookable flights (+ policy badges)
    end
```

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="5-core-flows-step-by-step"></a>

## ⚙️ 5. Core flows, step by step

> [!TIP]
> **In short:** Ten flows. They all end in one of two places: a 🎫 flight booked by the bot, or a 🏨 stay booked by the web service. Every booking is mirrored into the 📒 ops ledger.

**🧭 Which flow feeds which:**

```mermaid
flowchart LR
    SL["💬 Slack request"] --> F1["5.1 Search + pick"]
    F1 --> F2["5.2 Confirm → ticket"]
    WB["🖥️ /book page"] --> F3["5.3 Web book"]
    F3 -- "web_confirmed row" --> F2
    PL["🗺️ /plan page or Slack plan"] --> F4["5.4 Planner"]
    F4 -- "flight" --> F3
    F4 -- "stay, via the hotel supplier" --> HS["🏨 hotel supplier"]
    HT["🏨 /hotels page"] --> F5["5.5 Hotels"] --> HS
    AD["👥 admin with @mentions"] --> F6["5.6 Group"]
    F2 --> F7["5.7 📒 Ledger + ops"]
    F6 --> F7
    F8["5.8 ✈️ TBO, not live"] -.-> F7
    F4 --> F9["5.9 🔗 Saved trips"]
    ID["🪪 ID's page"] --> F10["5.10 IDs + DigiLocker"]
```

<a id="51-slack-flight-request--pick--confirm-card"></a>

### 💬 5.1 Slack flight request → pick → confirm card

> [!TIP]
> **In short:** Read the request (Haiku) → search → Python pick rule (Sonnet only if unsure) → policy → confirmation card.

**Trigger.** `/traveldesk <text>` (`slack/app.py::traveldesk`) or a DM (`on_message`). Both call
`start_request`. Keywords route elsewhere first: `help`, `gst [month]` (admins), `share`, `plan`, a
group request with @mentions (`ops/group.py::is_group_request`).

**Functions in order.**
1. `start_request`: `traveller_profile.load(user)` (travellers.json + encrypted secure store);
   `traveller_profile.validate(for_booking=False)`; `traveller_profile.public_view` (strips sensitive
   fields before any model sees them); duplicate check `db.recent_pending_for` (same text within 300 s);
   posts "Searching flights…"; starts `run_search` on a thread.
2. `run_search` → `db.new_request` (bookings row, status `searching`, `request_key`) → `timing.start`.
3. `_run_search` → `agent.pick` → `claude_agent._pick_rest`:
   - `extract_trip(request, CLAUDE_HAIKU_MODEL)` → `_extract_route` → `_plain_json(..., schema=_ROUTE_SCHEMA, task_kind="extract")`
     (local Qwen first when enabled).
   - In parallel: `_start_split_searches` (round trips: two one-way searches) and `_search(ex)`
     (supplier search via `ops/supplier/compat`).
   - `_wrong_airports` → on a mismatch, **one Sonnet retry** of extract with a correction.
   - `_pick_from`: MAX_PRICE filter (`_bookable`), return-time filter, `on_offers` callback (posts top 5
     offers, `_post_top_offers`), then `_choose_one`:
     - `booking_rule.pick_offer` (Python) decides when it can (`ai_usage` row, provider `rule`);
     - otherwise `_pick_shortlist` (30 cheapest nonstop + 15 one-stop) → `_plain_json(task_kind="pick")` on Sonnet (or local);
     - Python checks the chosen id exists.
   - Round trips: `fare_choice.choose` decides combined fare vs two one-way tickets.
4. Back in `_run_search`: `policy/slack_pick.choose` keeps the pick if in policy, switches to the best
   in-policy offer, or asks the traveller to choose (status `policy_choice`).
5. `db.update(status="awaiting_confirm", price, details=picked)` → `_post_confirmation_card` (Block Kit
   card with Confirm / Cancel; optional auto-book countdown `AUTO_BOOK_SECONDS`).

**Data written.** `bookings` (status, details JSON), `ai_usage` (each model/rule decision),
`request_timings` (one row per search), `activity_log`.

**External calls.** Anthropic (extract; pick), LetsFG `/flights/search` (1 call, or 3 for round trips).

**LLM calls.** See [§8](#8-llm--ai-layer): extract (Haiku, schema), pick (Sonnet, free JSON), optional
extract retry (Sonnet).

**Failure handling.** Exceptions → row `failed` + ":x: Search failed" in the thread. `need_info` /
`no_match` → the thread accepts a reply, which re-runs the search with `"<original> — <reply>"`
(`_FOLLOW_UP_STATUSES`). Missing return date → buttons (`rt.return_question_blocks`).

```mermaid
sequenceDiagram
    autonumber
    actor T as Traveller
    participant B as Slack bot (app.py)
    participant AG as claude_agent
    participant R as booking_rule (Python)
    participant M as Anthropic
    participant L as LetsFG
    participant DB as SQLite
    T->>B: /traveldesk DEL to BOM tue morning
    B->>B: start_request: profile, validate, dedupe
    B->>DB: new_request (searching)
    B-->>T: "Searching flights…"
    B->>AG: pick(text, public profile)
    AG->>M: extract (Haiku, JSON schema)
    AG->>L: POST /flights/search
    L-->>AG: offers
    AG-->>T: top 5 offers (thread)
    AG->>R: pick_offer(request, offers)
    alt rule decides
        R-->>AG: offer_id
    else uncertain
        AG->>M: pick (Sonnet) from shortlist
        M-->>AG: {status, offer_id}
    end
    AG-->>B: picked
    B->>B: policy slack_pick.choose
    B->>DB: status awaiting_confirm
    B-->>T: confirmation card [Confirm] [Cancel]
```

<a id="52-confirm--book--ticket-letsfg"></a>

### 🎫 5.2 Confirm → book → ticket (LetsFG)

> [!TIP]
> **In short:** Two atomic claims and an idempotency key make a double booking impossible; then the bot polls until it has a PNR.

**🔁 Status of a `bookings` row** (main paths only; read `slack/app.py` for every transition):

```mermaid
stateDiagram-v2
    [*] --> searching: db.new_request
    searching --> awaiting_confirm: offer picked
    searching --> policy_choice: out of policy
    policy_choice --> awaiting_confirm: traveller chooses
    searching --> need_info
    searching --> no_match
    searching --> failed
    awaiting_confirm --> confirmed: claim_decision (Slack)
    awaiting_confirm --> web_confirmed: confirm_from_web
    web_confirmed --> confirmed: claim_status (bot sweep)
    awaiting_confirm --> expired: stale card or offer gone
    awaiting_confirm --> cancelled
    confirmed --> booking_started: claim_booking_start
    booking_started --> need_documents: supplier asks
    need_documents --> booking_started: details sent
    need_documents --> no_passport
    no_passport --> replaced: alternative chosen
    booking_started --> awaiting_payment: pay link
    awaiting_payment --> booking_in_progress: paid
    booking_started --> completed: ticket + PNR
    booking_in_progress --> completed: ticket + PNR
    booking_started --> timeout: 30 min, no ticket
    timeout --> completed: re-check finds it
    booking_in_progress --> needs_attention
    completed --> [*]
```

**Trigger.** Confirm button (`on_confirm` → `_handle_decision`), auto-book timer (`_auto_book`), or a
web confirmation (`web_confirmed` row picked up by `start_web_confirmed` → `_book_web_confirmed`).

**Functions in order.**
1. `_handle_decision`: requester-only (`actor != row["slack_user"]` → refused); row must be
   `awaiting_confirm`; stale card (`CONFIRM_CARD_MINUTES`, default 20) → `_reprice_stale_card`.
2. Policy guard on the server: `slack/policy.py::check_row` (block / require a reason via modal).
3. Missing passenger fields → `_request_passenger_details` opens a modal; submit →
   `_handle_passenger_details` saves to `secure_store`.
4. `db.claim_decision` (atomic `UPDATE … WHERE status='awaiting_confirm'`) → `_policy.record` →
   `run_booking` thread.
5. `run_booking` → `claude_agent.confirm`: `DRY_RUN` → returns without booking;
   `letsfg_booking.validate_traveller`; idempotency guard (existing `booking_ref` → skip);
   `db.claim_booking_start` (`confirmed → booking_started` atomically) → `letsfg_booking.book` →
   `letsfg_rest.book_flight` (`POST /flights/book` with `idempotency_key = td-<row>-<request_key>`,
   retried up to 2× on 429/5xx/transport errors; safe because of the key).
6. `_handle_book_result` routes the outcome:

   | Result | What happens |
   |---|---|
   | `need_info` | Ask for documents (`_handle_need_info`), then `run_document_retry` |
   | `payment_link` | `_start_payment_link` → `watch_payment` (reminders, escalation) |
   | `price_changed` / `offer_expired` | `reprice_and_reconfirm` (Slack) or `reprice_for_web` |
   | anything else | `_track_in_ops(pending)` → `watch_booking` |
7. `watch_booking` polls `letsfg_rest.get_booking` every `POLL_SECONDS` (45) for `POLL_MAX_MINUTES`
   (30). `_record_final_status` handles the outcome:
   - `completed` + PNR → row `completed`, `charged_amount`, then `_mirror_to_ops` (ops ledger) and the ticket message;
   - a split round trip's outbound starts `_start_return_leg`;
   - `failed` / `cancelled` → `_track_in_ops(failed|cancelled)` (the ledger debit becomes `void`).
8. Still not ticketed → status `timeout`; `_timeout_rechecker` thread re-checks every
   `TIMEOUT_RECHECK_MINUTES` for `TIMEOUT_RECHECK_HOURS`.

**Data.** `bookings` (status chain `awaiting_confirm → confirmed → booking_started → … → completed`),
`traveller_secure`, `ops_requests/ops_bookings/ops_ledger/ops_events` via `ops/legacy.py`,
`ops_policy_decisions`.

**LLM calls.** **None.** Book, status and payment are deterministic Python (`claude_agent.confirm`
docstring; `docs/CONSTRAINTS.md`). Note `confirm` labels its result `"model": CLAUDE_SONNET_MODEL`
even though no model is called (cosmetic).

**Failure handling.** Double clicks lose `claim_decision`; double bookings are prevented by
`claim_booking_start` + the LetsFG idempotency key; status-poll errors keep polling; bot restart →
`_resume_unfinished_bookings` restarts watchers; ops bookkeeping never blocks the booking (wrapped
`try/except` in `_track_in_ops`, `_mirror_to_ops`).

```mermaid
sequenceDiagram
    autonumber
    actor T as Traveller
    participant B as Slack bot
    participant DB as bookings
    participant L as LetsFG
    participant O as ops ledger
    T->>B: [Confirm]
    B->>B: requester? stale? policy guard? passenger details?
    B->>DB: claim_decision (awaiting_confirm → confirmed)
    B->>DB: claim_booking_start (confirmed → booking_started)
    B->>L: POST /flights/book (idempotency_key)
    alt accepted
        B->>O: track pending booking + pending debit
        loop every 45 s up to 30 min
            B->>L: GET /flights/bookings/{id}
        end
        L-->>B: completed + PNR
        B->>DB: completed, charged_amount
        B->>O: mirror: ticketed, debit confirmed
        B-->>T: Ticket issued! PNR …
    else pay link (card declined)
        B-->>T: secure payment link (+ reminders/escalation)
    else need_info / price changed
        B-->>T: details modal / re-priced card
    end
```

<a id="53-web-book-search-choose-book"></a>

### 🖥️ 5.3 Web /book: search, choose, book

> [!TIP]
> **In short:** The web page re-reads the offer on the server, writes a `web_confirmed` row, and the 🤖 bot books it within about 5 seconds.

**🤝 The web → bot handoff:**

```mermaid
sequenceDiagram
    autonumber
    participant P as 🖥️ /book page
    participant W as Web service
    participant DB as 🗄️ bookings
    participant B as 🤖 Bot (5 s sweep)
    participant L as LetsFG
    P->>W: POST /api/book/bookings {search, offer}
    W->>W: re-read offer from stored search,<br/>check details + policy
    W->>DB: new row → web_confirmed
    W-->>P: 201 {booking_id}
    B->>DB: claim_status(web_confirmed → confirmed)
    B->>L: book (idempotency key)
    loop page polls
        P->>W: GET /api/book/bookings/<id>
        W->>DB: read row
        W-->>P: stage, pay_url, PNR
    end
```

**Trigger.** The /book page (UI repo) calls the routes in [§7](#7-api-reference).

1. `POST /api/book/searches` → `SearchStore.start` → `find_offers` (same extract and airport check as
   Slack, **no model pick**: the traveller chooses) → `web/offers` builds the picks;
   `policy/badges.search_cards` adds policy badges.
2. Traveller chooses. Three ways in (`web/booking.py`):
   - `send_to_slack` → posts the standard Slack card via `web/slack_out.py`; confirm in Slack or on
     the page (`confirm_on_web`).
   - `confirm_and_book` → re-reads the offer from the server's stored search (`_chosen`), checks
     passenger details (`_ready_to_book`, 409 `needs`), policy (`_policy_check`) → `db.new_request` →
     `db.confirm_from_web(via=WEB_ONLY)` (status `web_confirmed`).
   - `book_group` (admins): one booking per traveller.
3. The bot books it (§5.2) within ~5 s; the page polls `GET /api/book/bookings/<id>`
   (`booking_status`) for stage, pay link, PNR.

**Failure handling.** 404 for expired searches (30 min TTL), 409 `needs` for missing details, 422
`field_errors`, 403 for someone else's search.

<a id="54-trip-planner-plan-and-traveldesk-plan"></a>

### 🗺️ 5.4 Trip planner (/plan and `/traveldesk plan`)

> [!TIP]
> **In short:** A model reads the request and lays out the days; flights, stays, weather and places come from real data, fetched in parallel.

**🔁 Status of a planner trip** (`plan/store.py`, `plan/service.py`):

```mermaid
stateDiagram-v2
    [*] --> planning: start
    planning --> question: facts missing
    question --> planning: answer
    planning --> planned
    planning --> failed
    planned --> planning: refine or switch flight
    failed --> planning: refine
    planned --> locked: lock (cart built)
    locked --> planned: unlock
    locked --> booking: book
    booking --> booked: flight ticketed and stay booked
    booked --> [*]
```

**Trigger.** `POST /api/plan` (`web/plan_api.py::create`) or Slack `plan …`
(`slack/plan.py::start`). Both use `plan/service.py`.

**Pipeline** (`plan/service.py` docstring, `_run`, `_run_steps`):
1. `store.create` → trips row (status `planning`); `_spawn` runs `_run_safely` on a thread.
2. **Understand**: `plan/understand.py::understand` → `_plain_json(CLAUDE_HAIKU_MODEL, schema=SCHEMA,
   task_kind="plan_understand", max_tokens=4000)`. Missing price-changing fields → up to 3 questions
   (status `question`; resumed by `answer`).
3. **Steps in parallel**, each with `PLAN_STEP_TIMEOUT` (150 s) (`plan/steps.py`): flights (LetsFG,
   same search as /book), stays (LetsFG hotels via `get_hotel_supplier`), destination (Open-Meteo
   weather, Wikipedia places).
4. **Itinerary**: `plan/itinerary.py::build` → `_plain_json(CLAUDE_HAIKU_MODEL, _SYSTEM,
   schema=SCHEMA, task_kind="plan_itinerary", max_tokens=12000)`. Python adds the timings and map
   points; the model names only refs.
5. **Checks**: `plan/checks.py::run`; a failed itinerary check re-runs `build` once with the problems.
6. **Costs**: `plan/costs.py::table` (live flight and hotel prices; everything else from the
   `ESTIMATES` table with sources).
7. Every step writes `trip_events`; the page streams them over SSE
   (`GET /api/plan/<id>/stream`, `plan_api.stream`).
8. Refine (`refine`) re-runs only the affected steps (`understand.changed_steps`); day-only edits use
   `itinerary.edit` (`task_kind="plan_edit"`, Haiku, 4000 tokens).
9. `hold` (re-check the fare, start the price watch) → `lock` (final, builds the cart) → `book`:
   - the flight goes through `web/booking.confirm_and_book` (§5.3), so the bot books it;
   - the stay is queued, because LetsFG sells a flight and a stay at least 24 h apart (`PLAN_HOTEL_GAP_HOURS`);
   - `watch_once` (the web service's `plan-watch` thread, every 60 s) re-checks held fares (`check_price`) and books due stays (`advance_stay` → `_book_stay`).

```mermaid
sequenceDiagram
    autonumber
    actor T as Traveller
    participant W as /api/plan
    participant S as plan.service (thread)
    participant M as Haiku
    participant L as LetsFG
    participant D as Open-Meteo/Wikipedia
    participant E as trip_events (SSE)
    T->>W: POST /api/plan {text}
    W->>S: start → 202 {tripId}
    S->>M: understand (schema)
    alt missing origin/destination/dates
        S->>E: question
        T->>W: POST /api/plan/<id>/answer
    end
    par flights
        S->>L: flight search
    and stays
        S->>L: hotel search
    and destination
        S->>D: weather + places
    end
    S->>M: itinerary (schema, 12k tokens)
    S->>S: checks → costs → plan
    S->>E: plan
    T->>W: hold → lock → book
    W->>W: flight: confirm_and_book (bot books)
    Note over S: stay queued, plan-watch books it after the ticket + 24 h
```

<a id="55-standalone-hotels-hotels"></a>

### 🏨 5.5 Standalone hotels (/hotels)

> [!TIP]
> **In short:** The page names a hotel and room only by their place in a stored search, so prices and booking ids never come from the browser.

```mermaid
sequenceDiagram
    autonumber
    participant P as 🏨 /hotels page
    participant H as hotels/search.py
    participant DB as 🗄️ hotel_searches / hotel_bookings
    participant S as Hotel supplier (LetsFG)
    P->>H: POST /api/hotel-search
    H->>S: search
    H->>DB: store query + results
    P->>H: GET …/hotels/<id> (rooms, each with a key)
    P->>H: POST …/book {hotel, room}
    H->>DB: look up the rate in the stored search
    H->>H: 📏 policy guard
    H->>DB: insert booking (idempotency key)
    H->>S: book
    P->>H: GET /api/hotel-bookings/<n>
    H->>S: status while in progress
```

`hotels/search.py`:
1. `search` stores the query and result in `hotel_searches`.
2. `hotel` returns one hotel's rooms, each with a `key`.
3. `book` names the hotel and room only by their place in the stored search ("prices and booking ids never come from the browser"), runs the policy check, and inserts `hotel_bookings` with an idempotency key.
4. It calls `get_hotel_supplier().book` and records the job id.
5. `booking_status` asks the supplier while the booking is in progress.

Rate-limited per user ([§4](#4-request-lifecycle)). Hotel details popup: `hotels/details.py`, from
the stored search only, cached 6 h.

<a id="56-group-booking-admins"></a>

### 👥 5.6 Group booking (admins)

> [!TIP]
> **In short:** One search and one pick, then one separate booking per traveller, tracked member by member in `ops_roster`.

**🔁 Status of each group member** (`ops/group.py`, `RosterStatus`):

```mermaid
stateDiagram-v2
    [*] --> ready: checks pass
    [*] --> needs_action: details missing, name mismatch, over cap
    needs_action --> ready: fixed, retry
    ready --> booking: Book N travellers (atomic claim)
    booking --> pending: supplier accepted
    booking --> booked: ticketed at once
    booking --> price_changed: fare moved past tolerance
    price_changed --> booking: admin approves
    booking --> dry_run: DRY_RUN
    booking --> needs_action: failed
    pending --> booked: group_poll sees the ticket
    ready --> cancelled
```

`ops/group.py` (module docstring):
1. `/traveldesk DEL to BOM 1 Dec morning for @asha @ravi` from a travel admin is a group request.
2. One pick, using the same picker.
3. Each traveller is checked (`check_member`): profile, Slack name match, details, passport validity, MAX_PRICE.
4. One card goes to the requester ("7 ready / 3 need action").
5. **[Book N travellers]** books each ready traveller separately through `ops/flow.py::book_one`: one passenger per booking, the supplier call outside the DB transaction, and a stable key `idempotency_key(request_id, traveler_id, attempt)`.
6. Roster state is held in `ops_roster`, with atomic claims `_claim_member` / `_claim_request`.
7. `poll_pending` (the scheduler's `group_poll`, every 5 min) follows tickets.

`GROUP_OFFER_MODE` is `per_traveller` (re-search before each traveller) or `shared`.
`PRICE_TOLERANCE_PCT` lets a re-priced fare go up by that much and still book.

<a id="57-ops-ledger-watchdog-digest"></a>

### 📒 5.7 Ops: ledger, watchdog, digest

> [!TIP]
> **In short:** Each booking gets one ledger debit that follows it: pending → confirmed when ticketed, void if it fails. The watchdog and the digest catch what slips through.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> pending: booking accepted
    pending --> confirmed: ticketed
    pending --> void: failed or cancelled
```

**🐕 Watchdog, every 3 hours** (`ops/watchdog.py`):

```mermaid
flowchart TD
    A["⏱️ run_watchdog"] --> B["due_bookings<br/>held or ticketed, not departed"]
    B --> C["supplier.price_check"]
    C --> D["save snapshot"]
    D --> E{"Fare down ≥ ₹500?"}
    E -- yes --> F["💸 alert: re-quote if held,<br/>notify if refundable"]
    D --> G{"Schedule moved ≥ 20 min?"}
    G -- yes --> H["🕒 DM traveller + ops"]
    F --> I["ops_events with dedupe_key"]
    H --> I
    I --> J["deliver_pending → Slack"]
```

- **Ledger** (`ops/records.py`): every booking is written as requests → bookings → a ledger debit,
  idempotent and in one transaction, keyed `debit:{supplier}:{supplier_ref}`. The debit follows the
  booking:

  | Booking state | Debit |
  |---|---|
  | pending | pending |
  | ticketed | confirmed |
  | failed / cancelled | void |

  Bot bookings get there through `ops/legacy.py::track_legacy_id` / `mirror_legacy_id`. Non-INR
  amounts are converted by `ops/fx.py` (Frankfurter, cached in `ops_fx_rates`). If FX is
  unavailable, `ledger_catchup` records the booking later.
- **GST** (`ops/gst.py`, `ops/invoices.py`, `ops/gst_report.py`): GSTIN validation and the rate table
  `ops/gst_rates.json`. Invoices are attached by CLI (`python -m traveldesk.ops.invoices attach …`).
- **Watchdog** (`ops/watchdog.py::run_watchdog`, every `WATCHDOG_INTERVAL_HOURS`):
  - For held/ticketed bookings not yet departed, it runs `price_check` and stores a snapshot.
  - Fare drop ≥ ₹500: a held booking is re-quoted; a refundable ticketed one is notified.
  - Schedule drift ≥ 20 min: the traveller and ops get a DM.
  - Alerts have dedupe keys in `ops_events`.
- **Digest** (`ops/digest.py::post_digest`, daily at `DIGEST_TIME_IST`, 19:00): buckets
  `charged_no_ticket`, `awaiting_payment`, `unbilled`, `refund_stale`, `gst`. It posts once per IST
  day. The buttons are handled by the bot (`ops/slack_actions.py`).

<a id="58-tbo-flights-built-not-live"></a>

### ✈️ 5.8 TBO flights (built, not live)

> [!TIP]
> **In short:** Built and tested against mocks only. Book and Ticket are never retried; an unclear outcome goes to manual review.

**🔁 TBO session states** (main transitions; the full table is `ops/supplier/tbo/state.py::ALLOWED`):

```mermaid
stateDiagram-v2
    [*] --> searched
    searched --> quoted: FareQuote
    quoted --> holding: Book (non-LCC)
    quoted --> payment_captured: LCC, pay first
    holding --> held: PNR on hold
    holding --> price_changed
    held --> payment_captured
    held --> released: hold released
    payment_captured --> ticketing: Ticket
    price_changed --> payment_captured: traveller accepts
    ticketing --> ticketed
    ticketing --> held: ticket failed, hold kept
    ticketing --> price_changed
    holding --> needs_manual_review: timeout, unclear
    ticketing --> needs_manual_review: timeout, unclear
    needs_manual_review --> ticketed
    needs_manual_review --> failed
    ticketed --> cancel_requested
    cancel_requested --> cancelled
    ticketed --> reissued
```

`ops/supplier/tbo/` implements TBO's Universal Air API against mocks: search → FareQuote → SSR →
Book/Ticket. Details are in `docs/FLOW.md` §8. It has **no staging credentials**, so nothing has run
for real. `SUPPLIER=tbo` switches `get_supplier()` to `tbo/supplier.py::TBOSupplier`.

Safety rules:
- An atomic state claim is committed before each Book/Ticket (`tbo/state.py::claim`).
- Book/Ticket are never retried.
- A timeout is followed by polling GetBookingDetails, then NEEDS_MANUAL_REVIEW plus a Slack alert (`tbo/booking.py`).
- Payment order: capture → GetAgencyBalance → Ticket (`tbo/payment.py`).
- Certification: `python -m traveldesk.ops.supplier.tbo.cert`.

<a id="59-saved--shared-trips"></a>

### 🔗 5.9 Saved & shared trips

> [!TIP]
> **In short:** A trip is a snapshot of a plan or an offer. Members are owner, editor or viewer, and share links are random tokens with an expiry and a use limit.

`trips/service.py`: a trip is a snapshot of a plan or a /book offer (`trips/snapshot.py`). Members
have roles owner / editor / viewer (`trips/access.py`, checked on every call). Items can be voted on
and commented on. Share links are random tokens with an expiry and a use limit. `/api/join/<token>`
gives an open preview, rate-limited. Slack: `/traveldesk share <trip>` (`slack/share.py`).

<a id="510-ids-and-digilocker"></a>

### 🪪 5.10 IDs and DigiLocker

> [!TIP]
> **In short:** IDs are stored encrypted. DigiLocker imports keep only the last 4 characters, and only with explicit consent.

```mermaid
sequenceDiagram
    autonumber
    actor T as 🧑 Traveller
    participant W as web/digilocker.py
    participant D as DigiLocker
    participant DB as 🗄️ digilocker_links / user_ids
    T->>W: POST /api/digilocker/link
    W-->>T: sign-in URL (PKCE challenge + state)
    T->>D: sign in and approve
    D->>W: GET /api/digilocker/callback?code&state
    W->>D: exchange code (+ verifier)
    W->>DB: 🔐 token, encrypted
    T->>W: GET /api/fetch-ids
    W->>D: issued documents (XML)
    W-->>T: preview, held in memory for 10 min
    T->>W: POST /api/fetch-ids/save {consent: true}
    W->>DB: last 4 characters only
```

- **ID's page** (`web/user_ids.py`): Fernet-encrypted rows in `user_ids`. Numbers never come back to
  the page. Uploads (`web/user_id_files.py`) are ≤ 5 MB, with the type sniffed from the bytes.
- **DigiLocker** (`web/digilocker.py`):
  1. OAuth2 with PKCE (`start_link`, `callback`); the token is stored encrypted in `digilocker_links`.
  2. `fetch_preview` reads Aadhaar, PAN and driving licence XML.
  3. `save` keeps only the last 4 characters (`_last4`), and only with `consent: true`.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="6-data-model"></a>

## 🗄️ 6. Data model

> [!TIP]
> **In short:** One SQLite file, two families: bot tables managed by raw `sqlite3` (created on connect) and `ops_*` tables managed by SQLAlchemy + Alembic.

```mermaid
flowchart LR
    subgraph FILE["🗄️ traveldesk.db · SQLite, WAL"]
        subgraph RAW["🔧 Bot tables · raw sqlite3 · created on connect"]
            r1["bookings · ai_usage · request_timings"]
            r2["trips · trip_events (planner)"]
            r3["hotel_searches · hotel_bookings"]
            r4["🔐 traveller_secure · user_ids · user_id_files<br/>digilocker_links · admin_drafts"]
            r5["traveller_logins · admin_users"]
            r6["activity_log · activity_fx · activity_procs"]
        end
        subgraph ORM["🧬 ops_* · SQLAlchemy · Alembic 0001–0011"]
            o1["requests · bookings · ledger · events"]
            o2["roster · fx_rates · packages"]
            o3["trips · members · items · votes · comments · share_links"]
            o4["policies · policy_rules · policy_decisions"]
            o5["flight_sessions · transitions · tbo_*"]
        end
    end
    BOT["🤖 bot"] --> RAW
    WEB["🖥️ web"] --> RAW
    BOT --> ORM
    WEB --> ORM
    OPS["⏱️ ops"] --> ORM
```

**🕰️ Migration history:**

```mermaid
timeline
    title Alembic migrations (ops_* tables)
    0001 : Core ops tables
    0002 : offer_json
    0003 : status_changed_at : invoice amount
    0004 : Group roster
    0005 : Debit status : awaiting payment : reprice
    0006 : GST on bookings
    0007 : FX
    0008 : Packages
    0009 : Saved trips
    0010 : Travel policy
    0011 : TBO sessions
```

One SQLite file holds two families of tables.

**A. Bot tables**: raw `sqlite3`, created and extended in place on connect (`CREATE TABLE IF NOT
EXISTS` + `ALTER TABLE ADD COLUMN`). There are no migrations, and nothing deletes these tables.

| Table | Key fields | Indexes | Written by |
|---|---|---|---|
| `bookings` | id PK, created_at, slack_user, request, status, booking_ref, pnr, price REAL, currency, details JSON text, request_key (idempotency), approver, approval_ts, payment_status, manager_message_ts / manager_channel (card ts / DM), provider, charged_amount, pay_url, declined_booking_ref, pay_started_at / expires / reminded / escalated, pay_approvers, slack_thread_ts, cancel_notified_at, confirmed_via, quoted_at, trip_type, return_date, return_time_pref, flex_days, leg, pair_id, hotel_check_in/out, auto_book_at | request_key, slack_user, status | `storage/db.py` (`new_request`, `update`, `claim_*`, `confirm_from_web`) from the bot and web |
| `ai_usage` | id, created_at, booking_id, provider (claude/local/rule), model, task_kind, input/output/cache tokens, est_cost_usd, duration_ms, fallback_reason, fallback_detail | booking_id, model | `db.record_ai_usage` |
| `request_timings` | request_id UNIQUE (`slack-<id>`/`web-<id>`), channel, stage `*_ms` columns, ai_calls, supplier_calls, offers_found, retried | created_at | `timing.py` |
| `need_info_log` | booking_id, airline, fare_type, route, domestic, price, fields, http_status, error | airline | `storage/db.py` |
| `provider_restrictions` | PK (slack_user, provider, restriction), fields, source | PK | `storage/db.py` |
| `traveller_secure` | slack_user PK, ciphertext (Fernet), updated_at | PK | `storage/secure_store.py` |
| `traveller_logins` | user_id PK, salt, pw_hash (PBKDF2), updated_at | PK | `web/user_auth.py` |
| `admin_users` | username PK, salt, pw_hash, created_at | PK | `web/admin_auth.py` |
| `admin_drafts` | username PK, ciphertext | PK | `web/admin_drafts.py` |
| `user_ids` | id PK, user, ciphertext | user | `web/user_ids.py` |
| `user_id_files` | id PK, user, id_ref, name, mime, size, ciphertext | (user, id_ref) | `web/user_id_files.py` |
| `digilocker_links` | user PK, ciphertext (token), linked_at | PK | `web/digilocker.py` |
| `trips` (planner) | id TEXT PK, user_id, status, source (web/slack), request, plan_json, state_json, run, slack_channel, slack_ts | user_id | `plan/store.py` |
| `trip_events` | id, trip_id, run, kind, data_json | (trip_id, id) | `plan/store.py` |
| `hotel_searches` | id PK, user_id, query_json, found_json | user_id | `hotels/search.py` |
| `hotel_bookings` | id, user_id, search_id, hotel_id, room, idempotency_key, supplier, status, job_id, confirmation, summary_json, policy_reason | (user_id, id) | `hotels/search.py` |
| `activity_log` | at, process, pid, kind (http_out/http_in/ai/…), service, method, target, status, ms, size, level, message, detail | (kind, id) | `activity.py` |
| `activity_fx`, `activity_procs` | FX cache for the activity page; process heartbeat | PK | `activity.py` |

**B. Ops tables (`ops_*`)**: SQLAlchemy models, schema owned by Alembic (`migrations/`). Only tables
starting `ops_` are managed (`ops/models.py::TABLE_PREFIX`). Alembic's version table is
`ops_alembic_version`.

| Table | Purpose / key fields | Relations / constraints |
|---|---|---|
| `ops_travelers` | slack_id UNIQUE, name, email, phone, passport_no (masked: `records.mask_passport`), passport_exp | ← bookings |
| `ops_requests` | slack_user, raw_text, parsed_json, status (received/booking/booked/partial/failed/cancelled), trace_id, legacy_booking_id UNIQUE | → bookings, roster |
| `ops_bookings` | supplier, supplier_ref, pnr, route, depart/arrive_at, fare_paise BIGINT, status (awaiting_payment/pending/held/ticketed/failed/cancelled/refund_pending/refunded), refundable, offer_json, pay_url, GST fields (taxable, rate, cgst/sgst/igst, gstin, invoice_no, itc_status…), FX fields | UNIQUE(supplier, supplier_ref); INDEX(status, depart_at); FK request, traveler |
| `ops_segments_snapshot` | booking_id, depart/arrive_at, fare_paise, captured_at | FK booking |
| `ops_ledger` | booking_id, type (debit/refund/fee/credit_note), amount_paise ≥ 0, invoice_no, invoice_amount_paise, gst_no, idempotency_key UNIQUE, status (pending/confirmed/void) | FK booking; CHECK amount ≥ 0 |
| `ops_events` | booking_id?, kind, payload_json, dedupe_key UNIQUE | FK booking |
| `ops_roster` | request_id, slack_id, traveler_id, status (ready/needs_action/booking/pending/booked/dry_run/price_changed/cancelled), reason, attempt, supplier_ref, booking_id, fare_paise | UNIQUE(request_id, slack_id) |
| `ops_fx_rates` | currency, on_date, rate, rate_date, source | UNIQUE(currency, on_date) |
| `ops_packages` | slug UNIQUE, title, destination, type (holiday/pilgrimage), tags, nights 1–60, best_months, seasonal_open/close, planner_request, planner_settings | CHECK nights |
| `ops_trips` | id (random), owner_id, title, destination, dates, status (draft/planning/booked), source (plan/book/manual), source_ref | → members, items |
| `ops_trip_members` | trip_id, user_id (NULL until joined), invite_contact, role, status (invited/joined) | UNIQUE(trip_id, user_id), CASCADE |
| `ops_trip_items` | trip_id, type (flight/hotel/activity/note), day 1–366, payload JSON, status (suggested/approved/booked), added_by | CASCADE |
| `ops_trip_votes` | item_id, user_id, vote | UNIQUE(item_id, user_id) |
| `ops_trip_comments` | trip_id, item_id?, user_id, body | CASCADE |
| `ops_share_links` | token PK, trip_id, role, created_by, expires_at, max_uses, uses, revoked | CHECK max_uses ≥ 1 |
| `ops_policies` | org_id (default 1), name, version, mode (off/warn/require_reason/block), active, settings, note, created_by | UNIQUE(org_id, version) |
| `ops_policy_rules` | policy_id, grade, kind (flight/hotel), rules JSON | UNIQUE(policy_id, grade, kind) |
| `ops_policy_decisions` | ref_type, ref_id, kind, user_id, grade, policy_id, version, mode, status (in/out/unknown), violations, unchecked, reason, excess_inr, summary | indexes on ref_id, user_id, created_at |
| `ops_flight_sessions` | TBO booking session: idempotency_key UNIQUE, state, trace, fares in paise, payment, tbo_booking_id, pnr, call counters, post-booking fields | FK request, booking, self (reissued_from_id) |
| `ops_flight_transitions` | session_id, from_state, to_state, reason, detail | FK session |
| `ops_tbo_tokens` | day, generation, status, token_id, lease_until | UNIQUE(day, generation) |
| `ops_tbo_api_log` | method, trace_id, tbo_booking_id, pnr, redacted request/response JSON, outcome, duration | FK session |
| `ops_tbo_sectors` | airline_code, origin, destination, refreshed_on | UNIQUE(airline, origin, dest) |

```mermaid
erDiagram
    ops_requests ||--o{ ops_bookings : has
    ops_travelers ||--o{ ops_bookings : flies
    ops_bookings ||--o{ ops_ledger : "debit/refund"
    ops_bookings ||--o{ ops_segments_snapshot : watched
    ops_bookings ||--o{ ops_events : alerts
    ops_requests ||--o{ ops_roster : "group members"
    ops_roster }o--o| ops_bookings : books
    ops_trips ||--o{ ops_trip_members : has
    ops_trips ||--o{ ops_trip_items : has
    ops_trip_items ||--o{ ops_trip_votes : has
    ops_trips ||--o{ ops_trip_comments : has
    ops_trips ||--o{ ops_share_links : has
    ops_policies ||--o{ ops_policy_rules : has
    ops_policies ||--o{ ops_policy_decisions : "checked by"
    ops_flight_sessions ||--o{ ops_flight_transitions : log
    ops_flight_sessions }o--o| ops_bookings : "recorded as"
    ops_flight_sessions ||--o{ ops_tbo_api_log : calls
    bookings ||--o{ ai_usage : "booking_id (no FK)"
    bookings ||..o| ops_requests : "legacy_booking_id (mirror)"
    trips ||--o{ trip_events : streams
    hotel_searches ||--o{ hotel_bookings : "search_id (no FK)"
```

**Deletes.** Ops rows are mostly never deleted. Trip members, items and comments cascade from
`ops_trips`. Admin and traveller deletions edit `travellers.json` (`web/admin.py::delete_traveller`).
**[UNVERIFIED]** I found no retention or cleanup job for `activity_log`, `ai_usage` or `trip_events`.

**Migration history** (`migrations/versions/`):

| Rev | What it adds |
|---|---|
| 0001 | Core ops tables |
| 0002 | `offer_json` on bookings |
| 0003 | `status_changed_at`, invoice amount |
| 0004 | Group roster |
| 0005 | Ledger status pending/confirmed/void, awaiting payment, re-pricing |
| 0006 | GST breakdown on bookings |
| 0007 | FX fields + `ops_fx_rates` |
| 0008 | `ops_packages` |
| 0009 | Saved & shared trips |
| 0010 | Travel policy tables |
| 0011 | TBO flight sessions, transitions, tokens, API log, sectors |

Run with `alembic upgrade head`.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="7-api-reference"></a>

## 🔌 7. API reference

> [!TIP]
> **In short:** About 90 JSON routes in nine areas, all under `/api`. Auth is a header: `X-User-Session` for travellers, `X-Admin-Session` for the admin panel.

```mermaid
mindmap
  root((🔌 /api))
    ✈️ book
      searches
      requests
      bookings
      group-bookings
    🛡️ admin
      travellers
      activity
      draft
    🗺️ plan
      understand
      stream SSE
      hold lock cart book
    🔗 trips and join
    🏨 hotels
      hotel-search
      hotel-bookings
      hotels details
    📸 places
    📏 policy
    🎒 packages
    🪪 ids
      digilocker
      fetch-ids
```

Base: `http://127.0.0.1:8787` (`TRAVELDESK_WEB_HOST` / `TRAVELDESK_WEB_PORT`), all JSON. Auth
values:

| Value | Meaning |
|---|---|
| 🧑 **user** | `X-User-Session` header (skipped when `WEB_LOGIN_REQUIRED=false`, except where marked) |
| 🔒 **user!** | Always required |
| 🛡️ **admin** | `X-Admin-Session` header |
| 🧑‍💼 **pol-admin** | Admin panel, or a signed-in traveller who is a travel admin |
| 🔓 **open** | No sign-in |

Errors are `{"error": msg, ...extra}`. Common statuses:

| Status | Meaning |
|---|---|
| 400 | Bad input |
| 401 | Sign in |
| 403 | Not yours / not allowed |
| 404 | Unknown |
| 409 | `needs` (passenger form) or a wrong state |
| 410 | Search expired |
| 413 | Body too large |
| 422 | `field_errors` |
| 429 | Rate limited |
| 500 | Generic error |

### ✈️ Book (flights) — `web/server.py::Api`

| Method & path | Auth | Body / params | Response | Flow |
|---|---|---|---|---|
| POST `/api/book/login` | 🔓 open | `{username, password, user?}` | `{session, user, username, expires_in}`; 401, 429 | §11 |
| POST `/api/book/logout` | — | — | `{ok}` | §11 |
| GET `/api/book/travellers` | 🔓 open | — | people in travellers.json | §5.3 |
| GET `/api/book/limits` | 🧑 user | — | `{group_max}` | §5.3 |
| POST `/api/book/searches` | 🧑 user | `{text (1–300), trip?, hotel?}` | 202 `{id, status:"running"}` | §5.3 |
| GET `/api/book/searches/<id>` | 🧑 user | — | job: status, picks, offers, badges; 404, 403 | §5.3 |
| POST `/api/book/searches/<id>/reply` | 🧑 user | `{text}` | 202 new search; 409 if not need_info/no_match | §5.3 |
| POST `/api/book/requests` | 🧑 user | `{search, offer}` | 201 `{booking_id}` (Slack card sent) | §5.3 |
| POST `/api/book/bookings` | 🧑 user | `{search, offer, details?, policy_reason?}` | 201 `{booking_id}`; 409 `needs` | §5.3 |
| POST `/api/book/group-bookings` | 🧑‍💼 user (travel admin) | `{search, offer, travellers:[ids]}` | 201 `{bookings}` | §5.6 |
| GET `/api/book/bookings/<id>` | 🧑 user | — | stage, pay_url, PNR, `final` | §5.3 |
| POST `/api/book/bookings/<id>/documents` | 🧑 user | `{details?}` | 200; 409 `needs` | §5.2 |
| POST `/api/book/requests/<id>/confirm` | 🧑 user | `{details?, policy_reason?}` | `{booking_id, status}` | §5.3 |
| POST `/api/book/bookings/<id>/return-leg` | 🧑 user | `{action: retry\|alternative\|cancel_outbound}` | 200 | §5.2 |

### 🛡️ Admin — `web/admin.py`, `web/admin_auth.py`, `activity.py`

| Method & path | Auth | Notes |
|---|---|---|
| POST `/api/admin/login`, `/api/admin/logout` | 🔓 open / — | `{username, password}` → `{session}` |
| GET / POST `/api/admin/travellers` | 🛡️ admin | List; create `{id, set:{…}}` → 201 |
| GET / PUT / DELETE `/api/admin/travellers/<id>` | 🛡️ admin | PUT `{set, clear}`; secure fields are write-only |
| GET / PUT / DELETE `/api/admin/draft` | 🛡️ admin | Autosaved add-traveller form (encrypted) |
| GET `/api/admin/activity` | 🛡️ admin | `?after&before&kind&level&service&process&q&limit` → events, latest, last_hour |

### 🗺️ Planner — `web/plan_api.py`

| Method & path | Auth | Notes |
|---|---|---|
| POST `/api/plan/understand` | 🧑 user | `{text, package_slug?}` → `{heard, said, facts}`; nothing searched |
| POST `/api/plan` | 🧑 user | `{text, tripId?, package_slug?}` → 202 `{tripId}` (tripId = refine) |
| GET `/api/plan/<id>` | 🧑 user | The plan; **any signed-in user with the id** (TODO(security)) |
| GET `/api/plan/<id>/stream` | 🧑 user | SSE: understood, flights, stays, destination, question, plan, error, hold, price_drop, booking; `?after=` / `Last-Event-ID`; `?follow=1` |
| POST `/api/plan/<id>/{answer,refine,hold,lock,unlock,cart,book}` | 🧑 user (owner) | See the `plan_api.py` docstring; book → 409 `needs` like /book |

### 🎒 Packages — `web/packages_api.py`

| Method & path | Auth | Notes |
|---|---|---|
| GET `/api/packages` | 🔓 open | `?type&tags&destination&month` |
| GET `/api/packages/<slug>` | 🔓 open | One package |

### 🔗 Saved trips — `web/trips_api.py`

| Method & path | Auth | Notes |
|---|---|---|
| GET `/api/trips` | 🧑 user | `{mine, shared}` |
| POST `/api/trips` | 🧑 user | `{from_plan}` \| `{from_search, offer}` \| `{title,…}` → 201; 410 search_expired |
| GET / PATCH `/api/trips/<id>` | 🧑 user (member / owner) | View; owner edits |
| POST `/api/trips/<id>/items`; PATCH / DELETE `/items/<item>` | 🧑 owner, editor | Items |
| POST `/api/trips/<id>/items/<item>/vote` | 🧑 members | `{vote: 1\|-1\|0}` |
| GET / POST `/api/trips/<id>/comments` | 🧑 members | `?item_id` |
| POST / GET `/api/trips/<id>/share`; DELETE `/share/<token>` | 🧑 owner | Links |
| GET `/api/trips/<id>/members`; PATCH / DELETE `/members/<m>` | 🧑 members / owner | Roles |
| GET / POST `/api/join/<token>` | 🔓/🧑 open (GET) / user (POST) | Rate-limited preview / join |

### 🏨 Hotels — `web/hotel_search_api.py`, `web/hotels_api.py`

| Method & path | Auth | Notes |
|---|---|---|
| POST `/api/hotel-search` | 🔒 user! | `{city, near?, check_in, check_out, adults?, rooms?}`; 12/min |
| GET `/api/hotel-search/<id>` | 🔒 user! | Stored search |
| GET `/api/hotel-search/<id>/hotels/<hotelId>` | 🔒 user! | Rooms with `key` |
| POST `/api/hotel-search/<id>/book` | 🔒 user! | `{hotel, room, policy_reason?}` → `{booking, warning}`; 6/min |
| GET `/api/hotel-bookings`, `/api/hotel-bookings/<n>` | 🔒 user! | Mine; status (asks the supplier while in progress) |
| GET `/api/hotels/<hotelId>/details` | 🧑/🔓 user / open with `token` | Exactly one of `?plan=`, `?trip=`, `?token=` |

### 📸 Places — `web/places_api.py`

| Method & path | Auth | Notes |
|---|---|---|
| GET `/api/places/photos?title=` | 🔓 open | Wikipedia photos and summary; 60/min per client |

### 📏 Policy — `web/policy_api.py`

| Method & path | Auth | Notes |
|---|---|---|
| GET `/api/policy/me` | 🧑 user | `{admin, grade, policy}` |
| GET / PUT `/api/policy` | 🧑‍💼 pol-admin | PUT adds a new version (201) |
| GET `/api/policy/versions`, `/versions/<id>` | 🧑‍💼 pol-admin | History |
| GET `/api/policy/report?from=&to=` | 🧑‍💼 pol-admin | Out-of-policy by person and month |

### 🪪 IDs and DigiLocker — `web/user_ids.py`, `web/user_id_files.py`, `web/digilocker.py`

| Method & path | Auth | Notes |
|---|---|---|
| GET / POST `/api/ids`; PUT / DELETE `/api/ids/<id>` | 🔒 user! | Encrypted; numbers never returned |
| POST `/api/ids/<id>/files`; GET / DELETE `/files/<fid>` | 🔒 user! | ≤ 5 MB, PDF/JPEG/PNG/WebP |
| GET `/api/digilocker/status`; POST / DELETE `/api/digilocker/link` | 🧑 user | Link DigiLocker (PKCE) |
| GET `/api/digilocker/callback` | 🔓 open (state + cookie) | OAuth redirect |
| GET / POST `/api/fetch-ids`, POST `/api/fetch-ids/save` | 🧑 user | Preview; save last-4 with `consent: true` |

**Slack surface** (not HTTP, `slack/app.py`): the `/traveldesk` command; DM `message` events;
actions `confirm_booking`, `cancel_booking`, `pay_now`, `search_again`, `provide_documents`,
`no_passport`, `request_manual_booking`, `choose_alternative`, round-trip buttons (`rt.*`), policy
choose/reason; views `passenger_details`, `passenger_documents`; ops buttons
(`ops/slack_actions.py::register`); group and planner handlers (`ops/group.py::register`, `slack/plan.py`).

**[DEAD CODE?]** `web/plan.py` documents a different `POST /api/plan` (voice sessions, `PlanStore`)
but `web/server.py` routes `/api/plan` to `plan_api`. Only `tests/test_plan.py` imports `web/plan.py`.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="8-llm--ai-layer"></a>

## 🧠 8. LLM / AI layer

> [!TIP]
> **In short:** Haiku reads requests and plans trips; Sonnet only picks flights when the Python rule can't decide. Every call is logged with its cost.

**🧭 Path of one model call** (`claude_agent._plain_json`):

```mermaid
flowchart TD
    A["_plain_json(task_kind, …)"] --> B{"Local model on, and<br/>task in LOCAL_LLM_TASKS?"}
    B -- yes --> C["🖥️ Local Qwen<br/>one at a time, 20 s"]
    C -- "valid JSON" --> R["✅ result"]
    C -- "timeout or bad JSON" --> D
    B -- no --> D["☁️ Anthropic messages.create<br/>JSON schema when given"]
    D --> E{"Cut off at max_tokens?"}
    E -- yes --> F["❌ status: failed"]
    E -- no --> R
    R --> U["📊 ai_usage row<br/>tokens · est. cost · fallback reason"]
```

**🎯 How a flight gets picked** (`claude_agent._choose_one`):

```mermaid
flowchart LR
    O["offers"] --> R{"booking_rule.pick_offer:<br/>clear winner?"}
    R -- yes --> P["✅ pick<br/>Python, cost 0"]
    R -- no --> S["shortlist<br/>30 nonstop + 15 one-stop"]
    S --> M["🧠 Sonnet pick"]
    M --> V{"offer_id in<br/>the results?"}
    V -- yes --> P
    V -- no --> X["❌ rejected"]
```

Provider: **Anthropic** through one client singleton (`agents/claude_agent.py::_client`,
`anthropic.Anthropic()`; key from `ANTHROPIC_API_KEY`). Optional **local model** (Qwen3-30B-A3B 4-bit
via `mlx_lm.server`, OpenAI-compatible) for the `extract` and `pick` tasks. All model calls go
through `claude_agent._plain_json` (one exception: `_classify_complexity`).

| Task (`ai_usage.task_kind`) | Where | Model | Prompt | Output / validation | Max tokens |
|---|---|---|---|---|---|
| `extract` | `claude_agent._extract_route` (Slack, /book, planner flights step) | `CLAUDE_HAIKU_MODEL` (default `claude-haiku-5-5`); local Qwen first if enabled | Inline f-string in `_extract_route` (dates calendar, airport rules) | Structured output `_ROUTE_SCHEMA` (`output_config.format=json_schema`); Python then checks the airport codes against search results (`_wrong_airports`) | 2000 (default) |
| `extract` retry | same, `wrong=[…]` | `CLAUDE_SONNET_MODEL` (default `claude-sonnet-5-5`); never local | Same + correction lines | Same | 2000 |
| `pick` | `claude_agent._choose_one` (Slack only; the web lets the traveller choose) | Sonnet via `pick_model_for("pick")`; local first if enabled | Inline `choose_system` with `BOOKING_RULE`; up to 45 offers, one per line | Free text → `_extract_json`; Python checks `offer_id` is in the results | 2000 |
| `pick` (rule) | `booking_rule.pick_offer` | none (Python) | — | `ai_usage` row, provider `rule`, cost 0 | — |
| `plan_understand` | `plan/understand.py::understand` | Haiku | `_system(today)` | `SCHEMA` (structured); `_checked` validates | 4000 |
| `plan_itinerary` | `plan/itinerary.py::build` | Haiku | `_SYSTEM` | `SCHEMA`; refs mapped by Python; `plan/checks.py` verifies, one rebuild | 12000 |
| `plan_edit` | `plan/itinerary.py::edit` | Haiku | `_EDIT_SYSTEM` | `EDIT_SCHEMA` | 4000 |
| `classify` | `claude_agent._classify_complexity` | Haiku | Inline | "simple"/"complex" | 4 |

- **Tools / function calling.** None. The calls are tool-free JSON; the model never calls LetsFG
  (`claude_agent` docstring).
- **Money path.** No model in book, ticket, pay or the passenger payload. `confirm` and
  `booking_status` are Python, and the passenger data a model sees is stripped
  (`traveller_profile.public_view`).
- **Retries / fallbacks.**
  - Local → Anthropic on any timeout, error or failed check (`_try_local`; the reason goes to `ai_usage.fallback_reason`).
  - Extract → one Sonnet retry on a wrong airport.
  - The itinerary is rebuilt once if checks fail.
  - The SDK's own retry defaults apply (no `max_retries` is set) **[UNVERIFIED: default SDK behaviour]**.
  - A cut-off answer (`stop_reason == max_tokens`) → `status: failed`.
- **Cost controls.**
  - Haiku by default; Sonnet only for pick and the retry.
  - The rule-first pick skips the model when the rule is clear.
  - The pick shortlist is capped at 30 + 15 offers.
  - Optional local model.
  - Every call is logged to `ai_usage` with `est_cost_usd` from `storage/db.py::_PRICING_PER_MTOK` (list prices, e.g. Haiku 5.5 $0.10 / $0.50 per MTok, Sonnet 5.5 $2 / $10).
  - No prompt caching is set up (no `cache_control` in the calls) **[UNVERIFIED that none is intended]**.
- **Most frequent / most expensive.**
  - `extract` runs on every flight search (Slack, web, planner).
  - `pick` (Sonnet, long offer lists) is likely the most expensive per call on the Slack path.
  - `plan_itinerary` has the largest output budget (12k).
  - Real token counts are in `ai_usage` (§18). **[UNVERIFIED]** I did not read the live DB.
- **Dead code.** `_classify_complexity` has no caller (`pick_model_for` does not call it) **[DEAD
  CODE?]**, although the module docstring still says routing is driven by it (stale docstring). `claude_agent.book` (pick + confirm) has no caller in `src/` **[DEAD CODE?]**.
- **Comparison script.** `scripts/compare_local_vs_sonnet.py` compares the local model with Sonnet offline.
- **Eval.** `tests/eval/plan_eval.py` runs 20 real planner requests and calls Claude for real.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="9-external-integrations"></a>

## 🌐 9. External integrations

> [!TIP]
> **In short:** LetsFG does the selling; Anthropic does the reading. Everything else (weather, places, FX, DigiLocker) is free or optional.

**🔁 LetsFG retry rule** (`clients/letsfg_rest.py::_request`):

```mermaid
flowchart TD
    A["_request"] --> B["HTTP call, 120 s timeout"]
    B --> C{"Transport error or<br/>429 / 502 / 503 / 504?"}
    C -- no --> D["return, or raise RestError"]
    C -- yes --> E{"Retries left?<br/>search 1 · book 2 · status 1"}
    E -- yes --> F["⏳ wait 2 s, then 4 s"] --> B
    E -- no --> D
```

> [!NOTE]
> Retrying a LetsFG **book** is safe because each call carries the same `idempotency_key`. TBO Book and Ticket are **never** retried.

| Service | What for | Client | Auth | Limits / retries | Errors | Webhooks |
|---|---|---|---|---|---|---|
| Slack | Bot UI, DMs, cards, modals, ops alerts | `slack/app.py` (Bolt, Socket Mode); `web/slack_out.py`; `ops/notify.py::SlackNotifier` | `SLACK_BOT_TOKEN` (xoxb), `SLACK_APP_TOKEN` (xapp, Socket Mode) | Slack SDK defaults; work runs on threads after `ack()` (3 s rule) | Failures logged; booking threads continue (`_notify`, `_dm`) | None: Socket Mode, no public URL |
| Anthropic | extract, pick, planner | `agents/claude_agent.py` | `ANTHROPIC_API_KEY` | Haiku/Sonnet routing; SDK defaults | Failed JSON → `status: failed` | — |
| Local LLM (optional) | extract/pick | `agents/local_llm.py::chat` (`/chat/completions`) | None (localhost) | Semaphore of 1; `LOCAL_LLM_TIMEOUT_S` (20) | `LocalError` → Anthropic fallback | — |
| LetsFG REST | Flight search/book/status; hotel destinations/search/book/status | `clients/letsfg_rest.py`; adapters `ops/supplier/letsfg.py`, `letsfg_hotels.py` | `X-API-Key: LETSFG_API_KEY` | Timeout 120 s; retries on 429/502/503/504/transport (search 1, book 2, status 1), backoff 2 s ×2; book is safe to retry because of `idempotency_key`; 402/429 on search pauses split searches (`SPLIT_PAUSE_MINUTES`) | `RestError` → mapped results (`_error_result`, `_search_error`): need_info, payment_link, payment_blocked, price_changed… | None (status is polled) |
| TBO Air (staging) | Flights (not live) | `ops/supplier/tbo/client.py` | Authenticate → TokenId (one per IST day) | Book/Ticket timeout 300 s, never retried; ErrorCode 6 → re-auth once | `TboError`, `TboTransportError` → reconcile | — |
| Open-Meteo | Planner weather, geocoding | `clients/open_data.py` | None | — **[UNVERIFIED limits]** | Step error item on failure | — |
| Wikipedia | Planner places, photos | `clients/open_data.py` | None | Photos cached 6 h, 500 entries; `/api/places` 60/min | Empty result on failure | — |
| Frankfurter (ECB) | FX for non-INR bookings | `ops/fx.py` | None | Cached per (currency, day) in `ops_fx_rates` | `FxUnavailable` → `ledger_catchup` later | — |
| DigiLocker | Verified ID import | `web/digilocker.py` | OAuth2 + PKCE, client id/secret | httpx timeout 15 s | 503 when not configured | OAuth redirect `GET /api/digilocker/callback` |

There is no email, SMS or WhatsApp integration. Maps show coordinates from the data only; there is
no maps API. Google Places for hotel phone numbers is a TODO (`hotels/details.py`), not built.
`docs/ARCHITECTURE.md` lists Google Places as an external service. **[UNVERIFIED]** I found no
Google API call in `src/`.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="10-background-jobs--async"></a>

## ⏱️ 10. Background jobs & async

> [!TIP]
> **In short:** No queue. Background work is threads inside the bot and web processes, plus six APScheduler jobs in the ops process.

```mermaid
flowchart TB
    subgraph BOT["🤖 Slack bot"]
        b1["Socket Mode handlers"]
        b2["run_search · run_booking threads"]
        b3["web-actions sweep · every 5 s"]
        b4["timeout re-check · every 15 min"]
        b5["heartbeat · every 5 min"]
    end
    subgraph WEB["🖥️ Web service"]
        w1["one thread per request"]
        w2["web-search pool · 16"]
        w3["plan-watch · every 60 s"]
        w4["planner run threads"]
    end
    subgraph OPS["⏱️ Ops scheduler · APScheduler"]
        o1["🐕 watchdog · 3 h"]
        o2["📰 digest · 19:00 IST"]
        o3["📒 ledger_catchup · 30 min"]
        o4["👥 group_poll · 5 min"]
        o5["✈️ tbo_reconcile · 1 min"]
        o6["🗺️ tbo_sectors · 00:15 IST"]
    end
```

There is no message queue. Work runs on threads inside the three processes, plus APScheduler.

| Job / thread | Process | Trigger / frequency | What it does | Retry policy |
|---|---|---|---|---|
| `run_search` threads | bot | Each request | Search + pick (§5.1) | None; user replies to retry |
| `run_booking`, `watch_booking` | bot | Confirm | Book; poll every 45 s × 30 min | Status errors: keep polling |
| `watch_payment` | bot | Pay link | Reminders, escalation at `PAY_ESCALATE_AT` | — |
| `web-actions` (`_web_actions_watcher`) | bot | Every 5 s | Book `web_confirmed` rows, document retries, dashboard cancellations, travellers.json health | Exceptions logged; next sweep |
| `timeout-recheck` | bot | Every `TIMEOUT_RECHECK_MINUTES` (15) for 72 h | Re-check `timeout` bookings | Next sweep |
| `heartbeat` | bot | `HEARTBEAT_SECONDS` (300) | Log line | — |
| `_resume_unfinished_bookings` | bot | Start-up | Restart pay/ticket watchers | — |
| `web-search` pool | web | Each /book search | `find_offers` | — |
| `plan-watch` (`plan/service.start_watcher`) | web | Every 60 s | Held fares re-checked every `PLAN_WATCH_HOURS`; queued stays booked | Next tick |
| planner runs (`plan/service._spawn`) | web or bot | Each plan / answer / refine | The pipeline (§5.4) | Step timeouts → error items |
| `watchdog` | ops | Every `WATCHDOG_INTERVAL_HOURS` (3 h), first run at start | Fare drop / schedule drift | coalesce, max_instances=1, grace 30 min |
| `digest` | ops | Daily `DIGEST_TIME_IST` 19:00 IST | Leakage digest | Once per IST day; grace 3 h |
| `ledger_catchup` | ops | Every 30 min, first run at start | Record bookings missing from the ledger | Idempotent |
| `group_poll` | ops | Every 5 min | Pending group bookings → ticketed | — |
| `tbo_reconcile` | ops | Every 1 min | TBO sweep + hold release; no-op without credentials | Never re-sends Book/Ticket |
| `tbo_sectors` | ops | Daily 00:15 IST | GetAirlineSectorList; no-op without credentials | — |

All scheduler jobs use `coalesce=True, max_instances=1` (`ops/scheduler.py::build_scheduler`).
Run one job once with `python -m traveldesk.ops.scheduler --once <job>`. No webhooks are received
apart from the DigiLocker OAuth callback.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="11-auth--permissions"></a>

## 🔐 11. Auth & permissions

> [!TIP]
> **In short:** Slack identity for the bot; a username + password session for the web; a separate admin-panel account for the console. There is one organisation.

**🔑 Web sign-in** (`web/user_auth.py`):

```mermaid
sequenceDiagram
    autonumber
    participant P as 🖥️ Page
    participant A as user_auth
    participant DB as 🗄️ traveller_logins
    P->>A: POST /api/book/login {username, password}
    A->>A: locked out? (5 fails → 300 s)
    A->>DB: salt + PBKDF2 hash<br/>(no row → default password)
    A-->>P: {session} (kept in memory, 12 h)
    P->>A: later calls carry X-User-Session
    A-->>P: user id, or 401
```

**👥 Who can do what:**

```mermaid
flowchart LR
    T["🧑 Traveller"] --> T1["own searches, bookings,<br/>plans, IDs"]
    TA["🧑‍💼 Travel admin"] --> TA1["group bookings · GST summary<br/>edit policy"]
    AP["🛡️ Admin panel"] --> AP1["travellers CRUD · activity<br/>policy"]
    PA["💳 Payment approver"] --> PA1["receives pay links"]
    TM["🔗 Trip member"] --> TM1["owner / editor / viewer"]
```

- **Signup.** There is none. Travellers are added by an admin to `travellers.json`
  (`web/admin.py::create_traveller`, or by hand). Slack identity is the Slack member id.
- **Slack.** Slack authenticates the user. The bot refuses users not in `travellers.json`
  (`start_request`). Only the requester may confirm or cancel their card (`_handle_decision`).
- **Web traveller sign-in** (`web/user_auth.py`):
  - The username is the Slack real/display name, the travellers.json name or the Slack id.
  - The password defaults to **`0000`** until set with `python -m traveldesk.web.user_auth <slack id>` (PBKDF2-SHA256, 200k iterations, per-user salt).
  - Sessions are random tokens **held in memory** (lost on restart) and last 12 h.
  - 5 wrong passwords lock the username for 300 s.
  - `WEB_LOGIN_REQUIRED=false` disables the check.
- **Admin panel** (`web/admin_auth.py`): `admin_users` table. The default account `admin` / `admin`
  is created when the table is empty. Same session and lockout model, header `X-Admin-Session`.
- **Roles.**

  | Role | Source | Can |
  |---|---|---|
  | Traveller | travellers.json | Own searches, bookings, plans, IDs |
  | Travel admin | `TRAVEL_ADMIN_SLACK_IDS`, or travellers.json `"admin": true` (policy only) | Group bookings, GST summary, edit policy |
  | Admin-panel account | `admin_users` | Travellers CRUD, activity, policy |
  | Payment approver | `PAYMENT_APPROVER_SLACK_IDS` | Gets pay links |
  | Trip owner / editor / viewer | `ops_trip_members` | `trips/access.py` |
  | Grade | travellers.json `grade` | Which policy rules apply |
- **Enforcement.** Server-side checks in each handler or service, for example:
  - `_as_signed_in` overwrites `user` from the session;
  - the policy is re-evaluated before booking (`policy/guard.py`);
  - the search owner is checked (`get_search`);
  - trip access is checked (`trips/access.py`).
  Prices and offers are always re-read from server-side stores.
- **Multi-tenancy.** **Single organisation.** `org_id` exists (`ops_policies.org_id` default 1,
  `flight_markup` per org, `ops_flight_sessions.org_id`), but nothing separates tenants. There is no
  individual / SME account model; "Wayvik will sell to individuals/SMEs later" is a plan, not code.
- **Known gap.** `GET /api/plan/<id>` is readable by any signed-in traveller who has the id
  (`web/plan_api.py` TODO(security)).

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="12-state--caching"></a>

## 💾 12. State & caching

> [!TIP]
> **In short:** Anything in process memory is lost on restart, which is why the web service must run as a single process.

```mermaid
flowchart LR
    subgraph MEM["⚡ Process memory · lost on restart"]
        m1["web sessions · 12 h"]
        m2["/book search jobs · 30 min"]
        m3["rate limiters · 60 s"]
        m4["policy cache · 30 s"]
        m5["hotel details, photos · 6 h"]
        m6["Slack names · 1 h"]
    end
    subgraph DISK["🗄️ SQLite · survives restarts"]
        d1["bookings rows (Slack conversation state)"]
        d2["trips + trip_events (planner state)"]
        d3["hotel_searches · ops_*"]
        d4["ops_fx_rates · ops_tbo_tokens"]
    end
    subgraph FILES["📄 Files"]
        f1["travellers.json · reloaded on change"]
        f2[".env · read at start"]
    end
```

| What | Where | TTL / size | Code |
|---|---|---|---|
| /book search jobs | Web process memory (`SearchStore`) | 30 min after finish, max 200 | `web/searches.py` |
| Web sessions (traveller, admin) | Process memory | 12 h; lost on restart | `user_auth`, `admin_auth` |
| Slack name lookups | Memory | 1 h | `user_auth.NAME_CACHE_SECONDS` |
| Live travel policy | Memory per process | 30 s | `policy/service.CACHE_SECONDS` |
| Hotel details | Memory | 6 h, 500 entries | `hotels/details.py` |
| Wikipedia photos | Memory | 6 h, 500 entries | `clients/open_data.py` |
| Rate limiters | Memory (per process) | Sliding 60 s | `trips/ratelimit.py` |
| FX rates | `ops_fx_rates` | Permanent per day | `ops/fx.py` |
| TBO token / sectors | `ops_tbo_tokens` / `ops_tbo_sectors` | Per IST day / daily refresh | `tbo/auth.py`, `tbo/search.py` |
| travellers.json | Memory, reloaded on mtime change | — | `config.refresh_travellers` |

- **Conversation / session state.** A Slack request lives in its `bookings` row (status + `details`
  JSON + `slack_thread_ts`). Thread replies re-run the request. A planner trip lives in `trips`
  (`state_json`) + `trip_events`; Slack trip threads map via `slack_channel` / `slack_ts`.
- **Idempotency.**
  - The LetsFG `idempotency_key` is stable per row (`booking/letsfg_booking.py::idempotency_key`).
  - Atomic status claims: `claim_decision`, `claim_booking_start`, `confirm_from_web`.
  - Ledger debits are keyed by supplier ref.
  - `ops_events.dedupe_key`.
  - Group bookings use `ops/flow.py::idempotency_key`.
  - TBO sessions have a unique `idempotency_key` plus atomic claims.
  - Hotel bookings have an `idempotency_key`.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="13-configuration"></a>

## 🎛️ 13. Configuration

> [!TIP]
> **In short:** Everything is set in `.env`. Only the Slack tokens and the Anthropic key are always required, plus the LetsFG key while LetsFG is the supplier. `DRY_RUN` is on by default.

```mermaid
mindmap
  root((🎛️ .env))
    🔑 Required
      SLACK_BOT_TOKEN
      SLACK_APP_TOKEN
      ANTHROPIC_API_KEY
      LETSFG_API_KEY
    🛡️ Safety switches
      DRY_RUN
      WEB_LOGIN_REQUIRED
      TBO_ALLOW_PROD
    🧠 Models
      CLAUDE_*_MODEL
      LOCAL_LLM_*
    ✈️ Booking
      BOOKING_RULE
      MAX_PRICE
      POLL_*
      SPLIT_*
    🗺️ Planner
      PLAN_*
    ⏱️ Ops
      WATCHDOG_*
      DIGEST_*
      COMPANY_*
    ✈️ TBO
      TBO_*
```

Values live in `.env` at the project root (`TRAVELDESK_HOME` or the cwd). `config.py` reads them for
the bot and web; `ops/settings.py` reads them for the ops layer through pydantic-settings, with
case-insensitive field names. **Never commit `.env`**: a pre-commit hook blocks it.

| Name | Purpose | Required? | Default |
|---|---|---|---|
| `TRAVELDESK_HOME` | Project root (process env, not .env) | no | cwd |
| `SLACK_BOT_TOKEN` / `SLACK_APP_TOKEN` | Slack bot / Socket Mode tokens | **yes** (bot and web exit without them) | — |
| `ANTHROPIC_API_KEY` | Anthropic key | **yes** | — |
| `CLAUDE_HAIKU_MODEL` / `CLAUDE_SONNET_MODEL` | Model ids | no | `claude-haiku-5-5` / `claude-sonnet-5-5` |
| `LOCAL_LLM_ENABLED`, `_BASE_URL`, `_MODEL`, `_TASKS`, `_TIMEOUT_S` | Local model | no | false, `http://127.0.0.1:8080/v1`, Qwen3-30B-A3B-4bit, `extract,pick`, 20 |
| `LETSFG_API_KEY` (or `LETSFG_TOKEN`), `LETSFG_API_BASE` | LetsFG | yes while a supplier is letsfg | base `https://letsfg.co/developers/api/v1` |
| `CURRENCY`, `BOOKING_RULE`, `MAX_PRICE` | Booking rules | no | INR, "cheapest nonstop economy in window", no cap |
| `DRY_RUN` | No real bookings when true | no | **true** |
| `TRAVEL_ADMIN_SLACK_IDS`, `PAYMENT_APPROVER_SLACK_IDS`, `PAYMENT_BACKUP_APPROVER_SLACK_IDS` | Roles | no | empty |
| `PAY_LINK_TIMEOUT_MINUTES`, `PAY_ESCALATE_AT` | Pay links | no | 60, 0.8 |
| `ALT_WINDOW_HOURS` | No-passport alternatives window | no | 3 |
| `POLL_SECONDS`, `POLL_MAX_MINUTES`, `TIMEOUT_RECHECK_MINUTES`, `TIMEOUT_RECHECK_HOURS` | Ticket polling | no | 45, 30, 15, 72 |
| `CONFIRM_CARD_MINUTES`, `AUTO_BOOK_SECONDS` | Card staleness, auto-book | no | 20, 0 (off) |
| `SPLIT_SEARCH`, `SPLIT_MIN_SAVINGS_INR`, `SPLIT_MIN_SAVINGS_PCT`, `SPLIT_PAUSE_MINUTES` | Round trip as two tickets | no | true, 1000, 10, 60 |
| `DRY_RUN_FAIL_RETURN` | Test the return-leg failure (dry run only) | no | false |
| `HEARTBEAT_SECONDS`, `SEARCH_WORKERS`, `GROUP_MAX` | Ops knobs | no | 300, 16, 12 |
| `DATABASE_PATH` | SQLite file | no | `traveldesk.db` |
| `TRAVELDESK_DATA_KEY` | Fernet key for passport/DOB/IDs | yes to store documents | — (fails closed) |
| `PLAN_WATCH_HOURS`, `PLAN_DROP_MIN_INR`, `PLAN_HOTEL_GAP_HOURS`, `PLAN_STEP_TIMEOUT` | Planner | no | 6, 300, 24, 150 |
| `WEB_LOGIN_REQUIRED` | Web sign-in | no | true |
| `TRAVELDESK_WEB_HOST`, `TRAVELDESK_WEB_PORT` | Web bind | no | 127.0.0.1, 8787 |
| `DIGILOCKER_CLIENT_ID`, `_CLIENT_SECRET`, `_REDIRECT_URI`, `_BASE_URL`, `_RETURN_URL` | DigiLocker | no (503 without) | base `https://digilocker.meripehchaan.gov.in/public/oauth2`, return `/verification` |
| `OPS_DATABASE_URL` | Ops tables elsewhere (e.g. Postgres) | no | same SQLite file |
| `SUPPLIER`, `HOTEL_SUPPLIER` | Supplier switch | no | letsfg, = SUPPLIER |
| `OPS_SLACK_CHANNEL` | Ops alerts channel | no (alerts → log) | — |
| `WATCHDOG_INTERVAL_HOURS`, `FARE_DROP_THRESHOLD_PAISE`, `SCHEDULE_DRIFT_MINUTES`, `WATCHDOG_MIN_RECHECK_MINUTES` | Watchdog | no | 3, 50000, 20, 150 |
| `FX_API_BASE`, `LEDGER_CATCHUP_DAYS` | FX, catch-up | no | `https://api.frankfurter.dev/v1`, 30 |
| `DIGEST_TIME_IST`, `REFUND_PENDING_MAX_DAYS`, `DIGEST_MAX_ITEMS_PER_BUCKET`, `DASHBOARD_URL` | Digest | no | 19:00, 7, 10, — |
| `COMPANY_GSTIN`, `COMPANY_STATE_CODE`, `COMPANY_NAME/EMAIL/PHONE/ADDRESS` | GST | no | — |
| `TICKET_TIMEOUT`, `AWAITING_PAYMENT_ALERT` | Digest thresholds (durations like `2h`) | no | 2h, 30m |
| `GROUP_OFFER_MODE`, `PRICE_TOLERANCE_PCT` | Group booking | no | per_traveller, 5 |
| `DISPLAY_TZ` | Display time zone | no | Asia/Kolkata |
| `TBO_ENV`, `TBO_ALLOW_PROD`, `TBO_USERNAME`, `TBO_PASSWORD`, `TBO_END_USER_IP`, `TBO_CLIENT_ID`, `TBO_AGENCY_ID`, `TBO_URL_{SHARED,SEARCH,AIR,BOOK,SECTORS}`, `TBO_*` timing / cut-off / enrich settings, `FLIGHT_MARKUP`, `TBO_HOTEL_*`, `TBO_LOW_BALANCE_ALERT_PAISE` | TBO (see `ops/settings.py` comments) | only for SUPPLIER=tbo | staging, false, … |

**Feature flags.**

| Flag | Effect |
|---|---|
| `DRY_RUN` | Real bookings off when true |
| `AUTO_BOOK_SECONDS` | Auto-book after the card when > 0 |
| `SPLIT_SEARCH` | Price round trips as two one-way tickets too |
| `LOCAL_LLM_ENABLED` | Try the local model first |
| `WEB_LOGIN_REQUIRED` | Web sign-in |
| `SUPPLIER` / `HOTEL_SUPPLIER` | Which supplier |
| `TBO_ALLOW_PROD` | Allow TBO production calls |
| `TBO_AIR_AMENDMENT_ENABLED` | TBO Air Amendment |
| `GROUP_OFFER_MODE` | Group re-search vs shared offer |

`.env.example` lists `TBO_AIR_BASE_URL` and the per-group URLs are newer; `ops/settings.py` is the
authority.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="14-error-handling--logging"></a>

## 🚨 14. Error handling & logging

> [!TIP]
> **In short:** Users see a short sentence; the traceback stays in the log. Every outbound call, model call and inbound request is also written to `activity_log`.

**🔎 Where to look when something breaks:**

```mermaid
flowchart TD
    Q{"🚨 What broke?"}
    Q -- "a booking" --> A["bookings row: status + details"] --> A2["bot.log"]
    Q -- "a page or API call" --> B["web service console<br/>/activity: http_in"]
    Q -- "a supplier or model call" --> C["/activity: http_out + ai<br/>logs/timing.log"]
    Q -- "money" --> D["ops_events · daily digest · ops.log"]
    Q -- "slowness" --> E["request_timings · logs/timing.log"]
    Q -- "TBO" --> F["ops_tbo_api_log<br/>ops_flight_transitions"]
```

- **HTTP error format.** `{"error": "<sentence>", ...extra}`, where extra can be `sign_in`, `needs`,
  `field_errors`, `code`, `field`. Handlers raise `web/errors.py::BookingError(status, message,
  **extra)`. Uncaught exceptions → 500 with "Something went wrong. Check the web service log."
  (`server.py::_dispatch`). Tracebacks are never sent to the page.
- **Slack.** Failures are posted to the traveller as `:x:` / `:warning:` lines. Background threads
  catch and log (`log.exception`). Slack API failures never stop a booking thread (`_notify`, `_dm`).
- **Suppliers.** `ops/supplier/base.py::SupplierError(message, code, retryable, http_status)`;
  `logged_call` writes one line per call with trace_id, op, duration and outcome. LetsFG:
  `RestError` is mapped to result dicts.
- **Logs.**

  | Where | Content |
  |---|---|
  | `bot.log` / `ops.log` | launchd stdout/stderr (`deploy/launchd/*.plist.template`) |
  | `logs/timing.log` | `supplier=… op=… ms=…`, `http …`, `ai task=… model=… ms=…` (`timing.setup_file_log`) |
  | `activity_log` table | Every outbound HTTP call, model call and inbound request, per process; shown on the admin `/activity` page |
  | `ai_usage`, `request_timings` | Cost and latency |
  | `ops_tbo_api_log` | Redacted TBO request/response bodies |
- **Monitoring / alerts.**
  - Ops Slack channel: watchdog, digest, payment escalation, TBO manual review / low balance, a broken travellers.json (`check_travellers_health`).
  - A heartbeat line every 5 min in `bot.log`.
  - `activity_procs` tracks which processes are alive.
  - No external APM.
- **Where to look when something breaks.**
  1. `bot.log` / `ops.log` and the web service's console.
  2. `/activity` (admin) for failed outbound calls.
  3. The `bookings` row (`status`, `details`) for one request.
  4. `ops_events` and the digest for money leaks.
  5. `logs/timing.log` for slowness.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="15-deployment--environments"></a>

## 🚀 15. Deployment & environments

> [!TIP]
> **In short:** One macOS machine, launchd keeps the bot and the scheduler alive, and there's no container and no CI.

```mermaid
flowchart TB
    subgraph MAC["🍎 macOS host"]
        L["launchd"] -- "RunAtLoad + KeepAlive" --> BOT["🤖 com.traveldesk.bot → bot.log"]
        L -- "RunAtLoad + KeepAlive" --> OPS["⏱️ com.traveldesk.ops → ops.log"]
        WEB["🖥️ web service<br/>no plist [UNVERIFIED how it runs]"]
        DB[("🗄️ traveldesk.db")]
        ENV["📄 .env · travellers.json"]
        BOT --> DB
        OPS --> DB
        WEB --> DB
    end
    UI["🖥️ traveldeskbot-UI · Vite proxy"] --> WEB
```

**🔁 Developer loop** (no CI; the gates are local):

```mermaid
flowchart LR
    A["✏️ edit"] --> B["🧹 ruff check"] --> C["🧪 pytest"] --> D["🪝 pre-commit<br/>ruff, yaml/toml, secrets, .env guard"] --> E["📦 commit"]
```

**Local run** (README / CLAUDE.md commands):
```sh
python3.12 -m venv .venv && .venv/bin/pip install -r requirements-dev.lock && .venv/bin/pip install -e .
cp .env.example .env            # fill in Slack, Anthropic, LetsFG; keep DRY_RUN=true
cp travellers.example.json travellers.json
.venv/bin/alembic upgrade head  # ops_* tables
.venv/bin/python -m traveldesk                  # Slack bot
.venv/bin/python -m traveldesk.web              # web API on 127.0.0.1:8787
.venv/bin/python -m traveldesk.ops.scheduler    # ops jobs
```
**[UNVERIFIED]** The exact install command is not in a script. This is the conventional sequence
for `pyproject.toml` plus the lock files; `uv.lock` suggests `uv sync` also works.

- **Build.** There is no build step and no container (no Dockerfile in the repo).
- **Hosting.** One macOS machine. `scripts/install-launchd.sh` fills `deploy/launchd/*.plist.template`
  and loads `com.traveldesk.bot` and `com.traveldesk.ops` (`RunAtLoad`, `KeepAlive`). **There is no
  launchd template for the web service**, so how it runs in production is **[UNVERIFIED]**.
- **CI/CD.** None in the repo (no `.github/`). Quality gates are local: pre-commit (ruff check,
  ruff format --check, yaml/toml checks, private-key detection, a hook that refuses `.env` /
  `travellers.json` / `*.db`), plus `.venv/bin/pytest`.
- **Environments.** There are no dev/staging/prod environments for the app: `DRY_RUN` separates
  test from live bookings. TBO has its own `TBO_ENV=staging|prod` with a `TBO_ALLOW_PROD` guard.
- **Secrets.** Kept in `.env` on the host (git-ignored, blocked by pre-commit). Passport, DOB and
  ID data sit encrypted in SQLite under `TRAVELDESK_DATA_KEY`. There is no secrets manager.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="16-testing"></a>

## 🧪 16. Testing

> [!TIP]
> **In short:** 1,624 tests, all offline: stub tokens, `DRY_RUN=true`, a temp folder and a throwaway encryption key.

```mermaid
pie showData
    title 1,624 tests by area (pytest --collect-only, 2026-12-11)
    "Flight booking (Slack + booking/)" : 415
    "Ops layer" : 322
    "TBO flights" : 182
    "Planner" : 118
    "Suppliers + LetsFG client" : 115
    "Saved trips" : 99
    "Web /book + admin" : 98
    "Model layer" : 85
    "Travel policy" : 67
    "Infra (activity, db, config)" : 48
    "Hotels + places" : 47
    "IDs + DigiLocker" : 28
```

- **Run.** `.venv/bin/pytest` (quiet by default; `-o addopts=""` shows the summary line). Lint:
  `.venv/bin/ruff check src tests`.
- **Isolation** (`tests/conftest.py`): a temp `TRAVELDESK_HOME` with stub tokens, `DRY_RUN=true`,
  a throwaway data key and a stub travellers.json. "No real Slack / LetsFG / Claude call is made in
  any test." TBO tests use `httpx.MockTransport` (`tests/ops/tbo/fake_tbo.py`).
- **Scale.** 72 `test_*.py` files. The full suite was **1,624 passed** on 2026-12-11 (working tree
  of `feature/tbo-flights`).
- **What is covered.**
  - Slack flows: approval, need-info, payment link, round trips, stale cards and timeouts, DM messages.
  - Web: login, split, round trip, searches.
  - Agent routing, local LLM fallback, booking rule, fare choice.
  - Planner (v2, events, search dates).
  - Policy, trips, user IDs, DigiLocker, hotel search and details.
  - Ops: ledger and debit lifecycle, digest, FX, GST, group, watchdog, schema-vs-migration, suppliers.
  - TBO: client, search, fares, pax, SSR, booking with timeouts and concurrency, post-booking, cert.
- **Eval (not in the suite).** `tests/eval/plan_eval.py`: 20 planner cases with real Claude calls.
- **Gaps.**
  - No coverage measurement is configured.
  - No end-to-end test against live LetsFG, TBO or Slack.
  - No load tests.
  - No tests of the launchd scripts.
  - `web/plan.py` is tested but not routed.
  - Migrations are checked against the models (`tests/ops/test_schema.py`) but not run against a real DB copy.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="17-known-issues-tech-debt--risks"></a>

## ⚠️ 17. Known issues, tech debt & risks

> [!TIP]
> **In short:** Fine for one office on one machine. The things to fix before wider use are the plan read check, the default passwords and the in-memory state.

**🚦 Risk summary** (my assessment from the code below, not a measured rating):

| | Risk | Why it matters |
|:-:|---|---|
| 🔴 | Plan read access | Any signed-in traveller with a plan id can read that plan |
| 🔴 | Default passwords | `0000` for travellers, `admin`/`admin` for an empty admin table |
| 🟠 | In-memory sessions, jobs, limits | Lost on restart; blocks running more than one web process |
| 🟠 | One SQLite file, three processes | Write contention is the first bottleneck |
| 🟠 | Threads, not a queue | A crash drops in-flight searches |
| 🟡 | `slack/app.py` size, `compat.py` bridge | Slower, riskier changes |
| 🟡 | No retention on log tables | Tables grow without bound |

**TODOs in code** (grep `TODO|FIXME`):

| Where | TODO |
|---|---|
| `web/plan_api.py`, `plan/service.py::view` | **TODO(security)**: any signed-in user can read any plan by id |
| `trips/ratelimit.py` | Rate limits are per process; move them to a shared store when scaling |
| `trips/events.py`, `trips/service.py` | Realtime, notifications, price watch, group booking from a saved trip, external users |
| `plan/understand.py` | Visa and nationality rules are not read |
| `plan/itinerary.py`, `plan/checks.py`, `plan/costs.py` | Opening hours and restaurants not built; sight prices are an allowance |
| `plan/steps.py` | Trains / buses / road; review recency weighting |
| `plan/sights.py`, `packages_seed.py` | Many `TODO-VERIFY` timings and seasons to check by hand before launch |
| `hotels/details.py` | Hotel phone numbers (Places lookup proposed, not built) |
| `ops/supplier/tbo_hotels.py` | TBO hotels is a stub |
| `ops/supplier/letsfg.py` | Docstring points at `tbo.py`, which is now the `tbo/` package (stale reference) |

**Fragile spots / risks.**
- **Default credentials.** Web traveller password `0000`; admin `admin` / `admin` is created on an
  empty table. They are safe only while the service binds to 127.0.0.1 behind the UI proxy
  (`web/server.py` docstring).
- **Plan read access** (above). `GET /api/plan/<id>` checks sign-in, not ownership.
- **In-memory state.** Sessions, search jobs and rate limits are lost on restart, and the design
  assumes **one web process** (`SearchStore` docstring). Horizontal scaling needs a shared store.
- **One SQLite file, three processes** (WAL, `timeout=10`). Fine at this scale; write contention is
  the first bottleneck. `OPS_DATABASE_URL` can move the ops tables to Postgres; the bot tables cannot
  move without code changes.
- **Threads, not a queue.** A process crash loses in-flight threads. Start-up resume
  (`_resume_unfinished_bookings`) and the sweepers cover bookings, but not searches.
- **`slack/app.py` is 3,345 lines**, with a planned split. In `_handle_decision` (line ~937) an exception is
  "silently swallowed; fixed when app.py is split".
- **`compat.py`** is a temporary bridge: `slack/app.py`, `agents/claude_agent.py` and `plan/service.py` still read LetsFG-shaped dicts through it.
- **LetsFG.** No hold or cancel API (`ops/supplier/letsfg.py`). Split round trips can leave a paid
  outbound if the return fails (`booking/fare_choice.py` docstring; handled by the return-leg buttons
  and an ops alert).
- **No retention** for `activity_log`, `ai_usage`, `trip_events` **[UNVERIFIED]**: the tables grow
  without bound.
- **Dead code?** `claude_agent._classify_complexity`, `claude_agent.book`, `web/plan.py`.
- **Missing validation.** `MAX_PRICE` is the only global price cap; per-person caps come from the
  travel policy.
- **Scaling.** LetsFG search latency is 30–60 s per the Slack message text; `SEARCH_WORKERS` caps
  concurrent web searches.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="18-faq"></a>

## ❓ 18. FAQ

> [!TIP]
> **In short:** Questions are grouped: 🛡️ reliability & data · 🧠 models & cost · ✈️ booking behaviour · 🛠️ extending the code · 💰 money & ops · 🏗️ platform.

#### 🛡️ Reliability & data

1. **What happens if the flight API is down mid-booking?** LetsFG book is retried twice on
   transport, 429 or 5xx errors with the same idempotency key, so no double charge
   (`letsfg_rest.book_flight`). If it still fails, the row is `failed` and the traveller is told.
   During ticket polling, errors keep polling, then the `timeout` re-checker runs for 72 h
   (`slack/app.py::watch_booking`, `_timeout_rechecker`). For TBO, Book/Ticket are never retried:
   polling, then manual review (§5.8).
2. **Can a booking be made twice?** Guards: an atomic `claim_decision` and `claim_booking_start`,
   an existing `booking_ref` check (`claude_agent.confirm`), and LetsFG's `idempotency_key`
   (`letsfg_booking.idempotency_key`).
3. **Where is user data stored?** Contact data and grade in `travellers.json`. Passport, DOB and
   other sensitive fields are Fernet-encrypted in `traveller_secure` (`storage/secure_store.py`).
   ID documents and files are encrypted in `user_ids` / `user_id_files`. DigiLocker keeps the last
   4 characters only.
4. **Does a model ever see passport data or make a payment?** No. `traveller_profile.public_view`
   strips sensitive fields before the pick, and booking, payment and status are Python
   (`claude_agent.confirm`, `booking/letsfg_booking.py`).
#### 🧠 Models & cost

5. **How much does one booking cost us in LLM tokens?** Typical Slack flow: one Haiku extract plus,
   unless the rule decides, one Sonnet pick over ≤ 45 offer lines. Exact numbers are in `ai_usage`:
   `SELECT task_kind, model, AVG(input_tokens), AVG(output_tokens), AVG(est_cost_usd) FROM ai_usage
   GROUP BY 1,2`. **[UNVERIFIED]**: I did not read the live DB.
6. **Which models do we use?** `CLAUDE_HAIKU_MODEL` (default `claude-haiku-5-5`) for extract and the
   planner; `CLAUDE_SONNET_MODEL` (`claude-sonnet-5-5`) for the pick and the extract retry
   (`config.py`, `claude_agent.pick_model_for`).
7. **Can we run without Anthropic?** No. `config.py` exits without `ANTHROPIC_API_KEY`. The local
   model only handles `extract` / `pick`, with Anthropic as the fallback.
#### ✈️ Booking behaviour

8. **What is DRY_RUN?** When true (the default), `claude_agent.confirm` returns without booking and
   Slack shows "Dry run — would book". Never turn it off without the owner (`docs/CONSTRAINTS.md`).
9. **Does the web service book flights?** No. It marks the row `web_confirmed` and the bot books
   within ~5 s (`web/booking.py`). It does book hotels.
10. **How does the bot pick a flight?** `booking_rule.pick_offer` applies `BOOKING_RULE` in Python.
    Only when it is unsure does Sonnet choose from a shortlist; Python then verifies the id
    (`claude_agent._choose_one`).
11. **How are round trips priced?** The combined fare plus two one-way searches. Two tickets win only
    if they save ≥ ₹1,000 or 10 % (`booking/fare_choice.py`).
12. **What if the fare changed since the card was shown?** Cards older than 20 min re-price on
    Confirm (`_reprice_stale_card`). A `price_changed` from LetsFG triggers `reprice_and_reconfirm`.
13. **What if the traveller has no passport for an international trip?** A "no passport" button
    finds alternatives within ±3 h (`find_alternatives`) and offers manual booking
    (`request_manual_booking`).
14. **How is the travel policy enforced?** Badges are advisory. `policy/guard.py::check`
    re-evaluates on the server right before any booking (`off` / `warn` / `require_reason` / `block`)
    and records `ops_policy_decisions`.
15. **Who can book for others?** Only travel admins, through the group flow; each traveller gets
    their own booking (`booking/ticket_policy.py`, `ops/group.py`).
#### 🛠️ Extending the code

16. **How do I add a new supplier / integration?** Implement `ops/supplier/base.py::Supplier`
    (flights) or `hotel_base.HotelSupplier`, and add it to `get_supplier()` /
    `get_hotel_supplier()` (`ops/supplier/__init__.py`). Keep wire names inside the adapter
    (`docs/CONSTRAINTS.md`). TBO is the worked example.
17. **How do I add a new API endpoint?** Add a `(method, regex, handler)` to `Api.routes`, or a
    module with `handles()` / `handle()` wired in `Api.handle` (`web/server.py`). Raise `BookingError`
    for 4xx.
18. **How do I add a DB table?** Ops tables: an `ops_*` model in `ops/models.py` plus a new Alembic
    revision (never edit one that has run). Bot tables: `CREATE TABLE IF NOT EXISTS` in the owning
    module.
19. **Where do I see what the system did for one request?** The `bookings` row (status, details),
    the `/activity` admin page, `request_timings`, `ai_usage` filtered by `booking_id`.
#### 💰 Money & ops

20. **How are payments made?** LetsFG charges the saved card. If it is declined, LetsFG returns a
    secure pay link sent to the traveller or approvers, with reminders and escalation
    (`_start_payment_link`, `watch_payment`). TBO draws on a prepaid agency wallet
    (`tbo/payment.py`).
21. **Do we store card details?** No card data appears anywhere in this codebase; payment happens on
    LetsFG's pages and account.
22. **How are cancellations handled?** LetsFG has no cancel API: the dashboard marks rows and the bot
    tells the traveller (`notify_dashboard_cancellations`). TBO has a full cancellation flow (§5.8).
23. **How is GST tracked?** Per booking in `ops_bookings` (`ops/records.py::apply_gst`). Invoices are
    attached by CLI. The digest flags GSTIN and amount mismatches. `/traveldesk gst [month]` gives
    admins a summary.
24. **What does the ops team see daily?** The 19:00 IST digest: charged with no ticket, awaiting
    payment, unbilled, stale refunds, GST problems (`ops/digest.py`).
25. **How are fares watched after booking?** Every 3 h for held and ticketed bookings; drops ≥ ₹500
    and schedule moves ≥ 20 min alert (`ops/watchdog.py`). Planner holds re-check every 6 h
    (`plan/service.check_price`).
#### 🏗️ Platform & operations

26. **Is there multi-tenancy for SMEs?** Not yet. There is one org (`org_id=1`) and the
    `travellers.json` accounts (§11).
27. **How does the planner avoid inventing data?** The model only lays out days and names refs;
    times, map points, prices and closed days come from data or Python (`plan/itinerary.py`,
    `plan/shape.py`). Checks run after (`plan/checks.py`).
28. **Why are flight and stay booked separately?** LetsFG sells a flight and a stay for the same
    traveller at least 24 h apart (EU package-travel rules). The stay is queued
    (`PLAN_HOTEL_GAP_HOURS`, `plan/service.advance_stay`).
29. **How do I run one scheduler job now?** `python -m traveldesk.ops.scheduler --once watchdog`
    (or `digest`, `group_poll`, `ledger_catchup`, `tbo_reconcile`, `tbo_sectors`).
30. **What if travellers.json is broken?** The processes keep running with the last good copy (or
    nobody). The error is shown and admins are alerted (`config.TRAVELLERS_ERROR`,
    `check_travellers_health`).
31. **Is TBO live?** No. It is built and tested against mocks; it needs staging credentials and
    certification (`python -m traveldesk.ops.supplier.tbo.cert`).
32. **Can the web service run on several machines?** Not as written: sessions, search jobs and rate
    limits are per process, and the data is SQLite (§17).
33. **How are secrets kept out of git?** `.gitignore` plus a pre-commit hook that refuses `.env`,
    `travellers.json` and `*.db`, plus `detect-private-key`.
34. **What is the default web password and how do I change it?** `0000`; change it with
    `python -m traveldesk.web.user_auth <slack id>`. Admin panel: `python -m traveldesk.web.admin_auth admin`.

<p align="right"><a href="#top">⬆️ back to top</a></p>

---
<a id="19-glossary"></a>

## 📖 19. Glossary

> [!TIP]
> **In short:** Words you will meet in the code and in Slack messages.

| Term | Meaning |
|---|---|
| Wayvik | Product name (package `traveldesk`). Never "Claude" in user-facing text. |
| LetsFG | Current flight + hotel supplier (REST API) |
| TBO | TBO Universal Air API: next flight supplier (in progress) |
| Offer / pick | A searched fare / the chosen one with its booking ids (`details` JSON) |
| Card | Slack confirmation message with Confirm / Cancel |
| BOOKING_RULE | The company's plain-English pick rule, implemented in `agents/booking_rule.py` |
| Split / two tickets | Round trip booked as two one-way tickets |
| need_info / need_documents | Supplier needs more passenger details |
| web_confirmed | Bot row status written by the web; the bot books it |
| DRY_RUN | Simulated bookings (default on) |
| Ledger / debit | `ops_ledger` money rows: pending → confirmed / void |
| Leakage digest | Daily list of money problems |
| Watchdog | Fare-drop and schedule-drift checker |
| Roster | Group booking members (`ops_roster`) |
| Grade | Traveller's policy tier |
| Policy mode | off / warn / require_reason / block |
| Badge | Advisory policy result shown on an offer |
| Plan / trip (planner) | Planner output, `trips` table |
| Saved trip | Shareable trip, `ops_trips` |
| Hold / lock / cart | Planner: watch the fare / freeze the plan / what will be booked |
| PNR | Airline booking reference |
| SSR | Special service request (bags, meals, seats); TBO |
| TraceId / TokenId / ResultIndex | TBO session ids (search trace, daily auth token, result handle) |
| LCC / GDS / NDC | Low-cost carrier / Global Distribution System / New Distribution Capability fares |
| ITC | Input tax credit (GST) |
| IST | India Standard Time (Asia/Kolkata), used for display and daily boundaries |
| Paise | 1/100 rupee; ops money is integer paise |
| Socket Mode | Slack connection over websocket (no public URL) |

---

<p align="right"><a href="#top">⬆️ back to top</a></p>

---

Last verified against commit 1da28d6 (branch `feature/tbo-flights`, including its uncommitted working-tree changes) on 2026-12-11.
