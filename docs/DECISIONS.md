# 🧭 Decisions

The record of **why** Wayvik is built the way it is: each library, pattern and tradeoff we chose, what
else we considered, and what it costs us.

> [!IMPORTANT]
> **Append-only.** Add new decisions at the bottom. Never edit or delete an old one, except to
> fill in its **🔗 Commit** once the task is committed. To reverse a decision, add a new one
> that names the decision it replaces (e.g. *"Replaces D-07"*).

---

## 📑 Contents

- [Legend](#-legend)
- [Map of decisions](#️-map-of-decisions)
- [Index](#-index)
- [Decisions](#-the-decisions)
  - 🧭 Process: [D-01](#d-01) · [D-02](#d-02) · [D-03](#d-03) · [D-14](#d-14)
  - ✈️ TBO flights: [D-04](#d-04) · [D-05](#d-05) · [D-06](#d-06) · [D-07](#d-07) · [D-08](#d-08) · [D-09](#d-09) · [D-10](#d-10) · [D-11](#d-11) · [D-12](#d-12) · [D-13](#d-13)
- [Adding a decision](#️-adding-a-decision)

---

## 🔖 Legend

| Icon | Meaning | | Icon | Field |
|:---:|---|---|:---:|---|
| 🧭 | Project process & docs | | ✅ | **Decision**: what we chose |
| ✈️ | TBO flights backend | | 🔀 | **Alternatives**: what else we considered |
| 🔒 | Safety: double-booking, money, secrets | | 💡 | **Why**: the reason it won |
| 💰 | Money & pricing | | ⚖️ | **Tradeoff**: what it costs us |
| ⏱️ | Timing, sessions, expiry | | 🔗 | **Commit**: short hash, or ⏳ `uncommitted` |

**Task ID** links each decision to its CHANGELOG line, its bug/feature file and its commit. It is a
bug/feature slug (`docs/bugs/`, `docs/features/`), otherwise `T-YYYYMMDD-NN`.

---

## 🗺️ Map of decisions

```mermaid
flowchart LR
    subgraph P["🧭 Project process"]
        D01["D-01 Docs + rules system"]
        D02["D-02 Task IDs everywhere"]
        D03["D-03 Track .claude/settings.json"]
        D14["D-14 Readable DECISIONS.md"]
        D01 --> D02 --> D03
        D02 --> D14
    end

    subgraph T["✈️ TBO flights"]
        direction TB
        D04["D-04 Wire names only in models.py"]
        D09["D-09 One TokenId per IST day"]
        D10["D-10 Stale TraceId → re-search"]
        D05["D-05 Sessions + atomic claims"]
        D07["D-07 PaymentSource / CompanyFunded"]
        D06["D-06 Never retry → reconcile"]
        D08["D-08 Paise, Decimal, split_fares"]
        D11["D-11 TBOSupplier adapter"]
        D12["D-12 Charges first, cut-offs"]
        D13["D-13 tbo-cert CLI"]
        D04 --> D09 --> D10 --> D05
        D05 --> D07 --> D06
        D08 --> D07
        D05 --> D12
        D05 --> D11
        D06 --> D13
    end
```

---

## 📋 Index

| ID | Area | Decision | Task | Date | 🔗 Commit |
|:---:|:---:|---|---|---|---|
| [D-01](#d-01) | 🧭 | Project docs + rules system | `T-20261211-01` | 2026-12-11 | ⏳ uncommitted |
| [D-02](#d-02) | 🧭 | Every task gets an ID | `T-20261211-02` | 2026-12-11 | ⏳ uncommitted |
| [D-03](#d-03) | 🧭🔒 | Track `.claude/settings.json` in git | `T-20261211-02` | 2026-12-11 | ⏳ uncommitted |
| [D-04](#d-04) | ✈️ | TBO package; wire names only in `models.py` | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-05](#d-05) | ✈️🔒 | Booking sessions with atomic claims | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-06](#d-06) | ✈️🔒 | Never retry Book/Ticket; reconcile instead | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-07](#d-07) | ✈️💰 | `PaymentSource` with `CompanyFunded` | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-08](#d-08) | ✈️💰 | Paise, Decimal parsing, `split_fares` rule | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-09](#d-09) | ✈️⏱️ | One TokenId per IST day, DB lease | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-10](#d-10) | ✈️⏱️ | Stale TraceId → re-search + re-match | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-11](#d-11) | ✈️ | `TBOSupplier` adapter + `TboFlightProvider` | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-12](#d-12) | ✈️💰 | Cancellation charges first; cut-offs | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-13](#d-13) | ✈️ | `tbo-cert` CLI on the real booking code | `tbo-flights` | 2026-12-11 | ⏳ uncommitted |
| [D-14](#d-14) | 🧭 | DECISIONS.md as readable cards | `T-20261211-03` | 2026-12-11 | ⏳ uncommitted |

---

## 📚 The decisions

<a id="d-01"></a>

### D-01 · 🧭 Project docs + rules system

> 📅 2026-12-11 · 🏷️ `T-20261211-01` · 🔗 ⏳ uncommitted

✅ **Decision:**
- CLAUDE.md imports `docs/ARCHITECTURE.md` and `docs/CONSTRAINTS.md`.
- New files: FLOW.md, DECISIONS.md, and the `bugs/` and `features/` templates.
- Deny rules go in `.claude/settings.json`.

| | |
|---|---|
| 🔀 **Alternatives** | Keep context only in README and per-session memory |
| 💡 **Why** | One place every session reads before changing code; memory is per-machine and not in git |
| ⚖️ **Tradeoff** | Docs must be kept up to date by hand on every change, or they drift |

---

<a id="d-02"></a>

### D-02 · 🧭 Every task gets an ID

> 📅 2026-12-11 · 🏷️ `T-20261211-02` · 🔗 ⏳ uncommitted

✅ **Decision:** every task gets an ID that links its DECISIONS entries, its CHANGELOG line, its
bug/feature file and its commit (`<task ID>: <summary>`).

```mermaid
flowchart LR
    ID(["🏷️ Task ID<br/>slug or T-YYYYMMDD-NN"])
    ID --> DEC["🧭 DECISIONS.md<br/>one card per decision"]
    ID --> CL["📜 CHANGELOG.md<br/>one line per task"]
    ID --> FB["📄 docs/features|bugs/&lt;slug&gt;.md"]
    ID --> C1["📦 commit<br/>&lt;task ID&gt;: summary"]
    C1 -- "short hash" --> C2["📦 commit<br/>&lt;task ID&gt;: record commit hash"]
    C2 -. "fills 🔗 Commit" .-> DEC
    C2 -. fills .-> CL
    C2 -. fills .-> FB
```

| | |
|---|---|
| 🔀 **Alternatives** | Rely on git log alone; ticket IDs from an external tracker |
| 💡 **Why** | Traceable from the docs without a tracker; `git log` greps by task ID |
| ⚖️ **Tradeoff** | A commit can't contain its own hash, so the hash goes in a second small commit (`<task ID>: record commit hash`) |

---

<a id="d-03"></a>

### D-03 · 🧭🔒 Track `.claude/settings.json` in git

> 📅 2026-12-11 · 🏷️ `T-20261211-02` · 🔗 ⏳ uncommitted

✅ **Decision:** track `.claude/settings.json` in git (`.claude/*` + `!.claude/settings.json`). The
rest of `.claude/` stays ignored.

| | |
|---|---|
| 🔀 **Alternatives** | Keep all of `.claude/` ignored; move the deny rules elsewhere |
| 💡 **Why** | The deny rules protect secrets and data for everyone who clones the repo |
| ⚖️ **Tradeoff** | Changes to the shared settings now go through review, like code |

---

<a id="d-04"></a>

### D-04 · ✈️ TBO package; wire names only in `models.py`

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- TBO flights live in a package, `ops/supplier/tbo/`.
- Every TBO wire field name is only in `models.py`: pydantic models with aliases, each unconfirmed name marked `TBO-OPEN-QUESTION`.
- Test mocks are built from those models.

```mermaid
flowchart LR
    W["🌐 TBO JSON<br/>PascalCase wire names"] <--> M["📐 models.py<br/>the only file with wire names"]
    M <--> L["🐍 search · quote · pax · ssr · booking …<br/>neutral Python names"]
    M --> F["🧪 test mocks<br/>built from the models"]
```

| | |
|---|---|
| 🔀 **Alternatives** | One module like the LetsFG supplier; inline dicts in tests |
| 💡 **Why** | The docs are a 6-page summary, so names will change: there is one file to fix, and the mocks follow automatically |
| ⚖️ **Tradeoff** | More indirection: every new field needs a model edit first |

---

<a id="d-05"></a>

### D-05 · ✈️🔒 Booking sessions with atomic claims

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:** booking runs on `ops_flight_sessions` rows. Each row is created before any call and
has a unique idempotency key. Each step that calls TBO first claims the row with an atomic
conditional UPDATE, committed before Book/Ticket:
- QUOTED → HOLDING
- → PAYMENT_CAPTURED
- → TICKETING

```mermaid
stateDiagram-v2
    direction LR
    [*] --> SEARCHED: open (row first, unique key)
    SEARCHED --> QUOTED: FareQuote
    QUOTED --> HOLDING: 🔒 claim
    HOLDING --> HELD: Book
    QUOTED --> PAYMENT_CAPTURED: 🔒 claim (LCC direct)
    HELD --> PAYMENT_CAPTURED: 🔒 claim
    PAYMENT_CAPTURED --> TICKETING: 🔒 claim
    TICKETING --> TICKETED: Ticket ✅
    TICKETING --> PRICE_CHANGED: status 8
    TICKETING --> NEEDS_MANUAL_REVIEW: unclear after 30 min
    TICKETED --> [*]
```

> Only one worker can win a 🔒 claim: the UPDATE matches only if the row is still in the
> expected state. A second worker sees zero rows changed and stops.

| | |
|---|---|
| 🔀 **Alternatives** | In-process locks; DB row locks held across the HTTP call |
| 💡 **Why** | Works across processes and on SQLite/Postgres; a crash leaves a visible state for the sweeper |
| ⚖️ **Tradeoff** | Extra commits per booking; the claims must be kept in step with the state table |

---

<a id="d-06"></a>

### D-06 · ✈️🔒 Never retry Book/Ticket; reconcile instead

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- Book, Ticket, SendChangeRequest and TicketReIssue are **never retried**.
- After a timeout, a network error or an unclear status: call GetBookingDetails every 12 s, by BookingId, else by TraceId.
- If it is still unclear after 30 min: NEEDS_MANUAL_REVIEW + a Slack alert.
- The `tbo_reconcile` job (every minute) settles sessions whose worker died.

```mermaid
flowchart TD
    T["📤 Ticket sent once"] --> R{"Answer?"}
    R -- "status 1" --> OK["✅ TICKETED"]
    R -- "status 8" --> PC["💰 PRICE_CHANGED<br/>ask the user"]
    R -- "timeout · network · unclear" --> P["🔍 GetBookingDetails<br/>every 12 s"]
    P --> Q{"What does TBO say?"}
    Q -- "ticketed" --> OK
    Q -- "held" --> H["📌 HELD"]
    Q -- "not found (definitive)" --> F["❌ FAILED"]
    Q -- "under process" --> W{"30 min passed?"}
    W -- no --> P
    W -- yes --> MR["🚨 NEEDS_MANUAL_REVIEW<br/>Slack: 'Do NOT rebook'"]
    J["⏰ tbo_reconcile job<br/>every minute"] -. "picks up dead workers" .-> P
```

| | |
|---|---|
| 🔀 **Alternatives** | Retry with idempotency on TBO's side (TBO documents none) |
| 💡 **Why** | Never double-book or lose money on a timeout |
| ⚖️ **Tradeoff** | Some bookings need a human in ops; the give-up window is a guess (configurable) |

---

<a id="d-07"></a>

### D-07 · ✈️💰 `PaymentSource` with `CompanyFunded`

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:** a `PaymentSource` protocol with one implementation, `CompanyFunded`: an auto-approve
hook, and the agency balance must cover fare + SSR. The balance is checked at capture **and again
right before Ticket**.

```mermaid
sequenceDiagram
    autonumber
    participant B as 🎫 BookingService
    participant P as 💳 CompanyFunded
    participant TBO as ✈️ TBO
    participant O as 🚨 Ops (Slack)
    B->>P: capture(amount)
    P->>P: authorise (hook: policy / approval)
    P->>TBO: GetAgencyBalance
    TBO-->>P: balance
    P-->>B: captured ✅
    Note over B: 🔒 claim → PAYMENT_CAPTURED
    B->>TBO: GetAgencyBalance (again)
    alt balance < fare + SSR
        B->>O: manual review: wallet too low
        Note over B,TBO: ⛔ no Ticket call
    else enough
        Note over B: 🔒 claim → TICKETING
        B->>TBO: Ticket (once)
    end
```

| | |
|---|---|
| 🔀 **Alternatives** | A gateway now; check the balance once |
| 💡 **Why** | The owner's payment order; the wallet can drop between capture and Ticket |
| ⚖️ **Tradeoff** | Two GetAgencyBalance calls per ticket |

---

<a id="d-08"></a>

### D-08 · ✈️💰 Paise, Decimal parsing, `split_fares` rule

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- Money is held in **paise** internally.
- TBO amounts are parsed as `Decimal` (`parse_float=Decimal`).
- `split_fares`: per pax = total ÷ n, rounded to 2 dp ROUND_HALF_UP; the remainder goes on the first pax of that type.
- Quote snapshots store Decimals as strings.

**Worked example:** ₹100.00 of tax across 3 adults

| Pax | Calculation | Share |
|---|---|---:|
| ADT 2 | 100.00 ÷ 3 = 33.333… → **33.33** | ₹33.33 |
| ADT 3 | same | ₹33.33 |
| ADT 1 (first) | 100.00 − 33.33 × 2 | **₹33.34** |
| | **Sum = FareQuote total** ✅ | ₹100.00 |

| | |
|---|---|
| 🔀 **Alternatives** | Floats; spreading the remainder |
| 💡 **Why** | Totals match FareQuote exactly and deterministically (the owner's rule; Q13) |
| ⚖️ **Tradeoff** | The first passenger may carry a paisa more |

---

<a id="d-09"></a>

### D-09 · ✈️⏱️ One TokenId per IST day, shared through a DB lease

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- One TokenId per IST day, shared through `ops_tbo_tokens`. A DB lease makes sure only one process authenticates.
- On ErrorCode 6: invalidate the token, re-authenticate once and retry once.

```mermaid
sequenceDiagram
    participant A as ⚙️ Process A
    participant DB as 🗄️ ops_tbo_tokens
    participant B as ⚙️ Process B
    participant TBO as ✈️ TBO
    A->>DB: insert today's row (pending, lease 90 s)
    B->>DB: insert today's row
    DB-->>B: ⛔ already exists, so wait
    A->>TBO: Authenticate
    TBO-->>A: TokenId
    A->>DB: status = ok
    B->>DB: read the token ✅
    Note over A,TBO: ErrorCode 6 → invalidate → re-auth once → retry once
```

| | |
|---|---|
| 🔀 **Alternatives** | Authenticate per process or on start-up |
| 💡 **Why** | TBO expects one token a day, and several processes share the DB |
| ⚖️ **Tradeoff** | A wait of up to 90 s if the lease holder dies mid-auth |

---

<a id="d-10"></a>

### D-10 · ✈️⏱️ Stale TraceId → re-search + re-match

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- A TraceId older than 12 min → re-search, then re-match the flight by its signature: carrier, normalised flight number, origin, destination, and local departure to the minute.
- This is channel-agnostic, in `research.py`.
- A held PNR is ticketed with its original TraceId (Q19).

```mermaid
flowchart LR
    S["⏱️ TraceId age"] --> A{"> 12 min?"}
    A -- no --> U["Use it as is"]
    A -- yes --> RS["🔄 Re-search"] --> RM{"Same flight?<br/>carrier · flight no ·<br/>route · departure"}
    RM -- "same price" --> U2["✅ Continue with the new index"]
    RM -- "price changed" --> ASK["💰 Ask the user"]
    RM -- "gone" --> NF["❌ not_found:<br/>pick another flight"]
```

| | |
|---|---|
| 🔀 **Alternatives** | Fail and ask the user to search again |
| 💡 **Why** | Keeps long conversations bookable without asking again, on Slack, web, and WhatsApp later |
| ⚖️ **Tradeoff** | A re-match can pick a different fare family on the same flight; a price change still needs the user's OK |

---

<a id="d-11"></a>

### D-11 · ✈️ `TBOSupplier` adapter + `TboFlightProvider`

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- Keep the `Supplier` protocol through `TBOSupplier`: the provider is built on first use, it books or holds one adult, and it refuses domestic returns and cancellation.
- Add `TboFlightProvider` for the full multi-step flow.

```mermaid
flowchart LR
    OLD["💬 Existing callers<br/>chat · web · planner · watchdog · group"] --> SUP["🔌 TBOSupplier<br/>(Supplier protocol)"]
    NEW["🧪 tbo-cert · future channels"] --> FP["🧩 TboFlightProvider<br/>(multi-step flow)"]
    SUP --> FP
    FP --> BS["🎫 BookingService · PostBooking"]
```

| | |
|---|---|
| 🔀 **Alternatives** | Rewrite every caller onto FlightProvider now |
| 💡 **Why** | Existing callers keep working with `SUPPLIER=tbo`; the full flow is opt-in |
| ⚖️ **Tradeoff** | Two ways in until the channels move to FlightProvider |

---

<a id="d-12"></a>

### D-12 · ✈️💰 Cancellation charges first; cut-offs

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:** for cancellation and reissue:
- The charges are always shown, and the user confirms the **exact amount** before SendChangeRequest.
- Cut-offs are **2 h** (domestic) / **4 h** (international) before the airline's cut-off. They are configurable; the airline cut-off itself is unknown (Q10).
- The list of LCCs that can be cancelled online is configurable.
- Partial, medical, checked-in and split-PNR cases go to manual review.

```mermaid
flowchart TD
    C["🧾 Cancel request"] --> CO{"⏱️ Before the cut-off?"}
    CO -- no --> TL["⛔ Too late:<br/>call the airline or ops"]
    CO -- yes --> EL{"Online?<br/>GDS · NDC · LCC on the list,<br/>not partial/medical/checked-in/split"}
    EL -- no --> MR["🚨 Manual review + Slack"]
    EL -- yes --> CH["💰 GetCancellationCharges<br/>show to the user"]
    CH --> OK{"User confirms<br/>this exact charge?"}
    OK -- no --> X["Nothing sent"]
    OK -- yes --> SCR["📤 SendChangeRequest (never retried)"]
    SCR --> ST["🔍 GetChangeRequestStatus → refund → CANCELLED"]
```

| | |
|---|---|
| 🔀 **Alternatives** | Cancel straight away |
| 💡 **Why** | Users never pay a charge they haven't seen; TBO supports only some cases online |
| ⚖️ **Tradeoff** | More steps for the user |

---

<a id="d-13"></a>

### D-13 · ✈️ `tbo-cert` CLI on the real booking code

> 📅 2026-12-11 · 🏷️ `tbo-flights` · 🔗 ⏳ uncommitted

✅ **Decision:**
- `python -m traveldesk.ops.supplier.tbo.cert` drives the real BookingService with a fixture of 2 adults + 1 child + 1 infant.
- It exports each case's JSON through an ApiLog observer, masking only Password/TokenId: the passenger blocks are fixture data that TBO must review.
- It runs on staging only, and exits with code 2 when credentials are missing.

```mermaid
flowchart LR
    PF{"🛂 Preflight<br/>staging? credentials?"} -- no --> E2["exit 2 + a clear message"]
    PF -- yes --> RUN["▶️ CertRunner<br/>sample + cases 1–5 (+ 6–9)"]
    RUN --> BS["🎫 Same BookingService<br/>as production"]
    BS --> OBS["👀 ApiLog observer"]
    OBS --> OUT["📁 tbo_cert/&lt;run&gt;/case_N/<br/>NN_Method.request/response.json<br/>summary.json · summary.md"]
```

| | |
|---|---|
| 🔀 **Alternatives** | A separate script with its own HTTP calls; fully redacted exports |
| 💡 **Why** | Certifies the same code that ships; TBO needs to see the passenger payloads |
| ⚖️ **Tradeoff** | The output folder `tbo_cert/` is not git-ignored yet |

---

<a id="d-14"></a>

### D-14 · 🧭 DECISIONS.md as readable cards

> 📅 2026-12-11 · 🏷️ `T-20261211-03` · 🔗 ⏳ uncommitted

✅ **Decision:**
- DECISIONS.md moves from one pipe-separated line per decision to numbered cards (D-NN), with an index, a legend, and diagrams where they explain the decision.
- D-01 to D-13 were moved over with every field and its meaning kept. The old one-line file was replaced at the owner's request.
- Append-only still applies, in the new format.

| | |
|---|---|
| 🔀 **Alternatives** | Keep the one-line format; add a separate summary page next to it |
| 💡 **Why** | The one-line format was hard to read; stable D-NN ids make decisions easy to cite and reverse |
| ⚖️ **Tradeoff** | Each entry takes longer to write, and `grep` by task ID now matches the card header rather than one line |

---

## ✍️ Adding a decision

Copy this card to the **bottom** of [The decisions](#-the-decisions), take the next free `D-NN`, add
a row to the [Index](#-index), and add the ID to the [Map](#️-map-of-decisions) if it connects to
other decisions. Add a diagram only when it explains the decision better than words.

```markdown
<a id="d-NN"></a>

### D-NN · <area icon> <short title>

> 📅 YYYY-MM-DD · 🏷️ `<task ID>` · 🔗 ⏳ uncommitted

✅ **Decision:** <what we chose>

| | |
|---|---|
| 🔀 **Alternatives** | <what else we considered> |
| 💡 **Why** | <why this won> |
| ⚖️ **Tradeoff** | <what it costs us> |
```

Once the task is committed, replace `⏳ uncommitted` with the short hash in the card **and** in
the Index row (rule 7 in CLAUDE.md).
