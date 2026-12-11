# Wayvik / traveldesk-bot

Corporate travel desk: Slack bot + JSON web service + ops scheduler (Python 3.12). The web UI
lives in `../traveldeskbot-UI`. Setup and feature behaviour: README.md.

@docs/ARCHITECTURE.md
@docs/CONSTRAINTS.md

## Rules

0. **Task ID.** At the start of every task, state its ID: the bug/feature slug if there is a
   `docs/bugs/<slug>.md` or `docs/features/<slug>.md`, otherwise `T-YYYYMMDD-NN` (next free NN
   for today in docs/CHANGELOG.md). Use it in every DECISIONS, CHANGELOG and commit line.
1. **Before changing code**, read the relevant section of docs/FLOW.md and state which part of
   the flow you are changing (section number + functions).
2. **Comment non-obvious logic as you write it**: its purpose, what calls into it, and what it
   assumes. Never restate the code.
3. **Log every meaningful decision** (library, pattern, tradeoff) by appending to
   docs/DECISIONS.md in its format. Never edit old entries, except to fill in their commit.
4. **For each bug or feature**, create or update `docs/bugs/<slug>.md` or
   `docs/features/<slug>.md` from that folder's TEMPLATE.md.
5. **Update docs/FLOW.md / docs/ARCHITECTURE.md** when your change alters them (new module,
   route, table, call order, process or external service).
6. **Never violate docs/CONSTRAINTS.md.** If a task requires it, stop and ask.
7. **At the end of a task**: append its line to docs/CHANGELOG.md, then commit only that task's
   files as one commit, message `<task ID>: <summary>`. Ask before committing unless the owner
   has said to commit. Then write the short hash into the task's DECISIONS entries, its
   CHANGELOG line and the bug/feature file's "Branch / commits" field, and commit that as
   `<task ID>: record commit hash` (a commit cannot contain its own hash).

## Commands

- Tests: `.venv/bin/pytest` (no network). Lint: `.venv/bin/ruff check src tests`.
- Run: `python -m traveldesk` (bot), `python -m traveldesk.web`, `python -m traveldesk.ops.scheduler`.
- Migrations: `alembic upgrade head` (ops tables only).

## Definition of done

- [ ] Code written, with comments on non-obvious logic (purpose, callers, assumptions)
- [ ] Tests added/updated and the full suite run; failures reported as they are
- [ ] docs/DECISIONS.md entry for each meaningful decision
- [ ] docs/bugs/<slug>.md or docs/features/<slug>.md created/updated
- [ ] docs/FLOW.md / docs/ARCHITECTURE.md updated if affected
- [ ] Verification described: what was checked, how, and what was not
- [ ] Task ID stated at the start and used in every doc entry and the commit message
- [ ] docs/CHANGELOG.md line: date | task ID | summary | files touched | commit
- [ ] Committed as its own commit `<task ID>: <summary>` (after asking, unless told to commit)
- [ ] Commit hash recorded in DECISIONS.md, CHANGELOG.md and the bug/feature file
