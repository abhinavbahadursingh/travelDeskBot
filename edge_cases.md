# TravelDesk — Edge cases and how they're handled

✅ = handled in code today · ⚠️ = gap, with the suggested fix

Every ✅ row was checked against the code and, where one exists, a test.
Code references are under `src/traveldesk/`; tests under `tests/`.

---

## 1. The request

| Edge case | Solution |
|---|---|
| ✅ Requester isn't in `travellers.json` (slash command or DM) | Bot replies with their Slack ID and asks them to get the admin to add it (`slack/app.py: start_request`). |
| ✅ Profile incomplete or invalid for searching | Search refused, naming the fields to fix; the values themselves are never echoed (`traveller_profile.validate`). |
| ✅ Profile is complete for searching but not for booking | Search runs; booking fields are asked for only at Confirm. |
| ✅ Same request sent twice within 5 minutes | Blocked: "you already have a request in flight" (`db.recent_pending_for`). Same on the web page. |
| ✅ "hi" / "help" in a DM | Help text instead of a search. |
| ✅ Request is vague or has no date | Bot says what's missing; a reply in the thread adds it and searches again. |
| ✅ Thread reply by someone other than the requester, or after booking started | Gets a hint, not a new search. |
| ✅ Claude extracts a wrong airport code | Retried on Sonnet; if still wrong, the traveller is asked for the airport codes (`agents/claude_agent.py`). |
| ✅ Claude invents an offer that isn't in the results | Rejected; never booked. |
| ✅ Claude's answer is unreadable or cut off | Treated as `failed`, not "no match". |
| ✅ Claude or LetsFG search fails | Row set to `failed`; the error is shown in the thread. |
| ✅ No flights at all on the route | Message names the route (not a price problem). |
| ✅ Every fare is above `MAX_PRICE` | Not booked; message gives the cheapest fare found. |
| ✅ Asks for several tickets ("2 tickets") | Books one ticket (the requester's) and warns on the card / web page; admins are pointed to the group flow (`booking/ticket_policy.py`). |
| ✅ Non-admin asks for `gst` | Refused: travel admins only. |
| ✅ Business class / multi-city / flexible wording | Routed to Sonnet as a complex request. |
| ⚠️ Multi-city trip | The search and booking path covers one-way and return only. **Fix:** detect multi-city and say so clearly, then build it on LetsFG's multi-city search. |
| ⚠️ Traveller under 12, or an infant | Refused: everyone is booked as an adult fare (`MIN_ADULT_AGE = 12`). **Fix:** support child/infant passenger types, booked by an admin alongside an adult. |

## 2. Confirming

| Edge case | Solution |
|---|---|
| ✅ Someone other than the requester clicks Confirm | Gets a private "not authorized" message; DB unchanged. |
| ✅ Double click, or Slack retries the event | Atomic DB claim; the second click sees "already confirmed" (`db.claim_decision`). |
| ✅ Confirm on Slack and on the web, or Confirm after Cancel | Only the first wins; the rest are refused. |
| ✅ Card warns before Confirm | Passport-only fares, more tickets asked for than booked, per-ticket price and total, full fare rules. Missing fare rules are left blank, never guessed. |
| ✅ Cancelled from the dashboard during the search | Search result is dropped silently (`_stopped`). |
| ✅ Cancelled from the dashboard while LetsFG is booking | If LetsFG still started a booking, its reference is kept and admins are told to check it (`_book_result_after_cancel`). |
| ✅ Cancelled, then a background step tries to update the row | Status writes can't bring a cancelled row back (`db`). |
| ✅ Fare expired or price changed, on the first Confirm or on the retry after adding documents | Same flight re-priced; the traveller approves the new price on a new card. Flight gone → told so (`reprice_and_reconfirm`, called from `_handle_book_result`). |
| ⚠️ Fare expired or price changed on a web-only booking | Still shown as "Not booked" on the page: the new card is a Slack message, and web-only travellers get no Slack messages. **Fix:** show the re-priced fare on the web page for approval. |
| ✅ Traveller clicks Confirm hours later | A card older than `CONFIRM_CARD_MINUTES` (default 20) re-checks the same flight and posts a new card at today's price instead of booking the old fare. The same check runs when the passenger-details form is submitted late. On the web page, a late Confirm of a Slack card is refused with a pointer to the Slack card (`_card_is_stale`, `_reprice_stale_card`). |
| ✅ Web page: someone else's search or an unknown offer | Refused. |
| ✅ Web page: booking changed in another tab | 409 "It changed meanwhile. Refresh and try again." |
| ✅ Web page: search job gone (restart / expiry) | 404 "Search not found or expired. Search again." |

## 3. Passenger details and documents

| Edge case | Solution |
|---|---|
| ✅ Details missing at Confirm | Private Slack form (or web form) asks only for the missing fields. Complete profile → no form. |
| ✅ Domestic vs international | Detected from airport codes, return leg included; an unknown airport or no segment data counts as international (`booking/flight_scope.py`). |
| ✅ Domestic trip | Only basic fields plus the *type* of ID; passport fields are never asked for or sent. The card and ticket message mention carrying ID / DigiYatra. |
| ✅ Passport expires less than 6 months after the last flight | Inline error; passport fields prefilled for correction. |
| ✅ Passport expired, DOB in the future or implausible | Refused with the reason. |
| ✅ Placeholder values ("123456789", "AAAAAA", "TEST", "XXXX") | Rejected; never sent to LetsFG. |
| ✅ Name with non-Latin letters or over 50 characters | Rejected: "letters, spaces, hyphens or apostrophes only". |
| ✅ Middle name | Optional; sent joined to the given name, as airlines expect. |
| ✅ Gender X | Accepted, as on the passport. |
| ✅ Passport country ≠ nationality | Rejected, except known valid pairs (e.g. Hong Kong passport for a Chinese national). |
| ✅ Invalid country code (e.g. "UK") | Rejected with a hint ("use GB"). |
| ✅ Saved passport number shown again in a form | Never: only the last 3 characters; "leave blank to keep it". |
| ✅ Address | Sent only when LetsFG asks for it. |
| ✅ LetsFG asks for more details at booking time | Retries once with saved details, then asks for exactly the missing fields; next time those fields are sent upfront (`booking/letsfg_booking.py`). |
| ✅ LetsFG asks for fields the forms can't collect | Escalated to travel admins. |
| ✅ Still refused after the traveller added details | Escalated to travel admins (`_escalate`). |
| ✅ Traveller has no passport | Offers other flights within ± `ALT_WINDOW_HOURS`, labelled, each needing approval; none found → traveller and admin told (`find_alternatives`). |
| ✅ Airlines keep asking this traveller for a passport | Traveller marked "passport required" from history; later bookings send saved documents upfront and offer only the admin hand-off, not alternatives. |
| ✅ Manual hand-off clicked twice, by someone else, or with no admin set | Escalates once; others ignored; with no admin configured, says so. |
| ✅ Form submitted by someone other than the traveller | Ignored. |
| ✅ `TRAVELDESK_DATA_KEY` missing or wrong | Fails closed: nothing collected or decrypted; the traveller is told to ask the admin (`storage/secure_store.py`). |
| ✅ Slack form fails to open (expired trigger) | Traveller is DMed to press Confirm again. |
| ✅ Sensitive values in logs or sent to Claude | Never: redacted in logs; `public_view` strips them before Claude. |

## 4. Payment

| Edge case | Solution |
|---|---|
| ✅ Card declined or no saved card | Secure **Pay now** link to `PAYMENT_APPROVER_SLACK_IDS` (or the traveller); the traveller is told to wait (`_start_payment_link`). |
| ✅ Card declined while polling an existing booking | Switches to the pay link. |
| ✅ Decline with no link | `failed`, not left waiting. |
| ✅ Confirm pressed again while a pay link is open | No second booking call. |
| ✅ Pay link not paid | One reminder at half its lifetime, then the backup approvers (below); at expiry it's closed with **Search again** (`watch_payment`). |
| ✅ LetsFG gives no expiry for the link | Falls back to `PAY_LINK_TIMEOUT_MINUTES`. |
| ✅ LetsFG closes the link | Watching stops at once; traveller told. |
| ✅ Bot restarts while a link is open | Watcher resumes with the stored expiry and reminder state; expired links aren't resumed. |
| ✅ Booking cancelled, but someone pays the link anyway | Still watched until expiry; if paid, admin and approver are alerted. Approvers are told not to pay a cancelled link. |
| ✅ Too many payment attempts (LetsFG 409) | `payment_blocked`: approvers told clearly; nothing booked. |
| ✅ LetsFG wants approval on letsfg.co | Approval link posted; payment isn't reported as done until a ticket arrives. |
| ✅ Ticket after a pay link | PNR posted in the original thread. |
| ✅ Approver is away | Still unpaid at `PAY_ESCALATE_AT` (default 80%) of the link's lifetime, after the reminder at half: the link goes to `PAYMENT_BACKUP_APPROVER_SLACK_IDS` (else the travel admins) and the ops channel is told, without the link itself. Once per link, kept across restarts; the backups then get the link's later updates (`_escalate_unpaid_link`). |

## 5. Ticketing and status

| Edge case | Solution |
|---|---|
| ✅ "Completed" with no PNR | `needs_attention`, never reported as success. |
| ✅ LetsFG 429 / 5xx / network error | Retried with the same idempotency key, so no double booking (`clients/letsfg_rest.py`). |
| ✅ Status check errors | Logged; polling continues. |
| ✅ Failed / expired / not started / cancelled | Traveller told; ledger debit voided. |
| ✅ Charged amount differs from the quote | The ledger debit takes the charged amount. |
| ✅ Not ticketed within `POLL_MAX_MINUTES` | Row set to `timeout`; traveller told the bot keeps checking. The digest flags "charged, no ticket" after `TICKET_TIMEOUT`. |
| ✅ Bot restarts mid-booking | In-flight bookings resume on startup (`_resume_unfinished_bookings`). |
| ✅ Booking made on the web page only | Updates go to the web page, not Slack; others (admins, approvers) are still told (`_QuietForTraveller`). |
| ✅ `DRY_RUN=true` | Nothing booked, including document retries and group bookings. |
| ✅ Ticket issued (or booking failed) after `timeout` | A background sweep re-checks `timeout` rows every `TIMEOUT_RECHECK_MINUTES` for `TIMEOUT_RECHECK_HOURS` after the request; a ticket is recorded and sent, a failure reported. The web page keeps polling `timeout` rows (`recheck_timed_out`). |

## 6. Group bookings (admins only)

| Edge case | Solution |
|---|---|
| ✅ Non-admin @mentions colleagues | Refused (`ops/group.py`). |
| ✅ More than 20 travellers | Refused: limit is 20 per request. |
| ✅ Plain "@name" text instead of a real mention | Hint to turn on escaping for the slash command. |
| ✅ Unknown people or duplicates | Unknown ones flagged; duplicates skipped. |
| ✅ Some travellers not ready | "7 ready / 3 need action"; ready ones book, the rest get **Fix & retry**. Reasons never include document values. |
| ✅ One traveller's booking fails | Each traveller is a separate booking; the others aren't blocked. |
| ✅ Offer usable only once | In per-traveller mode each traveller gets a fresh price check and their own offer. |
| ✅ Flight gone or re-timed on re-search | That traveller needs action; a re-timed flight is never booked as the same flight. |
| ✅ Fare rises | Within `PRICE_TOLERANCE_PCT` (5%) and the cap → books, and the card says so. Above → **Book at ₹X** for the admin. Never books a price not shown. |
| ✅ **Book at ₹X** clicked after the price moved again, or a stale button | Refused / ignored. |
| ✅ Fare over the cap | Blocks everyone; admin can approve once with Book at ₹X. |
| ✅ Double confirm, or retry on an already booked traveller | Books once; retry ignored. |
| ✅ Ticket still pending too long | Moved to "needs action". |
| ✅ Group booking from the web page | Ready travellers book; the rest get the booking in Slack to confirm themselves. |

## 7. After the ticket (ops)

| Edge case | Solution |
|---|---|
| ✅ Flight moves ≥ `SCHEDULE_DRIFT_MINUTES` | Traveller and ops DMed; smaller changes ignored (`ops/watchdog.py`). |
| ✅ Fare drops on a refundable ticket | Ops alerted (alert only); non-refundable or unknown → nothing. |
| ✅ Same change seen twice / a booking checked recently | Dedupe key, no second alert; recently checked bookings skipped. |
| ✅ Departed or cancelled bookings | Not checked. |
| ✅ One booking errors during the watchdog run | The rest still run. |
| ✅ Alert can't be delivered, or no ops channel set | Kept pending and retried only for the target that was missed. |
| ✅ Ticket with no debit, no invoice, wrong GSTIN, or amount off by more than ₹1 | Listed in the daily digest (`ops/digest.py`). |
| ✅ Refund pending too long | In the digest after `REFUND_PENDING_MAX_DAYS`. |
| ✅ Digest too long for Slack, post fails, or no channel | Capped under Slack's limit; failed post retried; no channel → not posted. One digest per IST day; resolved items stay hidden. |
| ✅ Booking saved without its debit (or the reverse) | Impossible: one transaction; a late "pending" answer never moves a ticket back (`ops/records.py`). |
| ✅ Bad data reaching the ledger | DB rejects negative amounts, duplicate supplier refs, unknown statuses and timestamps without a time zone. |
| ✅ GST edge cases | Same state → CGST+SGST, other or unknown state → IGST; no company GSTIN → GST still computed, ITC "n/a"; claimed ITC survives a recompute (`ops/gst.py`). |
| ✅ Booking in a currency other than INR | Recorded in the ledger in INR at the booking date's ECB rate (Frankfurter API, cached per day in `ops_fx_rates`); the original currency, amount and rate are kept on the booking and shown in the digest. What was charged is converted in the currency it was charged in. No rate reachable → the `ledger_catchup` job records it later (`ops/fx.py`, `ops/legacy.py`). The watchdog skips fare-drop checks when a re-quote comes back in another currency. |
| ⚠️ Cancel or refund a ticket | LetsFG can't cancel through the API; the dashboard only notifies. **Fix:** integrate TBO (or LetsFG's cancel, if it ships); until then show "cancel with the airline" with the booking reference. |
| ⚠️ Fare drops on a held fare | LetsFG can't hold fares; ops are asked to act by hand. **Fix:** TBO holds (`ops/supplier/tbo.py`). |
| ✅ Flight times at airports outside India | Read in the airport's own time zone from the `airportsdata` table (~8k airports). An airport not in it is still left blank rather than stored wrong (`flight_scope.airport_tz`). |
| ⚠️ LetsFG invoices | Emailed, so every LetsFG ticket sits in the digest until someone attaches the invoice (`ops/invoices.py`). **Fix:** parse the invoice email automatically. |

## 8. Admin panel and web

| Edge case | Solution |
|---|---|
| ✅ No session, or the session expired | Every admin route refuses (`web/admin_auth.py`). |
| ✅ Wrong password repeatedly | Username locked for 5 minutes after 5 failures. |
| ✅ Passport/DOB asked for through the API | Never returned: write-only, just "on file" plus the last 3 passport characters. |
| ✅ Invalid values entered in the panel | Same validation as Slack; expired passport refused. |
| ✅ Admin closes the Add-traveller form halfway, or the add fails | Draft autosaved, encrypted, visible only to that admin; kept on failure. |
| ✅ Traveller's Slack ID changes | Supported (`change_slack_id`). |
| ✅ `travellers.json` edited while running | Picked up without a restart; a broken file keeps the last good copy (`config.refresh_travellers`). |
| ✅ `travellers.json` missing or broken **at startup** | The bot starts anyway with nobody listed, logs the reason (file, line and column, never values) and posts it to `OPS_SLACK_CHANNEL` (else DMs the travel admins). Requesters are told the list can't be read. Fixing the file is picked up within seconds with no restart, and ops is told it's readable again (`check_travellers_health`). |
| ⚠️ Default **admin / admin** login | **Fix:** force a password change on first login, or refuse to start with the default. |
| ⚠️ Web service restart signs every admin out | Sessions live in memory. **Fix:** store sessions in the DB. |
| ⚠️ `/book` has no login | Safe only because it binds to `127.0.0.1`. **Fix:** add a login (Slack sign-in) before exposing it beyond the Mac mini. |

## 9. Running it

| Edge case | Solution |
|---|---|
| ✅ Required setting missing in `.env` | Startup stops with "Missing X in .env". |
| ✅ Testing without spending money | `DRY_RUN=true` (the default) never books. |
| ✅ Is the bot alive? | Heartbeat line in `bot.log` every `HEARTBEAT_SECONDS`. |
| ✅ Process crashes | `launchd` (`KeepAlive`) restarts the bot and the scheduler; in-flight bookings and pay links resume. |
| ✅ Ops tracking fails | Never breaks the booking itself. |
| ⚠️ Mac mini off or offline | Nothing runs and no one is told. **Fix:** an outside uptime check on the heartbeat, or hosting. |
| ⚠️ SQLite file lost or corrupted | No backups anywhere in the project. **Fix:** a nightly copy of `traveldesk.db` off the machine, or Postgres (`OPS_DATABASE_URL`). |
| ⚠️ LetsFG down for a long time | Short outages are retried; longer ones fail and there's no second supplier. **Fix:** TBO as a fallback. |
| ⚠️ Live booking never tested | Booking → payment → PNR has only been tested with fakes. **Fix:** one watched, low-stakes booking with `DRY_RUN=false`. |
