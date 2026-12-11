# TBO Air API: open questions

To raise with TBO at the kickoff meeting. The source so far is `TBO_Flight_API_Analysis.pdf`, a 6-page summary of the 323-page docs. The raw docs and sample/validation JSON are not in the repo yet.

In code, each open point is marked `TBO-OPEN-QUESTION Qn`, mostly in `src/traveldesk/ops/supplier/tbo/models.py`. That file is the only one that knows TBO's wire names. Run `grep -rn TBO-OPEN-QUESTION src/` to find them all.

Each entry says what we do until TBO answers.

## From the analysis PDF (section 12)

**Q1. Duplicate-booking window.** Is it 5 days (FAQ Q18) or 24 hours for non-LCC (Validation page)?
*For now:* our own duplicate check (same route, date, airline, flight, passengers) looks back `TBO_DUPLICATE_WINDOW`, which defaults to 5 days.

**Q2. Production https base URL for each method.**
- V11 Search and FareUpsell are on `apiv11.tektravels.com/extapi/v1/...`.
- FareRule V11 still points at `api.tektravels.com/BookingEngineService_Air`.
- The Validation page puts booking calls on `BookingEngineService_AirBook`, but the Book page says `BookingEngineService_Air`.
- The sector list is on `tboapi.travelboutiqueonline.com`.
- Every documented URL is http.
- Not in the PDF at all: the Authenticate / GetAgencyBalance / Logout host (SharedServices), the path after each service name (`/AirService.svc/rest`), and which host FareQuote and SSR use.

*For now:* there is one configurable base URL per group (`TBO_URL_SHARED`, `TBO_URL_SEARCH`, `TBO_URL_AIR`, `TBO_URL_BOOK`, `TBO_URL_SECTORS`). Staging defaults to those hosts over https. Production has no defaults.

**Q3. Online cancellation and reissue flags on V11.** The 2025 notes say to read `MiniFareRules.OnlineRefundAllowed` "in Search or FareQuote", but V11 Search no longer returns MiniFareRules. Where do we read it now? Is there an `OnlineReissueAllowed` (the reissue section repeats `OnlineRefundAllowed`, which looks like a copy-paste)?
*For now:* we read both from FareRule's MiniFareRules when present. Otherwise the online-cancellation airline list decides.

**Q4. Price-change flow.** The Ticket page says to resend Book, then to resend Ticket with `IsPriceChangeAccepted`.
*For now:* we implement the Validation page's version:
- FareQuote changed → send the new price in Book/Ticket.
- Book changed → `IsPriceChangeAccepted: true` in Ticket.
- Ticket changed → Ticket again with `IsPriceChangeAccepted: true`.

Each acceptance needs the user's confirmation and must fit within the authorised amount.

**Q5. Air Amendment (post-ticket SSR).** Is it really the `TicketReIssue` endpoint, the same one as a date-change reissue?
*For now:* it sits behind `TBO_AIR_AMENDMENT_ENABLED=false` and isn't built beyond the flag.

**Q6. Field-type errors in the docs.**
- `ResultIndex` is labelled Integer; we treat it as a string.
- The Book FAQ calls PaxType "1 Male / 2 Female"; we read that as Gender, with PaxType 1/2/3 = adult/child/infant.
- The FAQ's Authenticate parameter list is copied from Logout; we assume ClientId, UserName, Password, EndUserIp.

**Q7. The sample FareRule contradicts itself.** Its text says refund "Not Allowed" before departure, but its MiniFareRules show a ₹5,000 refund fee. Which one wins?
*For now:* the structured MiniFareRules are shown, and when the free text disagrees the fare is marked "check with ops".

**Q8. Missing content.**
- The transit-visa country list (an image in the docs).
- The index page (saved as a 404).
- The sample and validation JSON files.

## Added during the build

**Q9. Wire names not in the PDF.** Every field, nesting and type not named in the analysis PDF is taken from general knowledge of TBO's API and marked `TBO-OPEN-QUESTION Q9` in `models.py`. This covers, among others: Search `Segments` keys, the `{"Response": {...}}` wrapper, the `Error` object, the Book/Ticket `Passengers` keys, the SSR response nesting, the `GetBookingDetails` request keys, and every post-booking request. Check them all against the raw docs and the sample JSON.

**Q10. Airline cut-off times.** Cancellation and reissue requests must reach TBO 2 h (domestic) or 4 h (international) before the *airline's* cut-off. What is each airline's cut-off, or does TBO publish it per booking?
*For now:* `TBO_AIRLINE_CUTOFF`, defaulting to 0 (the cut-off is taken as departure time).

**Q11. Which balance Ticket deducts from.** Does Ticket deduct from cash balance only, or cash plus credit limit? And which amount exactly: OfferedFare plus SSR, or the computed net payable?
*For now:* the balance check uses cash + credit and requires it to cover PublishedFare + SSR, which is at least what TBO deducts.

**Q12. GetBookingDetails status values.** What does `FlightItinerary.Status` mean, and how is "booking under process" signalled: a status value or message text?
*For now:* the reconciler reads "ticketed" from a PNR plus a ticket number on every passenger, "held" from a PNR with no tickets (non-LCC), and "in process" from the message text "under process". Anything else stays unclear until `TBO_RECONCILE_GIVE_UP` (30 min), then goes to NEEDS_MANUAL_REVIEW.

**Q13. Fare splitting rounding.** FareBreakdown amounts divided by `PassengerCount` may not split evenly (₹1,000.01 for 3 adults). TBO doesn't say how it wants them rounded.
*For now:* one deterministic rule. Divide, round each to 2 dp with ROUND_HALF_UP, and put the remainder (positive or negative) on the first passenger of that type, so the per-pax amounts add up exactly to FareQuote's total. Example: ₹100.00 for 3 adults → 33.34, 33.33, 33.33.

**Q14. Book-first LCC holds.** When an LCC is held with Book (IsHoldAllowed, or IsHoldMandatoryWithSSR with SSRs), does Ticket then take PNR + BookingId as for non-LCC, or the full passenger list again?
*For now:* PNR + BookingId.

**Q15. AgentReferenceNo.** Can our idempotency key go in Book/Ticket as an agent reference, and does TBO de-duplicate on it?
*For now:* we send it if the field exists, but rely only on our own DB guard.

**Q16. Which "additional transaction fee" goes into net payable?** The Fare has both `AdditionalTxnFeeOfrd` and `AdditionalTxnFeePub`, and the formula just says "additional transaction fee".
*For now:* `AdditionalTxnFeeOfrd`.

**Q17. FirstNameFormat / LastNameFormat values.** What do these flags contain for a passenger with only one name? A literal filler (e.g. "FNU"), or an instruction such as "repeat the last name"?
*For now:* the value is used literally as the missing name. With no value, we ask the user for both names.

**Q18. Age bands.** The PDF doesn't define them.
*For now:* the usual airline rule. Infant: under 2 on the last flight. Child: 2–11 on the day of travel. Adult: 12+.

**Q19. Ticketing a hold after the TraceId has expired.** A held PNR can wait until LastTicketDate (days), but the TraceId lives 15 minutes and "must be the same from Search through Ticket". Is the original TraceId still accepted for Ticket (PNR + BookingId), or is it ignored, or does it need a new one? A re-search can't produce a TraceId tied to an existing PNR.
*For now:* a held booking is ticketed with its original TraceId. Only direct LCC tickets re-search when the trace is stale.

**Q20. Is a Ticket error with no TicketStatus a definitive failure?**
*For now:* no. It is reconciled with GetBookingDetails like a timeout, and goes to manual review if the outcome is still unclear.

**Q21. City codes in Search (cert case "DEL–LON").** TBO's list names DEL–LON, but LON is a city code covering several airports. Does Search accept city codes?
*For now:* the NDC cert case searches DEL–LHR (`cert.py`, `TBO-OPEN-QUESTION Q21`).
