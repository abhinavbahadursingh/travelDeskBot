# Constraints

Things never to do. If a task needs one of them, stop and ask first.

<!-- TODO(owner): review this list. Add your own rules, delete any proposed one you don't want,
     and add matching deny rules in .claude/settings.json for paths that must never be edited. -->

## Set by the owner

- No new dependencies (pyproject.toml, lock files, the UI repo's package.json) without asking first.

## Proposed: rules the code already follows (confirm or delete)

- Never put a model in a money path: book, ticket, pay, cancel and the passenger payload stay
  deterministic Python (`booking/`, `ops/supplier/`).
- Never weaken double-booking protection: keep the idempotency key + atomic state claim before
  every supplier book/ticket call; never retry a TBO Book or Ticket that timed out or failed on
  the network.
- Never trust prices, booking ids or policy badges from the browser or a Slack card; re-read
  them from the server's stored search and re-run `policy/guard` before booking.
- TBO wire field names live only in `ops/supplier/tbo/models.py`; test mocks are built from
  those models, never inline dicts.
- Channels (Slack, web) never call a supplier's wire API directly; go through the supplier interfaces.
- Never edit an Alembic migration that has run on a real DB; add a new one.
- Never store full ID numbers or photos from DigiLocker (last 4 characters only); nothing saved
  without explicit `consent: true`.
- Passport/DOB only through `storage/secure_store.py`, never in plain tables or logs.
- Never write "Claude" (or model names) in user-facing or public output; the product is Wayvik.
- Never edit, print or commit `.env`, `travellers.json` or `traveldesk.db*` (edits blocked in .claude/settings.json).
- Never turn `DRY_RUN` off or make a real booking/payment without the owner saying so.

## Your others

- TODO(owner): add here.
