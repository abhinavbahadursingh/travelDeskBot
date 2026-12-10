# TravelDesk Slack bot

`/traveldesk Delhi to Mumbai Tuesday morning` → the bot searches live fares on
LetsFG, Claude picks one by the company rule, the **requester** confirms in
Slack (or on the `/book` web page), and the PNR comes back once the ticket is
issued.

```
Slack /traveldesk or DM ─┐
                         ├─► slack/app.py ─► Claude (Haiku/Sonnet) picks ─► LetsFG REST (search)
/book web page ──────────┘        │
                                  ▼
               Confirm card (Slack DM) or Confirm & book (web)
                                  │
                                  ▼
          booking/letsfg_booking.py (Python, never the AI) ─► LetsFG REST (book, status, pay link)
                                  │
                                  ▼
             PNR / pay link / status ─► Slack DM or the web page
```

**Flights only.** No hotels, no trains, no manager-approval chain. The
traveller approves their own booking; travel admins approve group price rises
and can be sent pay links.

## Layout

| Path | What it does |
|---|---|
| `src/traveldesk/__main__.py` | `python -m traveldesk` — starts the Slack bot |
| `src/traveldesk/slack/app.py` | Slash command, DMs, confirm cards, passenger-details forms, polling, pay links |
| `src/traveldesk/agents/claude_agent.py` | Claude: route extraction, flight pick, Haiku ↔ Sonnet routing, usage tracking |
| `src/traveldesk/clients/letsfg_rest.py` | LetsFG Developer REST API: search, book, status, pay links |
| `src/traveldesk/booking/` | Deterministic booking, traveller profiles, passport checks, domestic detection, ticket policy |
| `src/traveldesk/web/` | JSON API for the `/book` page, the admin panel, ID's and `/verification` (DigiLocker) (`python -m traveldesk.web`) |
| `src/traveldesk/storage/` | SQLite `bookings` + `ai_usage`, encrypted secure store for passport/DOB |
| `src/traveldesk/ops/` | Ledger, watchdog, digest, group booking, GST, invoices, scheduler (see below) |
| `src/traveldesk/config.py` | Reads `.env` and `travellers.json` from the project root |
| `migrations/` | Alembic migrations for the `ops_*` tables |
| `src/traveldesk/trips/` | Saved & shared trips: snapshot, permissions, share links (`web/trips_api.py`) |
| `deploy/launchd/` | `launchd` plist templates for the bot and the ops scheduler (install with `scripts/install-launchd.sh`) |
| `tests/` | pytest, no network |
| `travellers.example.json` | Slack user → traveller profile |

The project root is `$TRAVELDESK_HOME` if set, else the current folder.

The web front end (dashboard `/`, booking `/book`, GST `/gst`) lives in the
sibling `traveldeskbot-UI` repo; its Vite server proxies `/api/book` and
`/api/admin` to `python -m traveldesk.web`.

## 1. Create the Slack app

1. <https://api.slack.com/apps> → **Create New App** → **From scratch**.
2. **Socket Mode** → on → app-level token with `connections:write` →
   `SLACK_APP_TOKEN` (`xapp-…`).
3. **Slash Commands** → create `/traveldesk`; turn on **Escape channels,
   users, and links** (needed for group booking `for @asha @ravi`).
4. **Interactivity & Shortcuts** → on. No Request URL needed with Socket Mode.
5. **OAuth & Permissions** → bot scopes `commands`, `chat:write`, `im:write`,
   `users:read`.
6. **App Home** → enable the **Messages tab** (DMs to the bot work like the
   slash command).
7. **Install to Workspace** → copy the **Bot User OAuth Token** (`xoxb-…`)
   into `SLACK_BOT_TOKEN`.
8. For ops alerts: create `#travel-ops` and `/invite @TravelDesk`.

## 2. Claude

`ANTHROPIC_API_KEY` is required. Each task goes to the smallest capable model:

| Task | Model |
|---|---|
| Complexity classification, route/airport extraction | Haiku |
| Picking a flight from the results | Sonnet |
| Multi-city, ambiguous or flexible requests; retry when airport codes look wrong | Sonnet |
| Trip planner: reading the conversation, laying out the days | Haiku |

A Haiku classifier with regex fast-paths decides. Model IDs are set by
`CLAUDE_HAIKU_MODEL` / `CLAUDE_SONNET_MODEL`. Every call is logged in the
`ai_usage` table with tokens and an estimated USD cost.

**The AI never touches money.** Claude only returns the chosen offer.
Search, booking, status checks and the passenger payload are plain Python.

## 3. LetsFG

Get a Developer REST API key at letsfg.co → developers and put it in
`LETSFG_API_KEY` (`LETSFG_TOKEN` is still accepted). Set up the LetsFG account
once on letsfg.co (saved card). If the card is declined or none is saved, the
bot sends a **Pay now** link to the traveller or to
`PAYMENT_APPROVER_SLACK_IDS`.

## 4. Install & run

Python 3.12.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock && pip install -e .
cp .env.example .env                         # fill in; keep DRY_RUN=true at first
cp travellers.example.json travellers.json   # add your team
alembic upgrade head                         # ops_* tables

python -m traveldesk                         # Slack bot
python -m traveldesk.web                     # /book, /plan (POST /api/plan) + admin API on 127.0.0.1:8787
python -m traveldesk.ops.scheduler           # watchdog, digest, group polling
```

In Slack: `/traveldesk help`, then `/traveldesk Delhi to Mumbai next Tuesday morning`.

**Admin console** (`/admin`). The web service has an admin login for managing travellers
(contact details in `travellers.json`, passport/DOB etc. in the encrypted
store — write-only, never returned), each traveller's travel policy grade and travel-admin
flag, the travel policy itself (`/admin/policy`) and its report (`/admin/report`). On first use it creates **admin / admin**;
change it straight away:

```bash
python -m traveldesk.web.admin_auth admin
```

Edits to `travellers.json` made in the panel are picked up by the bot without
a restart.

**Signing in on /book.** The /book page acts as one signed-in traveller. When
the page opens, and whenever you switch traveller in the picker, it asks for
that person's name and password. The name is filled in from their Slack
profile; their travellers.json name or Slack member ID work too. Everyone's
password is **0000** until it's changed:

```bash
python -m traveldesk.web.user_auth U0123ABCD   # Slack member ID
```

Sessions last 12 hours and end when the web service restarts.
`WEB_LOGIN_REQUIRED=false` turns the sign-in off.

**Logs and data**
```bash
tail -f bot.log
sqlite3 traveldesk.db 'SELECT id, status, price, pnr FROM bookings ORDER BY id DESC LIMIT 20;'
sqlite3 traveldesk.db 'SELECT model, task_kind, SUM(input_tokens), SUM(output_tokens),
  ROUND(SUM(est_cost_usd), 4) FROM ai_usage GROUP BY model, task_kind;'
```

**Tests**
```bash
pip install -r requirements-dev.lock
pytest -q
```
Tests never call Slack, Claude or LetsFG and never read the real `.env` or
`travellers.json`.

## 5. Keep it running 24/7

Two launchd services keep the bot (`com.traveldesk.bot`) and the ops scheduler
(`com.traveldesk.ops`) running and restart them if they stop. Their plists are templates
(`deploy/launchd/*.plist.template`) with no paths in them; the install script fills in the
project folder and installs them:

```bash
scripts/install-launchd.sh --dry-run   # see the plists it would install; changes nothing
scripts/install-launchd.sh             # install both and (re)start them
scripts/install-launchd.sh bot         # only one of them
launchctl kickstart -k gui/$(id -u)/com.traveldesk.bot   # restart after a .env change
```

The project folder is `TRAVELDESK_HOME` if set, otherwise the folder the script is in. After
moving the project, run the script again from the new place. **The bot starts live:** check
`DRY_RUN` in `.env` first. To stop and remove a service:
`launchctl bootout gui/$(id -u)/com.traveldesk.bot && rm ~/Library/LaunchAgents/com.traveldesk.bot.plist`.

## How the flow behaves

1. Employee runs `/traveldesk …`, DMs the bot, or searches on `/book`.
2. Checks: the employee has a traveller profile; near-duplicate requests
   within 5 minutes are blocked.
3. Claude extracts the route, Python searches LetsFG, Claude picks one offer
   by `BOOKING_RULE` / `MAX_PRICE`. Missing info or no match → the bot says
   so in the thread and a reply refines the search.
4. A card goes to the **requester's** DM with flight, price, fare rules and
   **Confirm & book** / **Cancel**. Only the requester can click; an atomic
   DB claim ignores duplicate clicks and Slack retries. On the web page the
   requester can confirm directly instead.
5. Missing passenger or passport details are collected in a private Slack
   form (or on the web page) and stored encrypted. No passport → other flights
   within ± `ALT_WINDOW_HOURS`, or a hand-off to the travel admins.
6. Python books through LetsFG with an idempotency key. A changed or expired
   fare is re-checked and re-approved, and so is a Confirm on a card older than
   `CONFIRM_CARD_MINUTES`. A declined card → pay link.
7. Status is polled every `POLL_SECONDS` for up to `POLL_MAX_MINUTES`. **The
   bot never says a ticket is issued until LetsFG returns a PNR.** A
   web-only booking reports on the web page instead of Slack. Still not
   ticketed by then → `timeout`, re-checked every `TIMEOUT_RECHECK_MINUTES` for
   `TIMEOUT_RECHECK_HOURS`, so a late ticket is still recorded.
8. On restart, in-flight bookings are picked up again
   (`_resume_unfinished_bookings`).

## Verified IDs from DigiLocker (`/verification`)

A signed-in traveller can import their **Aadhaar, PAN card and driving
licence** from DigiLocker on the `/verification` page (UI repo:
`src/pages/Verification.tsx`). Backend: `src/traveldesk/web/digilocker.py`;
tests: `tests/test_digilocker.py`.

**Flow**

1. **Link DigiLocker** → `POST /api/digilocker/link` returns DigiLocker's
   sign-in URL (OAuth 2.0 authorization code + PKCE S256) and sets a
   10-minute HttpOnly cookie. The page sends the browser there.
2. The traveller signs in at DigiLocker and allows access. DigiLocker sends
   the browser to `GET /api/digilocker/callback`, which checks the one-time
   `state` and the cookie (only the browser that started the link can finish
   it), exchanges the code, keeps the token encrypted (`digilocker_links`
   table, `TRAVELDESK_DATA_KEY`) and redirects to
   `/verification?digilocker=linked|cancelled|failed|expired`.
3. **Fetch my IDs** → `POST /api/fetch-ids` reads the documents from
   DigiLocker and returns a **preview** (name, last 4 of the number, issue
   date, photo). **Nothing is stored.** The preview expires after 10 minutes.
4. The traveller ticks the IDs to keep and the permission box →
   `POST /api/fetch-ids/save {preview, keep, consent: true}`. Anything other
   than the literal `consent: true` is refused.
5. `GET /api/fetch-ids` lists the saved, verified IDs. They also show on the
   ID's page with a DigiLocker badge, can be removed, and can't be edited
   (a fresh fetch updates them). **Unlink** (`DELETE /api/digilocker/link`)
   revokes the token at DigiLocker and forgets it here. IDs already saved
   stay until they are removed.

**What is kept:** type, name on the ID, the **last 4 characters** of the
number, issue date, and when it was verified, encrypted in `user_ids`.
**Never kept:** full numbers (the Aadhaar Act bars storing full Aadhaar
numbers without UIDAI authorisation), photos, the documents themselves, or
the name, DOB and gender from DigiLocker's token response. Tokens, numbers and
the authorization code are never logged.

**Setup**

- Register as a DigiLocker requester (partner) to get a client ID and secret,
  with the redirect URI `https://<ui host>/api/digilocker/callback`. The UI's
  Vite server proxies `/api/digilocker/` and `/api/fetch-ids` to the web
  service.
- Set the `DIGILOCKER_*` settings (see `.env` below). Without them the page
  says DigiLocker isn't set up and linking returns 503.
- Before going live, check the endpoint paths and certificate XML fields in
  `digilocker.py` (`/1/authorize`, `/1/token`, `/1/revoke`, `/2/files/issued`,
  `/3/xml/<uri>`, `/3/xml/eaadhaar`; doc types `ADHAR`, `PANCR`, `DRVLC`)
  against the API spec in your partner agreement. They follow DigiLocker's
  published partner API, but have only been tested against a local fake.

## Holiday and pilgrimage packages (`/packages`)

A package is a curated, tagged, ready-made planner request. It is **not** a bundled
booking and stores **no price**: LetsFG books a flight and a hotel separately and
refuses the second one for the same traveller for 24 hours (EU package-travel law,
`clients/letsfg_rest.py`). "Plan this trip" opens `/plan?package=<slug>`, which shows the
package as a chip above an empty box; the traveller adds their own words (where from, when,
who) and the page sends `POST /api/plan {text, package_slug}`. The server merges the
package's request and settings with that text, **the traveller's words winning**, and the
usual flow takes over: questions → plan (priced live) → lock → cart → checkout.

- Table `ops_packages` (migration 0008, `ops/models.py` `Package`); logic in `traveldesk/packages.py`.
- Read API, open, no sign-in: `GET /api/packages?type=&tags=a,b&destination=&month=` and
  `GET /api/packages/<slug>` (`web/packages_api.py`). Seasonal packages out of season come
  back under `upcoming` with `season.opensIn`.
- Create/update for now: `python scripts/seed_packages.py` (upserts `packages_seed.py` by
  slug; `--list`, `--delete SLUG`). Run `alembic upgrade head` first.
- How the merge works (`packages.conversation`, `packages.apply_settings`): the planner reads
  the traveller's words first and the package's request after, marked as the fallback. The
  settings are not put in the text; they fill a field of the planner's reading only where
  the traveller didn't say it. Activities are added to the traveller's.
- Char Dham is seeded with `is_active=False` (needs a multi-city planner; the planner plans
  one destination at a time). Its `seasonal_open`/`seasonal_close` are placeholders: set
  them each year to the dates the temple committees announce.
- Temple times live in `plan/sights.py`. Rows with `verified=False` are candidates for a
  person to check; the planner shows "Check timings" for them and ignores their closed days.

## Saved & shared trips (`/trips`, `/t/<token>`)

"Save trip" on the planner or on Book a trip's picked flight stores a **snapshot**
(`ops_trips` + items; migration 0009, `traveldesk/trips/`). It doesn't follow later edits to the plan,
and the trip page says "Saved from plan on <date>". The owner shares it with a link
(`POST /api/trips/<id>/share`: role viewer or editor, default 7 days, at most 30, unlimited uses
unless `max_uses`). The link opens a read-only preview at `/t/<token>` with no sign-in. "Sign in to
join" makes the signed-in traveller a member with the link's role. Members vote and comment;
editors also change items. Only the owner manages members and links, and only the owner books:
"Book" opens the planner trip, or /book, it came from.

- Permissions: `trips/access.py`, checked on the server for every call. Non-members get 403;
  expired, revoked or used-up links get 410 with `code`.
- `/api/join` is rate-limited per client (X-Forwarded-For from the UI's local proxy) and per token,
  in memory.
- Members are shown by name only. Contacts typed into an invite are visible to the owner only.
- **Share with companions** next to Save trip (planner, Book a trip) saves the plan if needed and
  opens the share dialog straight away. A plan changed since its last save is saved again.
- Slack: `/traveldesk share <trip>` (id or part of the title; empty = latest) replies **only to
  you** (ephemeral) with a summary and a 7-day viewer link to copy.
- Voice/text on the planner: "share this trip with Asha" / "…with asha@example.com" saves the
  plan if needed and makes a link with them invited (`lib/planCommands.ts` `shareTarget` in the UI).
- Set `DASHBOARD_URL` so share links are absolute; without it they are `/t/<token>` and the page
  adds its own address.
- Run `alembic upgrade head` once (adds the six `ops_trip*` / `ops_share_links` tables).
- Not in v1 (TODOs in the code): realtime updates, notifications, group booking and cost split,
  price-watch alerts, accounts for people outside travellers.json.

## Travel policy (In policy / Out of policy)

A company travel policy is checked in plain Python (`traveldesk/policy/`), with no model calls.
Every flight card on /book, the planner's flight and stay (and their alternatives), saved trip
items, rooms in the hotel popup and Slack confirmation cards get a badge: **In policy**,
**Out of policy** (with the reasons) or **Can't check** (data missing: never counted as in).

- **Rules** are per traveller grade (`"grade"` in `travellers.json`, default `"default"`; a grade
  with no rules of its own uses the default's). Flights: allowed cabins, max fare per one-way
  (optionally per distance band: domestic short / domestic long / international, short-haul
  cut-off 1,000 km by default), minimum days ahead, max stops, max journey time, refundable
  required, preferred airlines (a preference only) and blocked airlines. Hotels: max per night by
  city tier (tier 1 seeded with the eight metros; unlisted cities are tier 2 and the badge says so),
  max stars, free cancellation required, preferred chains (a preference only).
- **Hotel rooms**: the per-night cap is per room. The planner asks LetsFG for the rooms the
  traveller asked for ("2 rooms"; else one room for everyone) and keeps that count; without it
  the check uses 1 room and says "(assumed 1 room)".
- **Money** is checked in INR with the ops FX rates; no rate means "Can't check: currency".
  LetsFG flight searches are for one adult, so the offer price is per person: a round-trip fare
  without per-direction prices is halved and marked "(approx)"; two tickets are checked one by one.
- **Modes**: `off` (nothing), `warn` (booking goes ahead after a warning), `require_reason`
  (default: out-of-policy bookings need a reason of at least 10 characters) and `block`
  (out-of-policy is refused; "Can't check" is allowed with a warning in every mode).
- **Enforcement** happens on the server just before booking, from its own copy of the offer:
  /book Confirm (and group bookings), planner checkout (flight and stay) and the Slack Confirm
  button. Every checked booking writes an `ops_policy_decisions` row (policy version, status,
  violations, reason, spend over the cap).
- **Ranking**: the planner picks the best in-policy flight and stay and shows the best overall
  after it when that one is out of policy. In Slack, only an in-policy flight is auto-booked; if
  none is in policy the bot posts the top three with their reasons and books only after a choice
  (with a reason in `require_reason` mode).
- **Admins** create and update the policy in the admin console at `/admin/policy` and see
  `/admin/report` (CSV export); the old `/settings/policy` links redirect there. Who counts: anyone
  signed in to the admin console (admin ID + password), or a traveller signed in as themselves with
  `"admin": true` in `travellers.json` (the "Travel admin" box on the Travellers tab) or listed in
  `TRAVEL_ADMIN_SLACK_IDS`. A traveller's grade is set on the Travellers tab too ("Policy grade").
  Saving adds a new version; old versions are never changed and old decisions keep their version.
  The server checks admin rights.

Setup: back up the database, then run `alembic upgrade head` once (migration 0010 adds
`ops_policies`, `ops_policy_rules`, `ops_policy_decisions`). Until a policy is saved there are no
badges and no checks.

### Travel policy: manual UI checklist

The vitest tests render the pages as HTML, so clicks and typing are checked by hand. With a
policy saved (mode `require_reason`, a fare cap below today's fares) and the web service and
UI running:

- [ ] **/book badges:** each flight card shows In policy / Out of policy / Can't check; clicking a
      red badge opens its reasons and clicking again closes them, without selecting the card.
- [ ] **In policy only:** ticking it hides red and grey cards (also in "See all flights"); with
      nothing in policy it says so; unticking brings them back. No toggle when the policy is off.
- [ ] **Reason dialog (/book):** Confirm on an out-of-policy flight opens it; a reason under 10
      characters shows the error and keeps the button disabled; Esc and Back close it without
      booking; a valid reason books, and the reason shows in the report.
- [ ] **Warn mode:** the dialog asks only "Book anyway". **Block mode:** the service's refusal
      shows under Confirm and nothing is booked.
- [ ] **Policy changed under the page:** change the cap on /admin/policy, then Confirm a card
      whose badge still says In policy: the dialog opens with the service's reasons.
- [ ] **Planner:** flight, alternatives and stay show badges; an out-of-policy best stay appears
      as "Best overall, outside the policy"; Check out with an out-of-policy item opens the dialog.
- [ ] **Saved trips and hotel popup:** trip items and each room in "View details" show badges;
      clicking a badge doesn't open the popup or the card behind it.
- [ ] **/admin console:** signed out, it asks for the admin ID; the Travel policy card shows the
      live version and mode (or "Not set"); the tabs switch between Travellers, Travel policy and
      Policy report, and /settings/policy opens /admin/policy. A traveller marked Travel admin but
      not signed in to the console still opens the two policy tabs.
- [ ] **Travellers tab:** Edit → "Travel policy": typing "VP level!" as the grade shows its error;
      setting "senior" and ticking Travel admin shows both pills in the table; a grade with no
      rules says the default applies; a TRAVEL_ADMIN_SLACK_IDS admin's box is ticked and locked.
- [ ] **Travel policy tab:** with no policy, Create policy opens the suggested rules and saves
      version 1; with one, Update policy opens it and the card at the top shows the new version
      after Save. Non-admins see "Only travel admins…". Typing "12k" in a fare field shows its error; Save lists the count
      and saves nothing; adding a grade, ticking "Own flight rules", adding and removing a city
      and Save create a new version; View on an old version shows it read-only.
- [ ] **Policy report tab:** changing the months reloads it; "Reasons" expands a row;
      Export CSV downloads a file that opens in a spreadsheet, with Out of policy and Can't
      check rows.
- [ ] **Keyboard:** Tab stays inside the reason dialog; focus returns to Confirm after it closes.

## Safety switches

- `DRY_RUN=true` — search and pick only; nothing is booked.
- Only the requester can confirm their own booking; duplicate clicks are no-ops.
- Booking calls are plain Python with idempotency keys, never the AI.
- Passport and DOB are encrypted at rest (`TRAVELDESK_DATA_KEY`) and never
  sent to Claude.
- The web service binds to `127.0.0.1` only; `/book` has no login (admin
  routes do).

## `.env`

`.env.example` lists every setting with comments. The main ones:

| Variable | Required | Default | Notes |
|---|---|---|---|
| `SLACK_BOT_TOKEN` | yes | — | `xoxb-…` |
| `SLACK_APP_TOKEN` | yes | — | `xapp-…`, Socket Mode |
| `ANTHROPIC_API_KEY` | yes | — | |
| `CLAUDE_HAIKU_MODEL` | no | `claude-haiku-5-5` | |
| `CLAUDE_SONNET_MODEL` | no | `claude-sonnet-5-5` | |
| `LETSFG_API_KEY` | when `SUPPLIER` or `HOTEL_SUPPLIER` is `letsfg` (the default) | — | or `LETSFG_TOKEN` |
| `LETSFG_API_BASE` | no | `https://letsfg.co/developers/api/v1` | |
| `CURRENCY` | no | `INR` | |
| `BOOKING_RULE` | no | cheapest nonstop economy in the window | Plain language |
| `MAX_PRICE` | no | — | Hard cap per person |
| `DRY_RUN` | no | `true` | Flip only for a watched live test |
| `TRAVEL_ADMIN_SLACK_IDS` | no | — | Hand-offs; only admins can book for others |
| `GROUP_MAX` | no | `12` | Most travellers per group booking, in Slack and on `/book` (the page reads it from `GET /api/book/limits`) |
| `PAYMENT_APPROVER_SLACK_IDS` | no | traveller | Who gets pay links |
| `PAY_LINK_TIMEOUT_MINUTES` | no | `60` | |
| `PAYMENT_BACKUP_APPROVER_SLACK_IDS` | no | travel admins | Get an unpaid link at `PAY_ESCALATE_AT` |
| `PAY_ESCALATE_AT` | no | `0.8` | Share of the link's lifetime; `0` = off |
| `ALT_WINDOW_HOURS` | no | `3` | No-passport alternatives |
| `POLL_SECONDS` / `POLL_MAX_MINUTES` | no | `45` / `30` | |
| `TIMEOUT_RECHECK_MINUTES` / `TIMEOUT_RECHECK_HOURS` | no | `15` / `72` | Re-check `timeout` bookings; `0` = off |
| `CONFIRM_CARD_MINUTES` | no | `20` | Older cards re-price on Confirm; `0` = off |
| `HEARTBEAT_SECONDS` | no | `300` | `0` = off |
| `SEARCH_WORKERS` | no | `16` | web searches that run at once; more wait in a queue |
| `DATABASE_PATH` | no | `traveldesk.db` | Relative to the project root |
| `TRAVELDESK_DATA_KEY` | for passport data | — | Fernet key |
| `DIGILOCKER_CLIENT_ID` / `DIGILOCKER_CLIENT_SECRET` | for /verification | — | DigiLocker partner credentials |
| `DIGILOCKER_REDIRECT_URI` | for /verification | — | Registered with DigiLocker; `https://<ui host>/api/digilocker/callback` |
| `DIGILOCKER_BASE_URL` | no | `https://digilocker.meripehchaan.gov.in/public/oauth2` | Sandbox or production |
| `DIGILOCKER_RETURN_URL` | no | `/verification` | Where the browser lands after DigiLocker |

Ops-layer settings (`OPS_*`, `SUPPLIER`, watchdog, digest, GST) are described below.

## Remaining blockers for real bookings

- A LetsFG Developer API key with booking enabled, and the account set up on
  letsfg.co (saved card).
- One watched, low-stakes live booking with `DRY_RUN=false` to verify search →
  book → payment → PNR end to end. No real PNR has come through yet.
- TBO supplier credentials (holds, re-quote, refunds — see `TODO(TBO)` in
  `ops/supplier/tbo.py`).

## Safe-test checklist

1. `DRY_RUN=true`, `pytest -q` → all green.
2. `/traveldesk DEL to BOM next Tuesday morning` → card in DM → Confirm →
   dry-run notice.
3. Another user clicks Confirm → "not authorized"; DB unchanged.
4. Confirm twice → second click says "already confirmed".
5. `ai_usage` shows Haiku and Sonnet rows with token counts.
6. Only then, in a quiet window, set `DRY_RUN=false` and make one low-stakes
   booking you are ready to let go through.

## Ops layer (`traveldesk.ops`)

Ledger-grade records beside the original bot, plus (in later phases) the fare/schedule
watchdog, the end-of-day leakage digest, group booking and policy simulation.

**Separate tables, same database.** Everything is in `ops_*` tables
(`ops_travelers`, `ops_requests`, `ops_bookings`, `ops_segments_snapshot`, `ops_ledger`,
`ops_events`). The bot's own `bookings` / `ai_usage` tables, and the dashboard that reads
them, are not changed. Alembic only sees `ops_*` tables (its version table is
`ops_alembic_version`), so a migration can never alter or drop the bot's tables.

**Rules**
- Money is integer paise (`fare_paise`, `amount_paise`). Ledger amounts are positive; `type`
  (`debit | refund | fee | credit_note`) gives the direction.
- Times are stored in UTC (timezone-aware) and shown in Asia/Kolkata. LetsFG gives airport-local
  times with no offset: each is read in its airport's time zone (`airportsdata`); an airport
  not in that table is left empty instead of being stored wrong.
- Non-INR bookings are recorded in INR at the booking date's ECB rate (`FX_API_BASE`,
  Frankfurter, default `https://api.frankfurter.dev/v1`; the UI dashboard reads the same
  setting from this `.env` for AI cost in rupees), with the original currency, amount and rate kept on the booking. If no rate
  can be fetched, the `ledger_catchup` job (every 30 min) records it later.
- Every booking is written as requests → bookings → ledger debit in **one transaction**, and
  every write is idempotent (unique supplier ref, ledger idempotency key, event dedupe key).
- **The debit is written when the supplier accepts the booking, not when the ticket arrives.**
  One debit per supplier booking (key `debit:{supplier}:{supplier_ref}`), with a status:

  | Supplier answer | Booking status | Debit |
  |---|---|---|
  | Accepted (charged) | `pending` | `pending`, at the booked fare |
  | Pay link ("payment needed", nothing charged) | `awaiting_payment` (+ link, expiry) | none |
  | Pay link paid | `pending` | `pending` |
  | Ticket issued | `ticketed` | the same row → `confirmed` (charged amount); created if missing |
  | Refused / cancelled / pay link expired before a ticket | `failed` / `cancelled` | `void` (if any) |

  The group poller, the bot's own single-booking flow and the legacy mirror all write through
  the same key, so restarts and re-runs never add a second debit. Bot single bookings are
  tracked from the moment LetsFG accepts them (guarded calls in `slack/app.py`).
- `ops_travelers.passport_no` stores only the last 4 digits. The full number stays in the
  encrypted `traveller_secure` store.
- Only `traveldesk.ops.supplier` talks to suppliers. Every call is logged with a `trace_id`.
  `SUPPLIER=letsfg` is live; `SUPPLIER=tbo` raises `NotImplementedError` (TODOs for hold PNR,
  re-quote, cancel/refund, wallet balance and invoices/GST are in `ops/supplier/tbo.py`).

**How tickets get in.** When the bot sees LetsFG `completed` with a PNR, it calls
`traveldesk.ops.legacy.mirror_legacy_id`, which writes the request, booking and debit. A
failure there is logged and never blocks the ticket message.

**Environment**

| Variable | Default | Meaning |
|---|---|---|
| `OPS_DATABASE_URL` | empty → `sqlite:///<project root>/<DATABASE_PATH>` | SQLAlchemy URL for `ops_*` tables |
| `SUPPLIER` | `letsfg` | `letsfg` or `tbo` (stub) |
| `TICKET_TIMEOUT` | `2h` | A pending (charged) debit with no ticket after this → digest "Charged, no ticket"; a pending group traveller → "needs action". `90m`, `2h`, `1h30m` or minutes |
| `AWAITING_PAYMENT_ALERT` | `30m` | An unpaid pay link older than this → digest "Awaiting payment" |
| `GROUP_OFFER_MODE` | `per_traveller` | `per_traveller`: re-search the same flight and book a fresh offer for each traveller. `shared`: book the one picked offer for everyone (only if LetsFG allows offer reuse) |
| `PRICE_TOLERANCE_PCT` | `5` | A re-priced fare may rise this much (and stay ≤ `MAX_PRICE`) and still book without asking |
| `DISPLAY_TZ` | `Asia/Kolkata` | Time zone for Slack text |

**Set up / upgrade the tables** (from the project root, bot stopped or running — WAL mode):

```bash
alembic upgrade head                      # creates/updates ops_* tables
python -m traveldesk.ops.legacy backfill  # mirror bookings already ticketed by the bot
alembic downgrade base                    # removes ops_* tables only
```

**Tests:** `pytest tests/ops` — fresh SQLite per test, built by the real migration;
a `FakeSupplier` (tests/ops/fakes.py) stands in for LetsFG. No network calls.

### Scheduler

Ops jobs run in their own process (the bot doesn't need restarting for them):

```bash
python -m traveldesk.ops.scheduler                 # run forever (first watchdog pass at start-up)
python -m traveldesk.ops.scheduler --once watchdog # one pass, then exit
python -m traveldesk.ops.scheduler --once digest   # post today's digest now (once per IST day)
python -m traveldesk.ops.scheduler --once group_poll  # check pending group tickets now
python -m traveldesk.ops.scheduler --once ledger_catchup  # record completed bookings the ledger missed
```

Keep it running with launchd, like the bot (logs to `ops.log`):

```bash
scripts/install-launchd.sh ops   # see "Keep it running 24/7" above
```

Jobs never overlap (`max_instances=1`), missed runs collapse into one, and every job is
idempotent, so restarts are safe. Without `SLACK_BOT_TOKEN` alerts are only logged.

### Slack setup for ops

- Scopes: the bot's existing `chat:write` and `im:write` are enough. Add `chat:write.public`
  only if you'd rather not invite the bot to the ops channel.
- Create `#travel-ops`, `/invite` the bot, set `OPS_SLACK_CHANNEL`.
- Interactivity must be on (it already is for Confirm). The scheduler posts the messages; the
  bot's Socket Mode app receives the **[Acknowledge]** clicks, so restart the bot once after
  upgrading.

### Fare-drop & schedule-drift watchdog (every `WATCHDOG_INTERVAL_HOURS`, default 3)

Checks held/ticketed bookings that haven't departed and weren't checked in the last 150 min:

| Finding | Action |
|---|---|
| Held, fare down ≥ ₹500 | Re-quote the hold at the lower fare (`fare_requoted`); if the supplier can't, ask ops to do it (`fare_drop`) |
| Ticketed + refundable, fare down ≥ ₹500 | Tell ops only (`fare_drop`) |
| Ticketed, not refundable / unknown | Nothing |
| Departure or arrival moved ≥ 20 min | DM the traveller + post to ops (`schedule_drift`) |

Every check stores an `ops_segments_snapshot`. Messages look like *"Optimization caught: fare
dropped ₹1,000"* or *"DEL-BOM departure moved 35m earlier — check cab/meetings"*, with an
**[Acknowledge]** button (first click is recorded as an `acknowledged` event).

The same change never alerts twice (dedupe key = booking + new fare/times). If Slack is down,
the alert is kept and the unsent targets are retried on the next runs (for 48 h).

**LetsFG limits.** LetsFG bookings are never `held`, so re-quoting only happens with TBO.
LetsFG's booking status has no flight times, so a schedule change is found by re-searching
the trip: same flight number at a new time = moved. If the flight number isn't known (older
picks), a re-timed flight just looks "not found" (`flight_not_found` event, no alert).

### End-of-day leakage digest (daily at `DIGEST_TIME_IST`, default 19:00 IST)

One Block Kit post to `OPS_SLACK_CHANNEL`. Each booking lands in at most one bucket:

| Bucket | Listed when |
|---|---|
| Charged, no ticket | a `pending` debit older than `TICKET_TIMEOUT` and the booking has no PNR — buttons [Mark resolved], [Open booking] |
| Awaiting payment | a pay link unpaid for more than `AWAITING_PAYMENT_ALERT` (shows its expiry) — buttons [Open pay link], [Mark resolved] |
| Ticketed, no ledger debit or invoice | status `ticketed` and no debit, or the debit has no invoice number |
| Refund pending > 7 days | `refund_pending` for longer than `REFUND_PENDING_MAX_DAYS` (from `status_changed_at`) |
| GST missing/mismatched or invoice ≠ debit | invoice GSTIN missing, invalid (format + check digit), or not `COMPANY_GSTIN`; or invoice amount ≠ debit |

Buckets appear in that order and are numbered as shown. Each item is one line (route, date, PNR, traveller, fare — problem) with **[Mark resolved]**
(hides it from later digests; event `leak_resolved`) and **[Open booking]** (opens the dashboard
at `/dashboard?booking=<id>`; only for bookings the bot made, and only if `DASHBOARD_URL` is set).
Empty buckets are skipped; nothing at all → "All clear". Posted once per IST day; if Slack
fails, the next run posts it. Long buckets are cut to fit Slack's 50-block limit with a
"+N more" line.

```bash
python -m traveldesk.ops.digest --list    # today's items in the terminal (#id = ops booking id)
python -m traveldesk.ops.invoices attach <id> --invoice-no INV-123 --gstin 27AAPFU0939F1ZV --amount 10500.50
```

### GST

Rates live in `src/traveldesk/ops/gst_rates.json`, versioned by `effective_from` (add a new version for a
rate change). `itc_eligible` is `false` everywhere until your CA confirms otherwise. Each ticketed booking
gets a GST estimate (flight, cabin from the offer, taxable value backed out of the fare); the supplier
invoice replaces it. Same state as the company (`COMPANY_STATE_CODE`, else from `COMPANY_GSTIN`) →
CGST + SGST, otherwise IGST. Invoice GST more than ₹1 from the computed figure is flagged.

```bash
alembic upgrade head   # once: adds the GST columns (migration 0006)
python -m traveldesk.ops.invoices attach <id> --invoice-no INV-123 --supplier-gstin 29AAGCB7383J1Z4 \
    --invoice-date 2026-11-20 --taxable 10000 --igst 500 --invoice-url https://…   # hotel: --category hotel --per-night 6800
python -m traveldesk.ops.invoices itc-claimed <id>
```

In Slack (travel admins): `/traveldesk gst [2026-11 | Nov | FY2026-27]` → summary + link to the dashboard's `/gst` page
(filters, per-booking breakdown, GSTR-2B-style CSV export).

LetsFG sends invoices by email, not through its API, so every LetsFG ticket starts in bucket 1
until its invoice is attached (or it's marked resolved). With TBO, invoice number and GSTIN
will be filled automatically (TODO in `ops/supplier/tbo.py`).

### Group booking (split roster)

```
/traveldesk DEL to Dubai 12 Dec morning for @asha @ravi @meera
```

- **Who:** only travel admins (`TRAVEL_ADMIN_SLACK_IDS`) can book for others. Anyone else gets
  "ask a travel admin". Requests without @mentions keep the normal single-person flow.
- **How many:** at most `GROUP_MAX` travellers per request (default 12). The same limit
  applies to group booking on the `/book` page.
- **Slack setting:** turn on **Escape channels, users, and links** for `/traveldesk`
  (Slash Commands → edit). Without it Slack sends `@asha` as plain text and the bot asks
  you to fix the setting. DMs to the bot always carry real mentions.
- **Checks per traveller:** in `travellers.json` · Slack name shares the profile's given or
  family name (catches a wrong Slack ID) · booking details complete — international trips need a
  passport valid ≥ 6 months after the last flight · fare ≤ `MAX_PRICE`. Reasons name the field,
  never its value.
- **One confirm:** the requester gets one card, "7 ready / 3 need action", and one
  **[Book 7 travellers · ₹…]** button. Each ready traveller is booked as a separate one-passenger
  booking, so one refusal (sold out, fare expired) only affects that person.
- **Fresh offer per traveller** (`GROUP_OFFER_MODE=per_traveller`, default): before each
  traveller, the bot re-searches the same flight — same carrier, flight number(s) and departure
  time — and books a fresh offer. Gone → "needs action: flight no longer available". A changed
  fare follows the price rules below. `shared` books the one picked offer for everyone.
- **Price rules** (fresh offers, every [Fix & retry], every [Book at ₹X]):

  | Fresh fare vs the fare shown for that traveller | Result |
  |---|---|
  | same or lower | book |
  | up ≤ `PRICE_TOLERANCE_PCT` and ≤ `MAX_PRICE` | book; the card shows "₹25,600 (was ₹25,000)" |
  | up more, or over `MAX_PRICE` | not booked; the card shows "₹25,000 → ₹27,500 (+10%)" with **[Book at ₹27,500]** |
  | not available (retry) | "needs action: fare expired — send a new request" |

  [Book at ₹X] re-checks once more and books only at ₹X or lower (the admin's click is the
  approval, even over `MAX_PRICE`); if the price moved again, the card shows the new one and a
  new button. Nothing is ever booked at a price that isn't on the card.
- **Result:** the card becomes "7 booked / 3 need action". Each exception has its reason and
  **[Fix & retry]**, which re-loads that traveller's profile, re-prices (rules above) and books only
  them (with a fresh booking key, so the supplier doesn't replay the earlier refusal).
- **Tickets:** LetsFG tickets asynchronously. The bot polls until each PNR arrives (the
  scheduler's `group_poll` job every 5 min covers restarts), then records request → booking →
  ledger debit and DMs the traveller their PNR. Still not ticketed after `TICKET_TIMEOUT` →
  "needs action" (the pending debit stays and shows in the digest). A pay link that expires or is
  closed → "needs action", nothing charged.
- `DRY_RUN=true`: everything up to the booking call runs; the card says "would be booked".

All one flight: the bot picks it with the same picker and `BOOKING_RULE` as single bookings,
priced per person. Seat availability is checked by the booking call itself; LetsFG's API
doesn't expose seat counts.
