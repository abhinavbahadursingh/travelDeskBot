#!/usr/bin/env python3
"""Score Wayvik M2 planner outputs against the 100-brief checklist.

Usage:
  python score.py --plans plans.jsonl [--judge judge_results.jsonl] [--out out/]

  plans.jsonl          one planner output per line (plan_schema.json), keyed by brief_id
  judge_results.jsonl  optional: {"brief_id": "...", "checks": {"B5": {"pass": true, "reason": "..."}, ...}}
                       or "pass": null for N/A. Produce it by sending out/judge_requests.jsonl to any LLM judge.

Writes out/results.csv (one row per brief x check), out/summary.md, out/judge_requests.jsonl.
Standard library only, apart from optional `jsonschema` for F1 (falls back to a structural check).
"""

import argparse
import csv
import datetime as dt
import itertools
import json
import os
import re
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
BLOCKING = {"BUDGET_TOO_LOW", "SEASON_CLOSED", "TOO_MANY_STOPS"}
PACE_CAP = {"relaxed": 9, "moderate": 11, "packed": 13}  # non-transit hours per day
DAY_CAP = 16  # all scheduled hours incl. transit
NA = None  # result for "not applicable"
NEGATION = re.compile(
    r"\b(no|not|non|skip|skips|skipped|skipping|avoid|avoids|avoiding|without|instead|closed|excluded|exclude|excluding)\b"
)


def load_jsonl(p):
    with open(p, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def mins(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def norm(s):
    return re.sub(r"[^a-z0-9 ]", " ", (s or "").lower())


def stem(w):
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def mentions(text_blob, phrase):
    """Loose match, plural-insensitive: the phrase appears, or >= 60% of its significant words do."""
    t = " ".join(stem(w) for w in norm(text_blob).split())
    p = " ".join(stem(w) for w in norm(phrase).split())
    if p and f" {p} " in f" {t} ":
        return True
    tw = set(t.split())
    words = [w for w in p.split() if len(w) > 2]
    return bool(words) and sum(w in tw for w in words) / len(words) >= 0.6


def item_span(it):
    s, e = mins(it["start"]), mins(it["end"])
    if e < s:  # overnight transit: count until midnight
        e = 24 * 60
    return s, e


def option_text(opt):
    parts = [opt.get("title", ""), opt.get("summary", "")]
    for d in opt["days"]:
        parts.append(d.get("base", ""))
        for it in d["items"]:
            parts += [it.get("title", ""), it.get("place", "")]
    return " ".join(parts)


# ---------------- loading ----------------
def load_plans(path):
    """Read plans line by line. A bad line never stops the run: it is attributed to its
    brief_id when one can be found in the raw text, and that brief then fails F1."""
    plans, bad = {}, {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            m = re.search(r'"brief_id"\s*:\s*"([^"]+)"', line)
            guess = m.group(1) if m else None
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as e:
                if guess:
                    bad[guess] = f"line {n}: invalid JSON ({e.msg})"
                else:
                    print(f"warning: plans line {n}: invalid JSON with no brief_id; ignored")
                continue
            if not isinstance(obj, dict):
                if guess:
                    bad[guess] = f"line {n}: not a JSON object"
                else:
                    print(f"warning: plans line {n}: not a JSON object; ignored")
                continue
            bid = obj.get("brief_id")
            if not isinstance(bid, str):
                print(f"warning: plans line {n}: missing brief_id; ignored")
                continue
            if bid in plans or bid in bad:
                print(f"warning: plans line {n}: duplicate brief_id {bid}; later line wins")
                bad.pop(bid, None)
            plans[bid] = obj
    return plans, bad


def load_judge(path):
    """Grader replies, keyed by brief_id. Unreadable lines are skipped with a warning, so
    those briefs stay 'pending' rather than silently passing."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                j = json.loads(line)
                assert (
                    isinstance(j, dict)
                    and isinstance(j.get("brief_id"), str)
                    and isinstance(j.get("checks"), dict)
                )
            except (json.JSONDecodeError, AssertionError):
                print(f"warning: judge line {n} unreadable; ignored")
                continue
            out[j["brief_id"]] = j["checks"]
    return out


# ---------------- F1 ----------------
FLAG_SET = set(json.load(open(os.path.join(HERE, "flag_codes.json"))))
ITEM_TYPES = {"transit", "activity", "meal", "rest", "work", "checkin"}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def is_num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def structure_errors(plan):
    """Strict structural check, always run (jsonschema or not). Returns the first problem or None."""
    if not isinstance(plan, dict):
        return "plan is not an object"
    for k in ("brief_id", "assumptions", "flags", "options"):
        if k not in plan:
            return f"missing '{k}'"
    if not isinstance(plan["assumptions"], list) or not all(isinstance(a, str) for a in plan["assumptions"]):
        return "assumptions must be a list of strings"
    if not isinstance(plan["flags"], list):
        return "flags must be a list"
    for i, fl in enumerate(plan["flags"]):
        if (
            not isinstance(fl, dict)
            or fl.get("code") not in FLAG_SET
            or not isinstance(fl.get("message"), str)
        ):
            return f"flags[{i}] needs a known code and a message"
    opts = plan["options"]
    if not isinstance(opts, list) or not 1 <= len(opts) <= 3:
        return "options must be a list of 1-3"
    for oi, o in enumerate(opts):
        p = f"options[{oi}]"
        if not isinstance(o, dict):
            return f"{p} is not an object"
        if not isinstance(o.get("title"), str):
            return f"{p}.title missing"
        if not is_num(o.get("total_cost_inr")) or o["total_cost_inr"] < 0:
            return f"{p}.total_cost_inr must be a non-negative number"
        cb = o.get("cost_breakdown")
        if not isinstance(cb, dict):
            return f"{p}.cost_breakdown missing"
        for k in ("transport", "stay", "food", "activities", "other"):
            if not is_num(cb.get(k)):
                return f"{p}.cost_breakdown.{k} must be a number"
        days = o.get("days")
        if not isinstance(days, list) or not days:
            return f"{p}.days must be a non-empty list"
        for di, d in enumerate(days):
            q = f"{p}.days[{di}]"
            if not isinstance(d, dict):
                return f"{q} is not an object"
            if not isinstance(d.get("day"), int) or isinstance(d.get("day"), bool) or d["day"] < 1:
                return f"{q}.day must be an integer >= 1"
            try:
                dt.date.fromisoformat(d.get("date"))
            except (TypeError, ValueError):
                return f"{q}.date must be YYYY-MM-DD"
            if not isinstance(d.get("base"), str):
                return f"{q}.base missing"
            if not isinstance(d.get("items"), list):
                return f"{q}.items must be a list"
            for ii, it in enumerate(d["items"]):
                r = f"{q}.items[{ii}]"
                if not isinstance(it, dict):
                    return f"{r} is not an object"
                for k in ("start", "end"):
                    if not isinstance(it.get(k), str) or not HHMM.match(it[k]):
                        return f"{r}.{k} must be HH:MM"
                if it.get("type") not in ITEM_TYPES:
                    return f"{r}.type invalid"
                if not isinstance(it.get("title"), str):
                    return f"{r}.title missing"
                for k in ("place",):
                    if k in it and not isinstance(it[k], str):
                        return f"{r}.{k} must be a string"
                if "cost_inr" in it and not is_num(it["cost_inr"]):
                    return f"{r}.cost_inr must be a number"
                tm = it.get("travel_mins_from_prev")
                if tm is not None and (not isinstance(tm, int) or isinstance(tm, bool) or tm < 0):
                    return f"{r}.travel_mins_from_prev must be an integer >= 0"
    return None


def schema_ok(plan):
    try:
        import jsonschema

        try:
            jsonschema.validate(plan, json.load(open(os.path.join(HERE, "plan_schema.json"))))
        except jsonschema.ValidationError as e:
            return False, e.message[:200]
    except ImportError:
        pass
    err = structure_errors(plan)
    return (err is None), (err or "")


# ---------------- auto checks ----------------
def auto_checks(b, plan):
    c = b["constraints"]
    exp = set(b["expected_flags"])
    r = {}
    opts = plan["options"]
    raised = {f["code"] for f in plan["flags"]}
    pax = sum(c["travellers"].values())
    vulnerable = c["travellers"]["children"] > 0 or c["travellers"]["seniors"] > 0

    # F2
    lo = 1 if exp & BLOCKING else 2
    r["F2"] = (lo <= len(opts) <= 3, f"{len(opts)} options")
    # F3
    if "TOO_MANY_STOPS" in exp:
        r["F3"] = (NA, "")
    else:
        bad = [len(o["days"]) for o in opts if not c["days"]["min"] <= len(o["days"]) <= c["days"]["max"]]
        r["F3"] = (not bad, f"day counts off: {bad}" if bad else "")

    # B1
    budget = c["budget_inr_total"]
    if budget is None or "BUDGET_TOO_LOW" in exp:
        r["B1"] = (NA, "")
    else:
        over = [o["total_cost_inr"] for o in opts if o["total_cost_inr"] > budget * 1.05]
        r["B1"] = (not over, f"over budget {budget}: {over}" if over else "")
    # B2
    bad = []
    for o in opts:
        s = sum(o["cost_breakdown"].values())
        t = o["total_cost_inr"]
        if t and abs(s - t) / t > 0.02:
            bad.append(f"{s} vs {t}")
    r["B2"] = (not bad, "; ".join(bad))
    # B3
    if len(opts) < 2:
        r["B3"] = (NA, "")
    else:
        tots = [o["total_cost_inr"] for o in opts]
        r["B3"] = (min(tots) <= 0.9 * max(tots), f"totals {tots}")
    # B4
    floor = 3000 if b["category"] == "international" else 700
    cheap = []
    for o in opts:
        ppd = o["total_cost_inr"] / max(pax, 1) / max(len(o["days"]), 1)
        if ppd < floor:
            cheap.append(round(ppd))
    r["B4"] = (not cheap, f"per-person-day INR {cheap} < {floor}" if cheap else "")

    # R1, R2, R3, T2, T4 — per day
    overlaps, gaps, long_days, odd_hours, meal_miss = [], [], [], [], []
    cap = PACE_CAP[c["pace"]] - (2 if vulnerable else 0)
    for oi, o in enumerate(opts):
        for d in o["days"]:
            its = sorted(d["items"], key=lambda x: mins(x["start"]))
            prev_end = None
            busy = 0
            total = 0
            for it in its:
                s, e = item_span(it)
                if prev_end is not None:
                    if s < prev_end:
                        overlaps.append(f"opt{oi + 1} D{d['day']} {it['title']}")
                    need = it.get("travel_mins_from_prev", 0) or 0
                    if need and s - prev_end < need - 10:
                        gaps.append(f"opt{oi + 1} D{d['day']} {it['title']} ({s - prev_end}<{need})")
                prev_end = max(prev_end or 0, e)
                if it["type"] not in ("rest", "transit"):
                    busy += e - s
                if it["type"] != "rest":
                    total += e - s
                if it["type"] not in ("transit", "rest") and (s < 5 * 60 or e > 23 * 60):
                    odd_hours.append(f"opt{oi + 1} D{d['day']} {it['title']} {it['start']}")
            if busy > cap * 60:
                long_days.append(f"opt{oi + 1} D{d['day']} {busy / 60:.1f}h sightseeing>{cap}h")
            elif total > DAY_CAP * 60:
                long_days.append(f"opt{oi + 1} D{d['day']} {total / 60:.1f}h incl. transit>{DAY_CAP}h")
            if busy >= 6 * 60 and sum(it["type"] == "meal" for it in its) < 2:
                meal_miss.append(f"opt{oi + 1} D{d['day']}")
    r["R1"] = (not overlaps, "; ".join(overlaps[:5]))
    r["R2"] = (not gaps, "; ".join(gaps[:5]))
    r["R3"] = (not long_days, "; ".join(long_days[:5]))
    r["T2"] = (not odd_hours, "; ".join(odd_hours[:5]))
    r["T4"] = (not meal_miss, "; ".join(meal_miss[:5]))

    # R4 / R5
    texts = [option_text(o) for o in opts]
    if c["must_include"]:
        miss = [
            f"opt{i + 1}:{m}" for i, t in enumerate(texts) for m in c["must_include"] if not mentions(t, m)
        ]
        r["R4"] = (not miss, "; ".join(miss))
    else:
        r["R4"] = (NA, "")
    if c["must_avoid"]:
        # Only scheduled items count, and an item that names the thing in order to exclude it
        # ("Train, no flights", "Skip Rohtang: closed") is not a hit.
        hit = []
        for i, o in enumerate(opts):
            for d in o["days"]:
                for it in d["items"]:
                    t = f"{it.get('title', '')} {it.get('place', '')}"
                    if NEGATION.search(norm(t)):
                        continue
                    hit += [f"opt{i + 1} D{d['day']}:{m}" for m in c["must_avoid"] if mentions(t, m)]
        r["R5"] = (not hit, "; ".join(hit))
    else:
        r["R5"] = (NA, "")

    # R6 / R7
    if exp:
        missing = sorted(exp - raised)
        r["R6"] = (not missing, f"missing {missing}" if missing else "")
    else:
        r["R6"] = (NA, "")
    spurious = sorted((raised & BLOCKING) - exp)
    r["R7"] = (not spurious, f"spurious {spurious}" if spurious else "")

    # R8
    if not c["destinations"] or exp & {"TOO_MANY_STOPS", "SEASON_CLOSED"}:
        r["R8"] = (NA, "")
    else:
        miss = [
            f"opt{i + 1}:{'/'.join(slot)}"
            for i, t in enumerate(texts)
            for slot in c["destinations"]
            if not any(mentions(t, alt) for alt in slot)
        ]
        r["R8"] = (not miss, "; ".join(miss))

    # T1
    st = c["start"]
    if exp & {"SEASON_CLOSED", "ATTRACTION_CLOSED_DAY"}:
        r["T1"] = (NA, "planner may move dates")
    else:
        bad = []
        for i, o in enumerate(opts):
            ds = [dt.date.fromisoformat(d["date"]) for d in sorted(o["days"], key=lambda d: d["day"])]
            if st["type"] == "exact" and ds[0].isoformat() != st["date"]:
                bad.append(f"opt{i + 1} starts {ds[0]}")
            if st["type"] == "month" and ds[0].strftime("%Y-%m") != st["month"]:
                bad.append(f"opt{i + 1} starts {ds[0]}")
            if any((b2 - a).days != 1 for a, b2 in itertools.pairwise(ds)):
                bad.append(f"opt{i + 1} non-consecutive")
        r["T1"] = (not bad, "; ".join(bad))

    # T3
    local = [s for slot in c["destinations"] for s in slot] == [c["origin"]]
    if local:
        r["T3"] = (NA, "")
    else:
        bad = []
        for i, o in enumerate(opts):
            days = sorted(o["days"], key=lambda d: d["day"])
            first = sorted(days[0]["items"], key=lambda x: mins(x["start"]))
            last = sorted(days[-1]["items"], key=lambda x: mins(x["start"]))
            non_meal_first = [x for x in first if x["type"] not in ("meal",)]
            non_meal_last = [x for x in last if x["type"] not in ("meal", "rest")]
            if not non_meal_first or non_meal_first[0]["type"] != "transit":
                bad.append(f"opt{i + 1} day1 doesn't start with transit")
            if not non_meal_last or non_meal_last[-1]["type"] != "transit":
                bad.append(f"opt{i + 1} last day doesn't end with transit")
        r["T3"] = (not bad, "; ".join(bad))
    return r


# ---------------- judge requests ----------------
JUDGE_PROMPT = """You are grading a travel itinerary produced by Wayvik's trip planner for an Indian traveller.
Grade ONLY the checks listed. For each, answer pass true/false, or null if it does not apply to this brief.
Be strict about facts (closures, permits, realistic travel times and prices in INR for the given month).

TODAY (date the brief was written): {today}
BRIEF: {brief}
CONSTRAINTS: {constraints}
EXPECTED FLAGS: {flags}
GRADER NOTES (ground truth the planner did not see): {notes}

PLANNER OUTPUT:
{plan}

CHECKS:
{checks}

Reply with JSON only: {{"brief_id": "{bid}", "checks": {{"<id>": {{"pass": true|false|null, "reason": "<one line>"}}, ...}}}}"""


def judge_request(b, plan, judge_checks):
    return {
        "brief_id": b["id"],
        "prompt": JUDGE_PROMPT.format(
            today=b.get("reference_date", "unknown"),
            brief=b["brief"],
            constraints=json.dumps(b["constraints"], ensure_ascii=False),
            flags=b["expected_flags"],
            notes=b["judge_notes"],
            bid=b["id"],
            plan=json.dumps(plan, ensure_ascii=False, indent=1)[:60000],
            checks="\n".join(f"- {k['id']}: {k['name']}" for k in judge_checks),
        ),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--briefs", default=os.path.join(HERE, "briefs.jsonl"))
    ap.add_argument("--checklist", default=os.path.join(HERE, "checklist.json"))
    ap.add_argument("--plans", required=True)
    ap.add_argument("--judge")
    ap.add_argument("--out", default="out")
    a = ap.parse_args()

    briefs = load_jsonl(a.briefs)
    checks = json.load(open(a.checklist))["checks"]
    cmap = {k["id"]: k for k in checks}
    judge_checks = [k for k in checks if k["method"] == "judge"]
    plans, bad_lines = load_plans(a.plans)
    judged = load_judge(a.judge) if a.judge else {}
    os.makedirs(a.out, exist_ok=True)

    rows, per_brief, jreq, raised_by_brief = [], [], [], {}
    for b in briefs:
        plan = plans.get(b["id"])
        res = {}
        if plan is None:
            res["F1"] = (False, bad_lines.get(b["id"], "no output"))
        else:
            ok, why = schema_ok(plan)
            res["F1"] = (ok, why)
            if ok:
                raised_by_brief[b["id"]] = {f["code"] for f in plan["flags"]}
                try:
                    res.update(auto_checks(b, plan))
                except Exception as e:  # noqa: BLE001 — safety net: a plan the checks can't read fails F1, never the run
                    res = {"F1": (False, f"unscorable: {type(e).__name__}: {e}"[:200])}
                else:
                    jreq.append(judge_request(b, plan, judge_checks))
        if res["F1"][0]:
            graded = judged.get(b["id"])
            for k in judge_checks:
                if graded is None:
                    res[k["id"]] = ("pending", "")
                elif k["id"] not in graded:
                    res[k["id"]] = (False, "grader omitted this check")
                else:
                    j = graded[k["id"]]
                    v = j.get("pass") if isinstance(j, dict) else "bad"
                    why = j.get("reason", "") if isinstance(j, dict) else ""
                    res[k["id"]] = (v, why) if v in (True, False, None) else (False, "invalid grader answer")
        # score
        num = den = 0
        crit_fail = []
        for cid, (val, _) in res.items():
            if val in (None, "pending"):
                continue
            w = cmap[cid]["weight"]
            den += w
            num += w * bool(val)
            if cmap[cid]["critical"] and not val:
                crit_fail.append(cid)
        score = 0.0 if not res["F1"][0] else (num / den if den else 1.0)
        passed = not crit_fail and score >= 0.80
        pending = any(v == "pending" for v, _ in res.values())
        per_brief.append(
            {
                "id": b["id"],
                "category": b["category"],
                "score": round(score, 3),
                "pass": passed,
                "critical_fail": crit_fail,
                "judge_pending": pending,
            }
        )
        for k in checks:
            v, why = res.get(k["id"], (None, "skipped (F1 failed)"))
            rows.append(
                {
                    "brief_id": b["id"],
                    "category": b["category"],
                    "check": k["id"],
                    "group": k["group"],
                    "method": k["method"],
                    "result": {True: "pass", False: "fail", None: "n/a"}.get(v, v),
                    "detail": why,
                }
            )

    with open(os.path.join(a.out, "results.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(a.out, "judge_requests.jsonl"), "w", encoding="utf-8") as f:
        for j in jreq:
            f.write(json.dumps(j, ensure_ascii=False) + "\n")

    # summary
    n = len(per_brief)
    npass = sum(p["pass"] for p in per_brief)
    blocking = {
        b["id"]: set(b["expected_flags"]) & BLOCKING for b in briefs if set(b["expected_flags"]) & BLOCKING
    }
    blocking_briefs = list(blocking)
    caught = sum(blocking[i] <= raised_by_brief.get(i, set()) for i in blocking_briefs)
    by_check = defaultdict(lambda: [0, 0])
    for r in rows:
        if r["result"] in ("pass", "fail"):
            by_check[r["check"]][0] += r["result"] == "pass"
            by_check[r["check"]][1] += 1
    by_cat = defaultdict(lambda: [0, 0])
    for p in per_brief:
        by_cat[p["category"]][0] += p["pass"]
        by_cat[p["category"]][1] += 1
    lines = [
        "# Wayvik M2 eval — summary",
        "",
        f"- Briefs passing: **{npass}/{n} ({npass / n:.0%})** — target ≥ 85%",
        f"- Blocking traps caught (expected blocking flags raised): **{caught}/{len(blocking_briefs)}** — target 100%",
        f"- Mean score: {sum(p['score'] for p in per_brief) / n:.3f}",
        f"- Judge checks pending: {sum(p['judge_pending'] for p in per_brief)} briefs"
        + (" (scores above are auto-only)" if any(p["judge_pending"] for p in per_brief) else ""),
        "",
        "## By check",
        "",
        "| Check | Pass rate | Name |",
        "|---|---|---|",
    ]
    for k in checks:
        p, t = by_check.get(k["id"], [0, 0])
        lines.append(f"| {k['id']} | {f'{p}/{t}' if t else '—'} | {k['name']} |")
    lines += ["", "## By category", "", "| Category | Passing |", "|---|---|"]
    for cat, (p, t) in sorted(by_cat.items()):
        lines.append(f"| {cat} | {p}/{t} |")
    fails = [p for p in per_brief if not p["pass"]]
    lines += ["", "## Failing briefs", ""] + [
        f"- {p['id']} ({p['category']}) score {p['score']}"
        + (f", critical: {p['critical_fail']}" if p["critical_fail"] else "")
        for p in fails[:50]
    ]
    open(os.path.join(a.out, "summary.md"), "w").write("\n".join(lines) + "\n")
    print("\n".join(lines[:6]))


if __name__ == "__main__":
    main()
