# Feature: TBO flights backend

- **Status:** built (against mocks; not run on TBO staging)
- **Started / finished:** 2026-12-11 / 2026-12-11
- **Task ID:** tbo-flights
- **Branch / commits:** feature/tbo-flights (off feature/supplier-callers), uncommitted

## Scope

The owner's build prompt "Build the Wayvik flights backend on the TBO Universal Air API". It replaces
the LetsFG flight path behind a provider interface. It must pass TBO certification the first time,
never double-book, and never lose money on a timeout.

**In:** TboClient + auth/config, search + validation, FareRule/FareUpsell/FareQuote, SSR, the
Book/Ticket job with reconciliation, post-booking (release, cancel, reissue, cut-offs, Air
Amendment flag) and the `tbo-cert` CLI.

**Out (later stages):**
- parser and profile/UI changes for children/infants
- moving the Slack and web booking onto FlightProvider
- a payment gateway source
- WhatsApp
- Air Amendment itself (Q5)

Source of truth: `docs/tbo/TBO_Flight_API_Analysis.pdf`. Gaps are in `docs/tbo/OPEN_QUESTIONS.md` (Q1–Q21).

## Decisions made with the owner

- **Plan approved:** module layout, migration 0011, the atomic UPDATE for Ticket, the `tbo_reconcile` job, keeping the Supplier interface via an adapter, the settings changes, the PDF rename, and branching off feature/supplier-callers.
- **Wire names:** only in `tbo/models.py`, each unconfirmed one marked TBO-OPEN-QUESTION. Mocks are built from the models.
- **Payment:** a `PaymentSource` interface with `CompanyFunded` (auto-approve hook, balance ≥ fare+SSR, short → manual review + Slack alert). Markup per org, default 0.
- **Passengers:** ADT/CHD/INF on one booking. The cert fixture is 2A+1C+1I.
- **Money:** paise internally, Decimal parsing, and the `split_fares` rounding rule (Q13).
- **GST:** company name/email/phone/address settings.
- **Re-search:** channel-agnostic.
- **No credentials:** mocks throughout; `tbo-cert` fails gracefully.

## Flow affected

- docs/FLOW.md §8 (rewritten) and §9 (two new jobs).
- **New modules:** `ops/supplier/flight_provider.py` and the `ops/supplier/tbo/` package (models, errors, config, store, auth, apilog, client, search, research, fares, quote, pax, payload, ssr, state, payment, reconcile, booking, post, provider, supplier, jobs, cert). This replaces the `tbo.py` stub.
- **Migration 0011:** `ops_flight_sessions`, `ops_flight_transitions`, `ops_tbo_tokens`, `ops_tbo_api_log`, `ops_tbo_sectors`.
- **Settings:** the `tbo_*` settings, `flight_markup`, and `company_*`.
- **Scheduler:** `tbo_reconcile`, `tbo_sectors`.

## What was tried

| Approach | Result |
|---|---|
| Non-atomic transition when capturing payment | Replaced by an atomic claim: two workers could both capture |
| Storing the quote's raw JSON with Decimals | JSON column failed; Decimals are now exact strings |
| Old stub tests expecting NotImplementedError | Now expect `not_configured` / SupplierUnsupported |

## What was built

See FLOW §8. Highlights:
- TokenId once per IST day.
- Stale-TraceId re-search + rematch.
- The three return shapes.
- FareQuote as the gate.
- Exact `split_fares`.
- Passenger rules (titles, ages, passports, PAN/guardian, NDC).
- SSR defaults.
- Atomic claims with a single Ticket call.
- Timeout → poll → reconcile → manual review.
- TicketStatus handling and the price-change flow.
- Payment order: capture → balance → Ticket.
- Holds and auto-release.
- Cancellation with charges first.
- Reissue.
- Cut-offs.
- The `TBOSupplier` adapter.
- `tbo-cert` with sample + mandatory cases 1–5 + optional 6–9.

## Verification

- **Tests:** `tests/ops/tbo/` has test_client, test_search, test_fares, test_quote_pax_payload, test_ssr, test_booking (33), test_post (16) and test_cert (9). Existing tests were updated: test_schema, test_supplier, test_supplier_neutral, test_watchdog.
- **Full suite:** 1,624 passed; `ruff check src tests` is clean.
- **Key tests:**
  - TBO hangs 300 s on Ticket → GetBookingDetails polled → ticketed, with Ticket called exactly once.
  - Two concurrent `book()` calls → one Ticket.
  - The cert case 2 export masks Password/TokenId.
- **Checked by hand:** `python -m traveldesk.ops.supplier.tbo.cert --list`, and preflight against the real `.env`. It reports the missing TBO_USERNAME/PASSWORD/END_USER_IP and makes no call.
- **Not verified:**
  - nothing has run against TBO staging (no credentials)
  - wire names are unconfirmed (Q9)
  - migration 0011 has not run on the real DB
  - the scheduler jobs have not run live

## Open items

- **Staging:** get credentials, run `tbo-cert`, and fix the wire names it shows. Answer Q1–Q21 with TBO.
- **Channels:** move Slack/web flight booking onto `TboFlightProvider`. Children/infants in the parser and profiles.
- **Housekeeping:** git-ignore the `tbo_cert/` output folder. Hold re-quote (`requote_hold`) is not built. Air Amendment waits on Q5.
