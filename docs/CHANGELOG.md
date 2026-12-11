# Changelog

One line per task, newest at the bottom. `commit` is `uncommitted` until the task's commit exists.

Format: `date | task ID | summary | files touched | commit`

---

2026-12-11 | T-20261211-01 | Docs + rules system: CLAUDE.md, ARCHITECTURE, CONSTRAINTS, DECISIONS, FLOW, bug/feature templates, deny rules | CLAUDE.md, docs/ARCHITECTURE.md, docs/CONSTRAINTS.md, docs/DECISIONS.md, docs/FLOW.md, docs/bugs/TEMPLATE.md, docs/features/TEMPLATE.md, .claude/settings.json | uncommitted
2026-12-11 | T-20261211-02 | Task IDs, CHANGELOG, commit-per-task rule; DECISIONS gains task ID + commit; track .claude/settings.json | CLAUDE.md, docs/DECISIONS.md, docs/CHANGELOG.md, docs/bugs/TEMPLATE.md, docs/features/TEMPLATE.md, .gitignore | uncommitted
2026-12-11 | tbo-flights | TBO flights backend: client/auth, search + validation, FareQuote gate, SSR, booking sessions with atomic claims + reconciliation, post-booking, TBOSupplier adapter, scheduler jobs, tbo-cert CLI (mocks only, no staging run) | src/traveldesk/ops/supplier/tbo/ (package, replaces tbo.py), src/traveldesk/ops/supplier/flight_provider.py, src/traveldesk/ops/settings.py, src/traveldesk/ops/scheduler.py, migrations/env.py, migrations/versions/0011_flight_sessions_and_tbo.py, tests/ops/tbo/, tests/ops/test_schema.py, tests/ops/test_supplier.py, tests/ops/test_supplier_neutral.py, tests/ops/test_watchdog.py, docs/tbo/, docs/FLOW.md, docs/ARCHITECTURE.md, docs/DECISIONS.md, docs/features/tbo-flights.md | uncommitted
2026-12-11 | T-20261211-03 | DECISIONS.md rewritten as numbered cards (D-01…D-14) with legend, index, map and Mermaid diagrams; content of all 13 existing decisions kept, append-only rule kept in the new format | docs/DECISIONS.md, docs/CHANGELOG.md | uncommitted
2026-12-11 | T-20261211-04 | ProjectFlow.md: full backend reference (19 sections, Mermaid diagrams, code citations, [UNVERIFIED]/[DEAD CODE?] markers), checked against the code once | ProjectFlow.md, docs/CHANGELOG.md | uncommitted
2026-12-11 | T-20261211-05 | ProjectFlow.md restyled: icon headings with stable anchors, visual header + at-a-glance + icon TOC, one-line summary per section, 29 new Mermaid diagrams (35 total, all parse with mermaid 11), auth icons in API tables, FAQ grouped, risk table; DECISIONS.md diagrams also parse-checked (11/11) | ProjectFlow.md, docs/CHANGELOG.md | uncommitted
