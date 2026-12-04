"""Planner eval: 20 real requests through the whole planner, every plan run
through plan.checks (system prompt v2, section 7).

    .venv/bin/python -m tests.eval.plan_eval --label before
    .venv/bin/python -m tests.eval.plan_eval --label after --only dom-family-goa

Claude is called for real (the understand and itinerary steps; needs
ANTHROPIC_API_KEY in .env). LetsFG is never called: flights and hotels are the
saved responses in tests/fixtures/plan (see tests/plan_fixtures.py for what is
derived). Weather and places (Open-Meteo, Wikipedia; free) are fetched once and
cached in tests/fixtures/plan/destination, so later runs see the same data.

A plan passes when no check fails. Hard constraints are checked against what
the request said (the case's `expect`), not against what Claude understood, and
the understood trip must match it too (check `understood`).

Results: tests/eval/results/<label>.json and a table on stdout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
_env = dotenv_values(ROOT / ".env")
_tmp = Path(tempfile.mkdtemp(prefix="plan-eval-"))
(_tmp / "travellers.json").write_text("{}")
os.environ.update(
    {
        "TRAVELDESK_HOME": str(_tmp),
        "DATABASE_PATH": str(_tmp / "eval.db"),
        "ANTHROPIC_API_KEY": _env.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", ""),
        "SLACK_BOT_TOKEN": "xoxb-eval",
        "SLACK_APP_TOKEN": "xapp-eval",
        "LETSFG_API_KEY": "offline-eval-no-live-searches",
        "DRY_RUN": "true",
        "TRAVELDESK_DATA_KEY": "pR0m9Hn8m5d1G3Wv9h0V4Zr1C3x2s7QnJ6bK8yT5uE0=",
    }
)
for k in ("CLAUDE_SONNET_MODEL", "CLAUDE_HAIKU_MODEL"):
    if _env.get(k):
        os.environ[k] = _env[k]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from tests import plan_fixtures  # noqa: E402
from traveldesk.clients import letsfg_rest  # noqa: E402
from traveldesk.plan import checks, service, steps, store  # noqa: E402
from traveldesk.storage import db  # noqa: E402

DEST_CACHE = plan_fixtures.DIR / "destination"


def _offline(*a, **k):
    raise RuntimeError("Live LetsFG call blocked: the eval replays saved responses only.")


def _install_fakes() -> None:
    for name in dir(letsfg_rest):
        if name.startswith(("search", "hotel_", "book", "get_")) and callable(getattr(letsfg_rest, name)):
            setattr(letsfg_rest, name, _offline)

    def find_offers(text: str, fields: dict) -> dict:
        m = re.match(r"(.+?) to (.+?)(?: on \S+)?(?: returning \S+)?(?: for (\d+) people)?$", text)
        u = {"origin_city": m[1], "destination_city": m[2], "pax": int(m[3] or 1)}
        return plan_fixtures.find_offers(u)(text, fields)

    def stays(u: dict) -> dict:
        found = plan_fixtures.hotel_rates(u["destination_city"], u["start_date"], u["end_date"], u["pax"])
        if not found:
            raise steps.StepError(f"No saved LetsFG hotel search for {u['destination_city']} (offline run).")
        return found

    real_destination = steps.destination

    def destination(u: dict) -> dict:
        DEST_CACHE.mkdir(parents=True, exist_ok=True)
        key = re.sub(r"\W+", "_", f"{u['destination_city']}_{u['start_date']}_{u['end_date']}".lower())
        p = DEST_CACHE / f"{key}.json"
        if p.exists():
            return json.loads(p.read_text())
        out = real_destination(u)
        p.write_text(json.dumps(out, indent=1, ensure_ascii=False) + "\n")
        return out

    steps.searches.find_offers = find_offers
    steps.stays = stays
    steps.destination = destination


def _understood(u: dict, expect: dict) -> dict:
    bad = []
    for field, key in (("origin_city", "origin"), ("destination_city", "destination"),
                       ("start_date", "start"), ("end_date", "end"), ("pax", "pax"), ("budget", "budget")):  # fmt: skip
        got, want = u.get(field), expect.get(key)
        if want is not None and (
            str(got).lower() != str(want).lower() if isinstance(want, str) else got != want
        ):
            bad.append(f"{key}: {got!r} ≠ {want!r}")
    return checks._check("understood", "hard", "Request understood", not bad, "; ".join(bad))


def run_case(case: dict) -> dict:
    t = store.create("UEVAL", case["request"], "web")
    store.update(t["id"], state={"conversation": [case["request"]]})
    run = store.claim_run(t["id"], (store.PLANNING,))
    service._run(t["id"], run, "start", case["request"])
    asked = store.get(t["id"])["status"] == store.QUESTION
    question = (store.get(t["id"])["plan"] or {}).get("question")
    if asked and case.get("answer"):
        run = store.claim_run(t["id"], (store.QUESTION,))
        service._run(t["id"], run, "answer", case["answer"])
    t = store.get(t["id"])
    u, plan = t["state"].get("understanding") or {}, t["plan"] or {}
    expect = case["expect"]
    truth = dict(u)
    for k in ("diet", "accessibility", "pace", "must_dos"):
        if expect.get(k):
            truth[k] = expect[k]
    results = [_understood(u, expect)]
    if expect.get("question"):
        results.append(checks._check("asked", "hard", "Asked before guessing", asked, json.dumps(question)))
    if t["status"] != store.PLANNED:
        results.append(checks._check("planned", "hard", "A plan was made", False, t["status"]))
    else:
        results += checks.run(truth, plan)
    failed = [r for r in results if r["ok"] is False]
    return {
        "id": case["id"],
        "tags": case["tags"],
        "status": t["status"],
        "passed": not failed,
        "failed": [f"{r['id']}: {r['detail']}" for r in failed],
        "checks": results,
        "errors": plan.get("errors"),
        "plan": plan,
        "understanding": u,
        "truth": truth,
        "asked": asked,
        "question": question,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--workers", type=int, default=5)
    ap.add_argument("--rescore", help="re-run the checks on a saved results file (no Claude calls)")
    args = ap.parse_args()
    if args.rescore:
        return rescore(args.rescore, args.label)
    db.init_db() if hasattr(db, "init_db") else None
    _install_fakes()
    cases = json.loads((HERE / "plan_cases.json").read_text())
    if args.only:
        cases = [c for c in cases if c["id"] in args.only]
    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(_safe, cases))
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / f"{args.label}.json").write_text(
        json.dumps(results, indent=1, ensure_ascii=False, default=str) + "\n"
    )
    report(results)


def rescore(src: str, label: str) -> None:
    """The checks again on plans already made (after a change to the checks)."""
    cases = {c["id"]: c for c in json.loads((HERE / "plan_cases.json").read_text())}
    results = []
    for r in json.loads((HERE / "results" / f"{src}.json").read_text()):
        if r["status"] == "crashed":
            results.append(r)
            continue
        expect = cases[r["id"]]["expect"]
        out = [_understood(r["understanding"], expect)]
        if expect.get("question"):
            out.append(
                checks._check("asked", "hard", "Asked before guessing", r["asked"], json.dumps(r["question"]))
            )
        if r["status"] != store.PLANNED:
            out.append(checks._check("planned", "hard", "A plan was made", False, r["status"]))
        else:
            out += checks.run(r["truth"], r["plan"])
        failed = [c for c in out if c["ok"] is False]
        results.append(
            r | {"checks": out, "passed": not failed, "failed": [f"{c['id']}: {c['detail']}" for c in failed]}
        )
    (HERE / "results" / f"{label}.json").write_text(
        json.dumps(results, indent=1, ensure_ascii=False, default=str) + "\n"
    )
    report(results)


def _safe(case: dict) -> dict:
    try:
        return run_case(case)
    except Exception as e:  # noqa: BLE001 — one broken case is a failed case
        import traceback

        traceback.print_exc()
        return {"id": case["id"], "tags": case["tags"], "status": "crashed", "passed": False,
                "failed": [f"crashed: {e}"], "checks": [], "errors": [], "plan": {}}  # fmt: skip


def report(results: list[dict]) -> None:
    n = sum(r["passed"] for r in results)
    print(f"\n{n}/{len(results)} plans pass every check\n")
    for r in results:
        print(f"{'PASS' if r['passed'] else 'fail'}  {r['id']:<26} {'; '.join(r['failed'])[:220]}")
    by: dict[str, list[int]] = {}
    for r in results:
        for c in r["checks"]:
            if c["ok"] is not None:
                by.setdefault(c["id"], [0, 0])[0 if c["ok"] else 1] += 1
    print("\ncheck                 pass  fail")
    for k, (p, f) in by.items():
        print(f"{k:<20} {p:>5} {f:>5}")


if __name__ == "__main__":
    main()
