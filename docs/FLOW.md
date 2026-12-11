# Flow

How execution travels through the code: what calls what, in order. Functions are
`module:function` under `src/traveldesk/`. Update the relevant section when a change moves a call.

Sections: [1 Process start](#1-process-start) · [2 Slack flight request](#2-slack-flight-request) ·
[3 Confirm → book → ticket](#3-confirm--book--ticket) · [4 Web /book](#4-web-book) ·
[5 Trip planner](#5-trip-planner) · [6 Standalone hotels](#6-standalone-hotels) ·
[7 Supplier selection](#7-supplier-selection) · [8 TBO booking session](#8-tbo-booking-session) ·
[9 Ops scheduler](#9-ops-scheduler) · [10 Group booking](#10-group-booking) ·
[11 Policy check](#11-policy-check) · [12 Cross-cutting](#12-cross-cutting)

## 1. Process start

- **Bot** `__main__` → `slack/app:main` → `timing.setup_file_log`, `activity.install` →
  `check_travellers_health`, `traveller_profile.check_travellers_file` →
  `_resume_unfinished_bookings` → `start_web_confirmed`, `start_web_document_retries`,
  `notify_dashboard_cancellations` → threads `_web_actions_watcher`, `_timeout_rechecker`,
  `_heartbeat` → `SocketModeHandler.start()`.
- **Web** `web/__main__` → `web/server:main` → `ThreadingHTTPServer(make_handler(Api()))`.
  `Api.routes` = own handlers + `plan_api.routes()`, `packages_api.routes()`, … ;
  `Handler._dispatch` → `Api.handle` matches method+regex → handler → `Response`.
  Plan SSE goes through `Handler._stream_plan`. The planner watcher is `plan/service:start_watcher`.
- **Ops** `ops/scheduler:main` → `build_scheduler` → jobs (section 9).

## 2. Slack flight request

1. `slack/app:traveldesk` (slash) or `on_message` (DM / thread reply) → `start_request`.
2. `start_request` → group? → `ops/group` (section 10). Else inserts a `bookings` row
   (`storage/db`) → thread → `run_search` → `_run_search`.
3. `_run_search` → `agents:get_agent()` → `_call_agent_pick` → `claude_agent:pick` → `_pick_rest`:
   - `extract_trip` (`_extract_route`, local model first via `_try_local` if enabled) → `apply_trip`
     (merges `trip_overrides` from buttons/forms) → `_route_error`.
   - `_search` → `ops/supplier/compat:search_flights` → `get_supplier().search(...)`.
   - `_wrong_airports` check (Sonnet retry on mismatch) → `_pick_from`: split one-ways
     (`_start_split_searches`/`_split_picks`) or `_choose_one` (model applies `booking_rule`) →
     `_pick_record`.
   - `on_offers` callback → `_post_top_offers` (shown before the pick lands).
4. Back in `_run_search`: `policy/slack_pick` evaluates offers. No in-policy option → row
   `policy_choice` + options blocks → `on_policy_choose` / `on_policy_reason`. Otherwise →
   `_post_confirmation_card` (`_confirm_blocks`; `_auto_book_seconds` may schedule `_auto_book`).
5. Round-trip buttons (`on_trip_one_way`, `on_trip_plus_days`, `on_trip_pick_date`) →
   `_search_again_with` → back to step 3 with overrides.

## 3. Confirm → book → ticket

1. `on_confirm` → `_handle_decision` → `_own_row` (actor owns row) → `_confirm_row`.
   Missing passenger fields → `_request_passenger_details` → modal → `on_passenger_details`.
   Stale card → `_reprice_stale_card`.
2. `run_booking` (thread): split legs → this row books the outbound →
   `_call_agent_confirm` → `claude_agent:confirm`:
   DRY_RUN short-circuit → `letsfg_booking.validate_traveller` → idempotency (`booking_ref`
   present? return) → `db.claim_booking_start` (atomic `confirmed → booking_started`) →
   `booking/letsfg_booking:book` (REST `book`; need_info retry once with saved details).
3. `_handle_book_result` branches: ticketed/pending → `watch_booking`; pay link →
   `_start_payment_link` → `watch_payment`; need_info → `_handle_need_info` (documents modal →
   `run_document_retry`); price change → `reprice_and_reconfirm`; failure → `find_alternatives`
   / `_escalate`.
4. `watch_booking` polls `booking_status` → `_record_final_status` → `_track_in_ops` /
   `_mirror_to_ops` → `ops/legacy:mirror_legacy_row` (ops request → booking → ledger debit).
   Outbound ticketed with a `return_leg` → `_start_return_leg` (new row, back to step 2).
5. Background: `_timeout_rechecker` → `recheck_timed_out`; `_web_actions_watcher` → section 4.

## 4. Web /book

1. `POST /api/book/searches` → `Api.start_search` → `web/searches` background job: same
   `claude_agent` extract + `_search` as Slack, **no model pick** → `web/offers` ranks picks.
   Page polls `GET /api/book/searches/<id>`; `…/reply` → `reply_to_search` refines.
2. Choice → `POST /api/book/requests` (`send_request`) or `/api/book/bookings` (`book_here`) → `web/booking`:
   - `send_to_slack` → `web/slack_out` posts the standard card → section 3 from step 1.
   - `confirm_and_book` / `confirm_on_web` → `policy/guard` → row status `web_confirmed`.
3. Bot `_web_actions_watcher` → `start_web_confirmed` → `_book_web_confirmed` → `run_booking`
   (section 3, step 2) with `_QuietForTraveller` (no Slack DMs). Page polls
   `web/booking:booking_status`.

## 5. Trip planner

1. `POST /api/plan/understand` → `plan/understand` only (nothing searched).
2. `POST /api/plan` → `plan/service:start` → `_spawn` → thread `_run_safely` → `_run`:
   `understand` (model; may emit a `question` and stop) → `_run_steps` runs in parallel with
   timeouts: `plan/steps` flights (same supplier search as /book), stays
   (`get_hotel_supplier()` → `_pick_stay`), destination (`clients/open_data`, `plan/sights`)
   → `plan/itinerary` (model) → `plan/checks` (retry layout once) → `plan/costs` →
   `_plan` (+ `_heads_up`). Each step writes `store.add_event`; page reads `GET …/stream` (SSE).
3. `answer` / `refine` → `_rerun` → `_run` re-running only affected steps (`_edits_only`,
   `_edit_days`). `choose_flight` → `_switch_flight`.
4. `hold` → `_recheck_fare` → `_start_watching`. `lock` → `_recheck_fare` → `_cart`.
   `unlock`, `cart_item` edit the cart.
5. `book` → `policy/guard` → flight through the web booking path (section 4, step 2) → stay
   queued. `watch_once` (watcher thread) → `check_price` (fare drops) and `advance_stay` →
   `_book_stay` once the flight is ticketed (LetsFG needs ≥ 24 h between flight and stay).
   `_tell_slack` notifies.
- Packages: `packages_api` → `packages.py` supplies `package_slug` request/settings to step 2.

## 6. Standalone hotels

`web/hotel_search_api` → `hotels/search`: search → stored in `hotel_searches` →
`get_hotel_supplier()`; details/rooms by stored index; book → `policy/guard` → hotel supplier
`book`. Prices and booking ids never come from the browser. Hotel details popup:
`web/hotels_api` → `hotels/details` (Places fallback).

## 7. Supplier selection

`ops/supplier:get_supplier()` (`SUPPLIER` = letsfg | tbo) and `get_hotel_supplier()`
(`HOTEL_SUPPLIER`, falls back to `SUPPLIER`). Callers: `compat.search_flights`, `plan/steps`,
`hotels/search`, `ops/scheduler` jobs, `ops/group`. Legacy readers get LetsFG-shaped dicts
from `compat`. Slack/web flight **booking** still goes `claude_agent:confirm` →
`booking/letsfg_booking` directly (not via the supplier interface yet).

## 8. TBO flights (`ops/supplier/tbo/`, built, not live: no staging credentials yet)

Entry points: `tbo.provider.build()` → `TboFlightProvider` (multi-step, used by the cert CLI and,
later, the channels), and `TBOSupplier` (the older `Supplier` protocol: search, price_check,
one-adult book/hold, get_booking; refuses domestic returns and cancel).

1. **Search**: `search.validate` (field errors, no TBO call) → `SearchService.search` →
   `client.call(Search)` → `parse_response` (domestic return = two lists) → `rank`; optional
   `Enricher` (FareUpsell ≤10 per call, FareRule per index) in the background.
2. **Units**: `search.booking_units`: domestic normal return = two units/PNRs; special return =
   quote `"OB,IB"`, book OB; international return = one unit.
3. **Session**: `BookingService.open` (row first, unique idempotency key) → `quote` (re-search +
   `research.rematch` when the TraceId is >12 min old; FareQuote via `quote.fare_quote`; price,
   `fares.split_fares`, markup) → `set_passengers` (`pax.validate`, duplicate check, encrypted)
   → `select_ssr` (`ssr.select`) → `confirm(exact price)`.
4. **Book** (`book`): non-LCC / hold-with-SSR → claim `QUOTED→HOLDING` → Book → `HELD`.
   Then `_pay_and_ticket`: `payment.capture` (`CompanyFunded`) → claim `→PAYMENT_CAPTURED` →
   GetAgencyBalance (short → `NEEDS_MANUAL_REVIEW` + alert, no Ticket) → stale-trace re-quote and
   SSR re-fetch for direct LCC tickets → claim `PAYMENT_CAPTURED→TICKETING` → Ticket once.
5. **Outcome**: TicketStatus 1 → `TICKETED` → GetBookingDetails → `ops.records.record_booking`;
   8 → `PRICE_CHANGED` → `accept_price_change` (top-up, Ticket with IsPriceChangeAccepted, or
   release/fail); anything unclear, timeout or network error → `_reconcile_until_clear`
   (GetBookingDetails every 12 s, by BookingId else TraceId) → after 30 min `NEEDS_MANUAL_REVIEW`.
   Book/Ticket/SendChangeRequest/TicketReIssue are never retried.
6. **After booking** (`post.PostBooking`): `release` (ReleasePNRRequest); `release_due_holds`;
   `cancellation_quote` (cut-off, online eligibility, GetCancellationCharges) → `cancel(charge)`
   → `refresh_cancellation` (GetChangeRequestStatus); `reissue_search` (SearchType=1) →
   `reissue_quote` (new session) → `reissue` (TicketReIssue; old session `REISSUED`).
7. **Cert**: `python -m traveldesk.ops.supplier.tbo.cert` → `preflight` (staging + credentials)
   → `CertRunner` drives cases through steps 1–5; an ApiLog observer writes each case's JSON.

HTTP via `client` (envelope, TokenId refresh on ErrorCode 6) + `auth` (one token per IST day,
DB lease); every call logged by `apilog` to `ops_tbo_api_log` (redacted); wire names only in
`models.py`. Tables: `ops_flight_sessions`, `ops_flight_transitions`, `ops_tbo_tokens`,
`ops_tbo_api_log`, `ops_tbo_sectors` (migration 0011).

## 9. Ops scheduler

- `watchdog_job` → `ops/watchdog:run_watchdog(get_supplier(), notifier)` → per held/ticketed
  booking: price check → snapshot → re-quote or alert.
- `digest_job` → `ops/digest:post_digest`.
- `group_poll_job` → `ops/group:poll_pending`.
- `ledger_catchup_job` → `ops/legacy` mirror of rows the bot missed.
- `tbo_reconcile_job` (every minute) → `tbo/jobs.reconcile_job`: `BookingService.sweep` (sessions
  stuck in HOLDING/TICKETING whose worker died) + `PostBooking.release_due_holds`. No-op until
  TBO is configured.
- `tbo_sectors_job` (daily 00:15 IST) → `SectorCache.ensure_fresh` (GetAirlineSectorList).
- Notifier: `make_notifier` → `SlackNotifier` or `LogNotifier`.

## 10. Group booking

`start_request` detects @mentions (admins only) → `ops/group`: one pick via the normal picker →
validate every traveller → per-traveller booking through `ops/flow` (supplier call outside the
DB transaction, then requests → bookings → ledger in one transaction; stable idempotency key) →
`group_poll_job` follows tickets.

## 11. Policy check

Display: `policy/service:flight|stay` → `policy/evaluate` → `badges`/`rank`.
Before every booking call: `policy/guard` re-evaluates against `service.live()` → off / warn /
require_reason / block. Admin edits: `web/policy_api` → `service.save` (new version, old ones
immutable).

## 12. Cross-cutting

- `activity.install` hooks httpx/urllib → `activity_log`. `timing.start/mark/save` → `request_timings`.
- Auth: web `user_auth` (X-User-Session) and `admin_auth`; Slack actions check `_own_row` /
  `_row_for_actor`.
- Saved trips: `web/trips_api` + `slack/share` → `trips/service` (checks `trips/access`) →
  `trips/snapshot`, `trips/events.changed`.
- DigiLocker: `web/digilocker` link → callback → preview → `consent: true` → `user_ids`.
