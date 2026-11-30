# TravelDesk: Project Report

> **Who this is for:** the video team (it's the only source for a 60–120 second explainer) and managers (it's the project overview).
> **Sources:** everything here comes from the code in this repo, **`traveldesk-bot`** (Slack bot, AI agent, booking, ops backend), and the sibling web app, **`traveldeskbot-UI`** (React dashboard, booking page, GST page). Each feature is labelled **Live**, **In progress** or **Planned**, based on what the code actually does today.
> **Report date:** 25 November 2026

---

## 1. Project Snapshot

| | |
|---|---|
| **Name** | TravelDesk (the web UI calls it "Travel Desk") |
| **Tagline** | Business flights, booked from Slack. |
| **Elevator pitch** | Employees book a work flight by typing one plain-English line in Slack, such as `/traveldesk Delhi to Mumbai Tuesday morning`. TravelDesk searches live fares, and Claude (the AI) picks the flight that fits the company's travel rule and price cap. The employee confirms with one click, and the ticket (PNR) arrives in their Slack DM. Behind the scenes, travel admins get group booking, a bookings dashboard, a daily "money leakage" check and GST reporting. |
| **Current status** | **MVP / internal pilot, not yet issuing live tickets.** The Slack flow, web booking page, dashboard, group booking, ops ledger, watchdog, digest and GST reporting are all built. **534 automated tests pass** (`pytest`, run on the report date, no network). Everything runs on a single Mac mini under `launchd`. **The local database has no ticketed booking (no PNR) yet.** Requests so far ended as dry runs, cancellations, "no match" or "needs info". The live LetsFG book → pay → PNR round trip is still listed as unverified. *TBD: confirm with the team whether any live ticket has been issued anywhere else.* |
| **Report date** | 25 November 2026 |

---

## 2. The Problem

**Story opener for the video:**

> Monday, 6 p.m. Priya learns she has to be in Mumbai on Wednesday morning.
> She messages the office admin: *"Can you book me a flight?"* An hour later she gets three screenshots from three websites. She picks one. By the time the admin goes to book it, the fare has jumped ₹1,800. More messages, then a new option. Someone needs her passport number, so it gets pasted into chat. The ticket finally turns up as an email attachment, buried in her inbox.
> **One flight. Two people. Twenty messages. Half a day.** And at month-end, finance still can't match the invoice to the booking.

**What hurts, for small teams and SMEs:**

- **Manual searching.** Someone compares airline and travel sites by hand.
- **Back-and-forth.** Dates, times, budget and "is this OK?" bounce around chat and email.
- **Prices move.** The fare you saw is gone by the time someone books it.
- **Scattered tickets, exposed data.** PNRs sit in inboxes, and passport numbers get pasted into chat.
- **Finance blind spots.** Money gets charged with no ticket, payment links go unpaid, invoices are missing or carry the wrong GSTIN, and GST input credit is lost.
- **No travel desk.** SMEs are too small for a corporate travel agency and too busy to do the job well themselves.

---

## 3. The Solution

TravelDesk is **a company travel desk that lives inside Slack.**

1. **Ask in plain English.** Type `/traveldesk BLR to DEL 28 Nov after 6pm`, or just DM the bot.
2. **AI finds and picks.** TravelDesk searches real, live fares. Claude reads the request and picks the one flight that best fits the company's booking rule (by default the cheapest nonstop economy flight in your time window) and the price cap.
3. **One click to confirm.** A card appears in your Slack DM with the flight, the price, and the baggage and change/refund rules, plus **Confirm & book** and **Cancel** buttons. Nothing is booked without that click.
4. **Ticket in your DM.** TravelDesk books the flight, then keeps checking until the ticket is issued: *"🎫 Ticket issued! PNR: …"*.
5. **Ops on autopilot.** Every booking is written to a ledger. A daily digest flags money at risk, a watchdog warns about schedule changes, and GST is worked out for each booking.

Prefer a browser? The **Book a trip** web page runs the same search, shows ranked options, and lets you confirm on the page or send the pick to Slack.

---

## 4. Target Users & Use Cases

| User | What they need | What TravelDesk gives them |
|---|---|---|
| **Employees / travellers** | A flight with no fuss | One Slack message → one click → PNR in their DM |
| **Travel admins / office managers** | Book for others and fix exceptions | Group booking by @mention, a bookings dashboard, manual-booking hand-offs, payment-approver role |
| **Finance / founders at SMEs** | Spend control, clean books, GST credit | Company booking rule and price cap, a ledger, a daily leakage digest, GST dashboard and CSV export |

**Concrete scenarios** (all built in code; the live ticket step is still unverified, see section 1):

1. **Quick domestic trip.** An employee types `/traveldesk Delhi to Mumbai Tuesday morning`. A confirm card arrives in their DM showing the picked flight and price. They click **Confirm & book**, and the PNR is posted when the airline issues it.
2. **Missing details, handled privately.** For an international trip, LetsFG may need passport details. Slack opens a private form, and the details are stored encrypted for next time. If the traveller has no passport, TravelDesk offers other flights on the same route within ± 3 hours, or hands the request to a travel admin.
3. **Team offsite.** A travel admin types `/traveldesk DEL to Dubai 12 Dec morning for @asha @ravi @meera`. TravelDesk checks each profile and passport, then shows one card: *"2 ready / 1 needs action"*. One **Book 2 travellers · ₹…** button books each person separately, so one sold-out seat doesn't block the others.
4. **Card declined.** TravelDesk sends a secure **Pay now** link to the traveller or a named payment approver, and tracks it until it's paid or expires. Nothing is charged until it's paid.
5. **Month-end GST.** A finance admin types `/traveldesk gst Nov` and gets the month's GST summary with a link to the `/gst` web page and a GSTR-2B-style CSV export.

---

## 5. Feature Overview

Paths are in this repo unless marked `ui:` (the sibling `traveldeskbot-UI` repo).

| Feature | What it does | User benefit | Status | Where in code |
|---|---|---|---|---|
| **Slack slash command `/traveldesk`** | Takes a free-text trip request. `help` shows examples. | Book without leaving Slack | **Live** | `src/traveldesk/slack/app.py` (`traveldesk`, `start_request`) |
| **DM the bot** | Any DM is handled like `/traveldesk <text>`. Replying in the thread after a "need info" or "no match" result refines the search. | Natural conversation, no syntax to learn | **Live** | `slack/app.py` (`on_message`) |
| **AI agent (Claude)** | Extracts the route, airports and dates, then picks one offer by `BOOKING_RULE` and `MAX_PRICE`. Routes each task to Haiku (fast, cheap) or Sonnet (reasoning), and retries on Sonnet if the airport codes look wrong. | Smart picks at low AI cost | **Live** | `src/traveldesk/agents/claude_agent.py` |
| **AI cost tracking** | Records model, tokens and estimated USD cost for every Claude call. The dashboard shows cost per booking. | Transparent AI spend | **Live** | `storage/db.py` (`ai_usage`), `ui: server/api.ts` |
| **Flight search** | Live fares from the LetsFG Developer REST API (`/flights/search`) | Real prices across many airlines | **Live** | `src/traveldesk/clients/letsfg_rest.py` |
| **Company booking rule and price cap** | A plain-language rule plus an optional hard cap per person | Policy is applied automatically | **Live** | `config.py`, `.env.example` (`BOOKING_RULE`, `MAX_PRICE`) |
| **Self-confirmation card** | A Block Kit card with flight, price, fare rules and Confirm / Cancel. Only the requester can click, and an atomic DB claim ignores duplicate clicks. | Nothing is booked without consent; no double bookings | **Live** | `slack/app.py` (`_confirm_blocks`, `_handle_decision`), `storage/db.py` (`claim_decision`) |
| **Deterministic booking** | Python, not the AI, calls `/flights/book` with an idempotency key, using the validated traveller profile | AI never touches money | **Live in code; live round trip not yet verified** | `src/traveldesk/booking/letsfg_booking.py` |
| **Ticket delivery** | Polls booking status every `POLL_SECONDS` until a PNR arrives, then posts it. Handles failed, expired, cancelled and timeout states. Resumes in-flight bookings after a restart. | The ticket comes to you in Slack | **Live in code; no real PNR yet** | `slack/app.py` (`watch_booking`, `_resume_unfinished_bookings`) |
| **Passenger details and passport checks** | Private Slack form for missing fields. Name, gender, ISO country and passport validity (6+ months after the last flight) are checked. Domestic and international trips are detected. | Fewer airline rejections | **Live** | `booking/traveller_profile.py`, `booking/flight_scope.py`, `booking/countries.py` |
| **Encrypted personal data** | Passport and date of birth are encrypted at rest (Fernet). Sensitive fields are never sent to the AI. | Privacy by design | **Live** | `storage/secure_store.py`, `traveller_profile.public_view` |
| **No-passport alternatives and manual hand-off** | Offers other flights within ± `ALT_WINDOW_HOURS`; otherwise alerts the travel admins | No dead ends | **Live** | `slack/app.py` (`find_alternatives`, `request_manual_booking`) |
| **Re-price and re-approve** | If a fare expired or changed before booking, re-checks the same flight and asks the traveller to approve the new price | No surprise charges | **Live** | `slack/app.py` (`reprice_and_reconfirm`) |
| **Pay-by-link fallback** | If the card is declined or none is saved, sends a secure pay link to the traveller or `PAYMENT_APPROVER_SLACK_IDS`, tracks its expiry and reminds | Bookings don't stall on payment | **Live** | `slack/app.py` (`_start_payment_link`, `watch_payment`), `clients/letsfg_rest.py` |
| **Safety switches** | `DRY_RUN` (search and pick only), near-duplicate request blocking, idempotent writes | Safe to test and pilot | **Live** | `config.py`, `storage/db.py` |
| **Group booking** | Admin books for @mentioned colleagues. Per-traveller checks, one confirm, a separate booking per person, **Fix & retry** for each exception | Team trips in one message | **Live** | `src/traveldesk/ops/group.py` |
| **Price-rise approval (group)** | A fare rise within `PRICE_TOLERANCE_PCT` books automatically. A bigger rise shows "₹25,000 → ₹27,500 (+10%)" with a **Book at ₹27,500** button. Nothing is booked at a price that isn't on the card. | Admin stays in control of spend | **Live** | `ops/group.py` |
| **Web: Book a trip (`/book`)** | Plain-English search; server picks tagged *Best value / Cheapest / Fastest / Most flexible*; views *Best picks / Cheapest / Fastest / Nonstop only*; 15-minute price-freshness timer; confirm on the page or send to Slack | A browser alternative to Slack | **Live** (local server only) | `src/traveldesk/web/*`; `ui: src/pages/Book.tsx`, `src/pages/book/*` |
| **Web: Bookings dashboard (`/`)** | KPIs, filters, search, a booking drawer with AI usage, Cancel, pay link | One view of every request | **Live** (local server only) | `ui: src/pages/Dashboard.tsx`, `ui: server/api.ts` |
| **Web: GST overview (`/gst`)** | GST by month or financial year, CGST/SGST vs IGST, ITC status, mismatch flags, CSV export | GST credit isn't lost | **Live**. Shows **sample data** until real GST rows exist. | `ops/gst.py`, `ops/gst_report.py`; `ui: src/pages/Gst.tsx` |
| **Slack `gst` command** | `/traveldesk gst [Nov / 2026-11 / FY2026-27]` → summary plus dashboard link (travel admins only) | Tax status on demand | **Live** | `slack/app.py`, `ops/gst_report.py` |
| **Ops ledger** | Request → booking → debit written in one transaction. Idempotent keys; money in integer paise. | Audit-grade records | **Live** | `ops/records.py`, `ops/models.py`, `migrations/` |
| **End-of-day leakage digest** | Daily Slack post (19:00 IST) listing charged-but-no-ticket, unpaid pay links, missing invoices, refunds pending, and GST mismatches, each with **Mark resolved** / **Open booking** | Lost money is caught every day | **Live** | `ops/digest.py`, `ops/scheduler.py` |
| **Schedule-drift watchdog** | Every 3 h, re-checks upcoming flights. If a flight moved 20+ minutes, DMs the traveller and alerts ops. | Travellers hear about changes first | **Live** | `ops/watchdog.py` |
| **Fare-drop alert (ticketed, refundable)** | Alerts ops when the fare drops ₹500 or more | Spot savings | **Live** (alert only) | `ops/watchdog.py` |
| **Hold-then-watch (hold a fare, switch if cheaper)** | Hold a fare; if the price drops, re-quote automatically at the lower fare | Automatic savings before paying | **In progress.** The watchdog logic is built and tested, but LetsFG can't hold fares and the TBO supplier that can is a stub. | `ops/watchdog.py`, `ops/supplier/tbo.py` |
| **TBO supplier** | A second supplier: held PNRs, cancellation and refunds, wallet balance, automatic invoices and GSTIN | Holds, refunds, automatic GST | **In progress** (interface stub; every method raises `NotImplementedError`) | `ops/supplier/tbo.py` |
| **Invoice attach and ITC tracking** | Command-line tool to attach supplier invoices and mark ITC as claimed | Clean GST books | **Live** (CLI only) | `ops/invoices.py` |
| **Hotel booking** | Not built. Hotel exists only as a GST category for invoices. | — | **Planned** | `ops/gst.py` (GST category only) |
| **Traveller preferences** (seat, meal, airline) | Not stored. There's no profile page; admins edit `travellers.json`. | — | **Planned** | `ui: src/pages/book/SideCards.tsx` (comment) |
| **Manager approval chain** | Not built. The traveller approves their own booking; admins approve group price rises and pay links. | — | **Planned / deferred** | — |

---

## 6. End-to-End Workflow

### User journey (single traveller, Slack)

1. **Request.** The employee types `/traveldesk Delhi to Mumbai Tuesday morning` (or DMs the bot).
2. **Checks.** TravelDesk confirms the employee has a traveller profile and blocks near-duplicate requests already in progress.
3. **Understand.** Claude (Haiku) extracts the origin, destination, dates and passenger count. If an airport code looks wrong, it retries on Sonnet.
4. **Search.** Python searches live fares on LetsFG.
5. **Pick.** Claude picks one offer using the company booking rule and price cap. If details are missing or nothing matches, it says so in the thread and the employee can reply to refine.
6. **Confirm.** A card arrives in the employee's DM with **Confirm & book** / **Cancel**.
7. **Details (if needed).** A private Slack form collects missing passenger or passport data. With no passport, TravelDesk offers alternative flights or hands off to an admin.
8. **Book.** Python (never the AI) books through LetsFG. If the card is declined, a **Pay now** link goes to the traveller or approver.
9. **Track.** TravelDesk polls the booking status and posts each change in Slack.
10. **Ticket.** *"🎫 Ticket issued! PNR: ABC123"* in Slack. The booking goes into the ledger with a GST estimate.
11. **Aftercare.** The watchdog flags schedule changes, and the daily digest flags anything unpaid, unticketed or missing an invoice.

### Flowchart

```mermaid
flowchart TD
    A[Employee types /traveldesk or DMs the bot] --> B{Traveller profile OK and no duplicate?}
    B -- No --> B1[Ask admin to add or fix profile, or wait for the open request]
    B -- Yes --> C[Claude extracts route and dates]
    C --> D[Search live fares on LetsFG]
    D --> E{Claude picks by booking rule and price cap}
    E -- Need info or no match --> E1[Explain in thread; employee replies] --> C
    E -- Picked --> F[Confirm card in employee's Slack DM]
    F -- Cancel --> X[Request cancelled, nothing booked]
    F -- Confirm and book --> G{Passenger details complete?}
    G -- No --> G1[Private Slack form: passenger or passport details]
    G1 -- No passport --> G2[Offer alternative flights or hand off to admin]
    G1 -- Provided --> H
    G -- Yes --> H[Python books via LetsFG]
    H --> I{Payment}
    I -- Card charged --> J[Poll booking status]
    I -- Card declined --> I1[Send Pay now link to traveller or approver] --> J
    J --> K{Ticketed with PNR?}
    K -- Yes --> L[PNR posted in Slack; ledger debit and GST estimate]
    K -- Failed, expired or timed out --> M[Explain in Slack; flagged in daily digest]
    L --> N[Watchdog: schedule-drift and fare-drop alerts]
```

### Systems sequence

```mermaid
sequenceDiagram
    actor U as Employee
    participant S as Slack
    participant B as TravelDesk bot (Python)
    participant C as Claude (Haiku / Sonnet)
    participant L as LetsFG REST API
    participant D as SQLite (bookings + ops ledger)

    U->>S: /traveldesk Delhi to Mumbai Tuesday morning
    S->>B: Slash command (Socket Mode)
    B->>D: Duplicate check, create request row
    B->>C: Extract route and dates (Haiku)
    C-->>B: DEL → BOM, date, passengers
    B->>L: POST /flights/search
    L-->>B: Offers
    B->>C: Pick one by booking rule (Sonnet)
    C-->>B: Chosen offer id + summary (JSON)
    B->>S: Confirm card to employee's DM
    U->>S: Clicks "Confirm & book"
    S->>B: Button action
    B->>D: Atomic claim (stops double clicks)
    B->>L: POST /flights/book (deterministic Python, idempotency key)
    L-->>B: Accepted, or pay link
    loop Every POLL_SECONDS
        B->>L: GET /flights/bookings/{id}
    end
    L-->>B: Completed + PNR
    B->>D: Ledger debit + GST estimate
    B->>S: "Ticket issued! PNR: ABC123"
    S-->>U: Ticket in DM
```

---

## 7. Architecture & Tech Stack

### Components

| Component | What it is | Tech |
|---|---|---|
| **Slack bot** | Slash command, DMs, buttons, modals, polling | Python 3.12, Slack Bolt in Socket Mode (no public URL needed) — `python -m traveldesk` |
| **AI agent** | Request understanding and flight picking | Anthropic Claude via the `anthropic` SDK: Haiku for routine tasks, Sonnet for picking and harder requests |
| **Supplier client** | Search, book, status, pay links | LetsFG Developer REST API via `httpx` |
| **Web booking service** | JSON API behind `/book` (`/api/book/...`) | Python standard-library HTTP server, binds to `127.0.0.1:8787` — `python -m traveldesk.web` |
| **Ops layer** | Ledger, watchdog, digest, group polling, GST | SQLAlchemy 2, Alembic, pydantic-settings, APScheduler — `python -m traveldesk.ops.scheduler` |
| **Database** | `bookings`, `ai_usage`, and `ops_*` ledger tables | SQLite (WAL). Code is ready for Postgres via `OPS_DATABASE_URL`. |
| **Secure store** | Passport and DOB at rest | `cryptography` (Fernet), key in `TRAVELDESK_DATA_KEY` |
| **Web app** (sibling repo) | Book a trip, Bookings dashboard, GST overview | React 18, TypeScript, React Router, Vite 5; the dashboard API reads the bot's SQLite through Node's `node:sqlite` |
| **Hosting** | Always-on bot and scheduler | macOS `launchd` on a Mac mini (`deploy/launchd/*.plist`). The web app runs on Vite's dev/preview server. *Production web hosting: TBD — confirm with team.* |

### Data flow (plain language)

A request from Slack or the web page reaches the Python bot. Claude works out what the request means and picks a flight from LetsFG's live results. After the employee confirms, the bot itself (not the AI) books through LetsFG and polls until the ticket is issued. Everything is saved in one SQLite database, which the React dashboard reads. A separate scheduler process runs the watchdog, the daily digest and group-ticket polling.

### For technical viewers

- **The AI never touches money.** Claude returns a chosen offer as JSON. Search, booking and status checks are deterministic Python, and the passenger payload comes from the validated profile, never from a model.
- **Model routing:** Haiku handles classify, extract and lookup tasks; Sonnet handles picking and recovery. A Haiku classifier with regex fast-paths decides. Every call is logged with tokens and estimated cost.
- **Idempotency:** an atomic DB claim on Confirm, a per-row LetsFG idempotency key, ledger keys (`debit:{supplier}:{ref}`) and event dedupe keys. Restarts and retries don't double-book or double-debit.
- **Supplier abstraction:** one interface in `ops/supplier/base.py`. `SUPPLIER=letsfg` is live; `SUPPLIER=tbo` is a stub.
- **Money in integer paise; times stored in UTC** and shown in Asia/Kolkata.
- **Quality:** 534 pytest tests pass with no network calls. Suppliers are faked. Ruff lint and format run through pre-commit.

---

## 8. Key Differentiators / USPs

1. **No new app to learn.** It lives in Slack, where the team already works. One line replaces a dozen messages.
2. **AI that follows your policy.** Every pick applies the company's booking rule and price cap, so employees don't need to know them.
3. **You stay in control.** Nothing is booked without the traveller's click, and no price is charged unless it was shown on the card.
4. **Built for real-world mess.** Missing passports, declined cards, expired fares, sold-out seats and schedule changes each have a handled path, not a dead end.
5. **Finance-grade from day one.** A ledger entry for every booking, a daily leakage digest and GST/ITC tracking, which manual booking and most agents don't give an SME.
6. **Privacy by design.** Passport data is encrypted, and personal data never goes to the AI.

---

## 9. Benefits & Impact

> **Every figure below is an illustrative estimate, not a measured result.** No live tickets have been issued yet. *TBD: replace with pilot data.*

| Benefit | How TravelDesk delivers it | Illustrative estimate |
|---|---|---|
| **Time saved** | One message and one click replace manual searching and chat back-and-forth | *Estimate:* 30–60 min of coordination per trip down to a couple of minutes of employee time (the search itself takes about 2–3 min, per the bot's own message) |
| **Cost control** | Booking rule and price cap on every pick; price rises above tolerance need explicit approval | *Estimate:* fewer out-of-policy fares; savings TBD |
| **Fare-drop savings** | The watchdog flags drops of ₹500 or more on refundable tickets. Automatic re-quote of held fares arrives with TBO. | TBD (alert-only today) |
| **Fewer errors** | Passenger-data and passport-validity checks; duplicate-request and double-click protection | TBD |
| **No lost money** | Daily digest of charged-but-unticketed bookings, unpaid links and missing invoices | Leakage caught within one working day (by design) |
| **GST credit protected** | Per-booking GST estimate, GSTIN validation, ITC status, CSV export | TBD |
| **Convenience** | Ticket, status and schedule changes all arrive in Slack | One place for every trip |

---

## 10. Video Production Kit

### Taglines

1. **"Type it. Tap it. Fly."**
2. **"Your company's travel desk, now in Slack."**
3. **"Business flights in one message."**

**Recommended headline:** **"Your company's travel desk, now in Slack."**

### Key messages (in order of importance)

1. Book a work flight by typing one sentence in Slack.
2. AI picks the flight that fits your company's policy, and you confirm with one click.
3. Your ticket arrives straight in your Slack DM.
4. Admins book whole teams and see every request in one dashboard.
5. Finance gets clean records, a daily money-leak check and GST tracking automatically.

### Video structure (90 seconds)

| Time | Section | Purpose |
|---|---|---|
| 0:00–0:08 | **Hook** | "What if booking a work flight took one message?" |
| 0:08–0:22 | **Problem** | Priya's twenty-message, half-day flight |
| 0:22–0:32 | **Solution** | Introduce TravelDesk in Slack |
| 0:32–1:05 | **Demo walkthrough** | Slash command → AI pick → Confirm → PNR, then quick cuts to group booking, dashboard and GST |
| 1:05–1:20 | **Benefits** | Time, control, no lost money, GST |
| 1:20–1:30 | **Call to action** | Book a demo or start a pilot |

### Storyboard

| # | Scene | Duration | Visual / screen to show | Voiceover line | On-screen text |
|---|---|---|---|---|---|
| 1 | Hook | 0:00–0:08 (8s) | Empty Slack message box, cursor blinking | "What if booking a work flight took… one message?" | *One message.* |
| 2 | Problem | 0:08–0:22 (14s) | Fast cuts: a flood of chat bubbles, browser tabs, a fare jumping +₹1,800, an email attachment | "Right now it's screenshots, prices that jump, passport numbers in chat… and half a day gone." | *20 messages. Half a day.* |
| 3 | Solution | 0:22–0:32 (10s) | Headline over a Slack workspace | "Meet TravelDesk: your company's travel desk, right inside Slack." | **Your company's travel desk, now in Slack.** |
| 4 | Demo: ask | 0:32–0:40 (8s) | Typing `/traveldesk Delhi to Mumbai Tuesday morning`; reply "✈️ Searching flights…" | "Just type where you need to be." | `/traveldesk Delhi to Mumbai Tuesday morning` |
| 5 | Demo: AI pick | 0:40–0:50 (10s) | The "Confirm your booking" card: flight, traveller, price, fare rules, "Picked by" footer | "TravelDesk searches live fares, and AI picks the one that fits your company's policy." | *Live fares · Company rule applied* |
| 6 | Demo: confirm | 0:50–0:56 (6s) | Click **Confirm & book** → "Confirm booking?" dialog → "✅ Booking started" | "One click to approve. Nothing is booked without you." | *One click. You're in control.* |
| 7 | Demo: ticket | 0:56–1:02 (6s) | "🎫 Ticket issued! PNR: ABC123" in DM (mocked, see note below) | "And your ticket lands right here." | *PNR in your DM* |
| 8 | Demo: admin | 1:02–1:08 (6s) | Quick cuts: group card "2 ready / 1 needs action"; Bookings dashboard; GST overview | "Admins book whole teams, track every request and stay GST-ready." | *Teams · Dashboard · GST* |
| 9 | Benefits | 1:08–1:20 (12s) | Icon montage (clock, shield, rupee, receipt) over the #travel-ops daily digest | "Less back-and-forth, policy built in, and a daily check for money at risk." | *Save time · Stay in policy · Lose nothing* |
| 10 | CTA | 1:20–1:30 (10s) | Headline plus CTA | "TravelDesk. Type it, tap it, fly. Book your demo today." | **Book a demo** *(link TBD)* |

### Voiceover script (~200 words)

> What if booking a work flight took just one message?
>
> Right now it looks like this: screenshots from three websites, a fare that jumps before anyone books it, passport numbers pasted into chat, and a ticket lost somewhere in your inbox. Half a day, gone.
>
> Meet **TravelDesk**, your company's travel desk, right inside Slack.
>
> Just type where you need to be: *"Delhi to Mumbai, Tuesday morning."*
>
> TravelDesk searches live fares, and AI picks the flight that fits your company's travel policy, like the cheapest nonstop under your budget. You see the flight, the price and the refund rules in one card. One click to confirm. Nothing is booked without you.
>
> Then your ticket lands right in your Slack DM, PNR and all.
>
> Booking for the whole team? Admins just @mention everyone. TravelDesk checks each traveller, books them separately and flags anything that needs attention.
>
> Behind the scenes, every booking is recorded. A daily digest catches money charged without a ticket, and GST is tracked automatically, so finance never has to chase an invoice.
>
> Less back-and-forth. Policy built in. Nothing slips through the cracks.
>
> **TravelDesk. Type it. Tap it. Fly.** Book your demo today.

### Screens and UI moments to record

Record in a test Slack workspace with `DRY_RUN=true`. **Use sample travellers (for example "Asha Rao", "Ravi Menon") and blur or replace any real names, Slack IDs, PNRs and prices.**

| # | Where | Exact action / input | What to capture |
|---|---|---|---|
| 1 | Slack | `/traveldesk help` | Help message with example commands |
| 2 | Slack | `/traveldesk Delhi to Mumbai Tuesday morning` | "✈️ Searching flights… (2–3 minutes)", then the **Confirm your booking** card in DM |
| 3 | Slack DM | Message the bot: `BLR to DEL 28 Nov after 6pm` | Plain DMs work too |
| 4 | Slack | Click **Confirm & book** → dialog → **Confirm** | With `DRY_RUN=true` you get "🧪 Dry run — would book…". For the video, mock the "✅ Booking started" text. |
| 5 | Slack | Ticket message | "🎫 Ticket issued! PNR: …". **Not producible yet (no live tickets); mock it.** *TBD: use a real pilot booking if one happens before the shoot.* |
| 6 | Slack | `/traveldesk DEL to Dubai 12 Dec morning` | Passport-details form and the "I don't have a passport" path (shown when LetsFG asks for passport data) |
| 7 | Slack (admin) | `/traveldesk DEL to Dubai 12 Dec morning for @asha @ravi @meera` | Group card "N ready / M need action" and the **Book N travellers · ₹…** button. Turn on "Escape channels, users, and links" for the command first. |
| 8 | Slack (admin) | `/traveldesk gst Nov` | GST summary with the dashboard link |
| 9 | Slack `#travel-ops` | Run `python -m traveldesk.ops.scheduler --once digest` | Digest buckets with **Mark resolved** / **Open booking**, or "All clear" |
| 10 | Web `/book` | Type `Delhi to Mumbai, Sunday morning` in "Where do you need to be?" | Searching state → picks (Best value / Cheapest / Fastest / Most flexible); toggle **Best picks / Cheapest / Fastest / Nonstop only**; 15-minute freshness timer; progress steps |
| 11 | Web `/` | "Bookings" dashboard | KPI row, filter tabs, search box ("Search by ID, route or status"), a booking drawer with AI usage cost |
| 12 | Web `/gst` | "GST overview" | KPIs, CGST/SGST vs IGST, a mismatch row, CSV export (sample data until real GST rows exist) |

### Tone & style guidance

- **Audience:** SME founders, office and HR admins, finance leads, and employees who travel for work. India-first: rupees, GST, Indian airports, IST.
- **Mood:** confident and light, a little playful about "the old way", then calm and in control.
- **Pace:** quick cuts in the problem section. Let the Slack demo breathe so the click and the PNR land.
- **Music:** upbeat lo-fi or modern electronic, building at the reveal (scene 3) and softening at the CTA.
- **Brand cues from the code** (`ui: src/styles/global.css`, `ui: index.html`):
  - Primary blue `#2563EB`; ink `#0F172A`; page background `#EEF1F6` / `#F5F7FB`
  - Success green `#16A34A`; warning amber `#D97706`; alert rose `#E11D48`
  - Soft background blobs: blue `#B7CBFF`, peach `#FFD5BE`, mint `#C4EEDA`, behind frosted "liquid glass" cards
  - Fonts: **Inter Tight** (headlines), **Inter** (body), **JetBrains Mono** (codes and IDs)
  - Rounded cards (10–20 px radius), soft shadows, gentle rise and fade motion
- **Logo:** *TBD: none found in the code; confirm with team.*

### Call-to-action options

1. "Book a 15-minute demo." *(link TBD)*
2. "Start a pilot with your team." *(pilot terms TBD)*
3. "Add TravelDesk to your Slack." *(only once a public install path exists; TBD)*

---

## 11. Current Limitations & Roadmap

**Known gaps (from the code):**

- **No live ticket yet.** The real LetsFG book → pay → PNR round trip hasn't been verified, and the local DB has no PNRs. `DRY_RUN=true` is the default.
- **Flights only.** No hotels, trains or cabs. Hotel exists only as a GST invoice category.
- **No fare holds with LetsFG.** So "hold a fare, switch if it gets cheaper" can't run yet. Fare-drop watching only alerts ops, and only for refundable tickets.
- **TBO supplier is a stub.** That blocks holds and re-quotes, supplier-side cancellation and refunds, wallet balance checks, and automatic invoice/GSTIN capture.
- **No manager approval chain.** The traveller self-approves. Admin approval exists only for group price rises and as payment approver for pay links.
- **No traveller preferences** (seat, meal, airline loyalty) and no self-service profile page. Profiles live in `travellers.json`, edited by an admin. Missing passport details are collected in Slack.
- **One booking per request.** Single requests book one ticket for the requester; other people need the admin group flow.
- **Invoices attached by hand.** LetsFG emails invoices, so every LetsFG ticket shows in the digest until its invoice is attached.
- **Single company, single machine.** SQLite on a Mac mini, a web app on Vite's server, **no login on the web pages** (bound to localhost), no multi-tenant support.
- **International time zones.** Times at non-Indian airports are left empty rather than stored wrong.

**Roadmap (inferred from TODOs and config; dates TBD):**

| Next step | Evidence in code | Status |
|---|---|---|
| Verify a live LetsFG booking and payment end to end | README "Remaining blockers"; no PNRs in DB | In progress |
| Integrate TBO (holds, re-quote, refunds, wallet, automatic GST) | `TODO(TBO)` list in `ops/supplier/tbo.py` | In progress |
| Manager / policy approval flow | README: "no manager-approval workflow" | Planned |
| Hotels | GST category only; no booking code | Planned |
| Traveller preferences and profile page | Comment in `ui: SideCards.tsx` | Planned |
| Postgres and production hosting, web login | `OPS_DATABASE_URL` comment; "no login" note in `web/server.py` | Planned |
| Multi-tenant SME product (onboarding, auth, billing) | Not in code | Planned — *TBD, confirm with team* |

---

## 12. Glossary

| Term | Meaning |
|---|---|
| **PNR** | Passenger Name Record: the airline booking reference (e.g. `ABC123`) that shows you're ticketed. |
| **Fare hold** | Reserving a fare for a limited time without issuing the ticket, so the price is locked while you decide. |
| **Re-quote** | Re-pricing a held booking and re-holding it at a lower fare if one is available. |
| **Slash command** | A Slack shortcut starting with `/`, such as `/traveldesk`, that sends text to an app. |
| **Block Kit card** | Slack's interactive message format, with buttons and forms. |
| **Socket Mode** | A Slack connection over a secure WebSocket, so the bot needs no public web address. |
| **LLM agent** | Software that uses a large language model (here Claude) to understand requests and make decisions within set rules. |
| **Haiku / Sonnet** | Two Claude models: Haiku is faster and cheaper; Sonnet is stronger at reasoning. |
| **LetsFG** | The flight search and booking provider used today (REST API). |
| **TBO** | A B2B travel supplier (TBO Air API), planned as a second supplier. |
| **Booking rule** | The company's plain-English flight policy, e.g. "cheapest nonstop economy". |
| **DRY_RUN** | Test mode: search and pick, but never book. |
| **Idempotency key** | A unique tag on a booking request so that retries never create a second booking. |
| **Pay link** | A secure payment page sent when the card on file is declined or missing. |
| **Ledger / debit** | The financial record of money committed to a booking. |
| **Leakage digest** | The daily Slack summary of money at risk. |
| **GST / GSTIN** | India's Goods and Services Tax / a business's GST registration number. |
| **CGST + SGST / IGST** | The GST split for same-state supply / a single GST for inter-state supply. |
| **ITC** | Input Tax Credit: GST a business can claim back on eligible purchases. |
| **GSTR-2B** | India's auto-drafted monthly statement of input tax credit. |

---

## 13. Appendix

### Repository structure

```
traveldesk-bot/                       ← this repo: Python backend
├── src/traveldesk/
│   ├── __main__.py                   ← python -m traveldesk (starts the Slack bot)
│   ├── config.py                     ← reads .env and travellers.json
│   ├── slack/app.py                  ← /traveldesk, DMs, buttons, modals, polling, pay links
│   ├── agents/claude_agent.py        ← Claude routing, route extraction, picking, usage
│   ├── clients/letsfg_rest.py        ← LetsFG REST: search, book, status, pay links
│   ├── booking/                      ← deterministic booking, traveller profiles, passport checks, domestic detection
│   ├── web/                          ← JSON API for the /book page (python -m traveldesk.web)
│   ├── storage/                      ← SQLite bookings + ai_usage, encrypted secure store
│   └── ops/                          ← ledger, watchdog, digest, group booking, GST, invoices, scheduler, suppliers
├── migrations/                       ← Alembic (ops_* tables only)
├── deploy/launchd/                   ← always-on bot + scheduler on macOS
├── tests/                            ← pytest, no network (534 tests)
├── .env.example                      ← all settings (copy to .env)
└── travellers.example.json           ← Slack user → traveller profile

traveldeskbot-UI/                     ← sibling repo: web app (React + Vite)
├── vite.config.ts                    ← mounts dashboard API; proxies /api/book → python -m traveldesk.web
├── server/api.ts                     ← dashboard + GST API over the bot's SQLite DB
└── src/pages/                        ← Dashboard (/), Book (/book), Gst (/gst)
```

### Run locally (no secrets: fill in `.env` yourself)

**Backend (this repo), Python 3.12**

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.lock && pip install -e .
cp .env.example .env                         # Slack, Anthropic, LetsFG values; keep DRY_RUN=true
cp travellers.example.json travellers.json   # add your team
alembic upgrade head                         # create/upgrade ops_* tables

python -m traveldesk                         # Slack bot
python -m traveldesk.web                     # web booking service for /book (127.0.0.1:8787)
python -m traveldesk.ops.scheduler           # watchdog, digest, group polling
pytest                                       # tests (no network)
```

**Web app (`traveldeskbot-UI`), Node 22+ (uses built-in `node:sqlite`)**

```bash
npm install
npm run dev        # dashboard at /, booking at /book, GST at /gst
npm test           # Vitest
```

**Slack app setup (summary):** create the app → turn on Socket Mode (app-level token) → add the `/traveldesk` slash command (turn on "Escape channels, users, and links" for group booking) → turn on Interactivity → add bot scopes `commands`, `chat:write`, `im:write`, `users:read` → enable the App Home Messages tab → install to the workspace → for ops alerts, create `#travel-ops` and invite the bot.
