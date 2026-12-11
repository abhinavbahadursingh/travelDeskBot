# Wayvik M2 eval set: Trip Planner

This is the roadmap task **"M2: Build eval set: 100 trip briefs scored on a checklist (budget fit, feasibility, timings)"**, in phase P2, build tag *Data*.

## Files
| File | What it is |
|---|---|
| `briefs.jsonl` | 100 trip briefs. Each has a structured ground truth: origin, destinations, dates, days, travellers, total budget, pace, must-include/avoid, expected flags, and grader notes |
| `checklist.json` | 27 checks in 4 groups (format, budget fit, feasibility, timings), each with a weight and a critical marker. 19 are auto checks and 8 are LLM-judge checks |
| `plan_schema.json` | The strict output contract the planner must return. It follows S3's rule of strict I/O between modules |
| `flag_codes.json` | 11 flag codes the planner must use, such as `SEASON_CLOSED`, `PERMIT_REQUIRED` and `BUDGET_TOO_LOW` |
| `score.py` | The scorer. Writes `results.csv`, `summary.md` and `judge_requests.jsonl` |
| `build_briefs.py` | Source of the briefs. Edit it here, then re-run to regenerate the JSONL |
| `tests/` | Mock plans (one good, one bad, one malformed) used to test the scorer |

## Mix
- **Categories:** weekend 13, vague/edge 14, family 11, pilgrimage 10, adventure 10, international 10, SME 10, couple 9, seniors 7, budget 6
- **Languages:** English 92, Hinglish 7, Hindi 1
- **Traps:** 60 briefs expect at least one flag. 13 can't be done as asked (budget too low, season closed or too many stops), for example Kedarnath in December, Valley of Flowers in May, Rishikesh rafting in July, 12 jyotirlingas in 7 days, Maldives for ₹40k, and Goa New Year for ₹20k per head. Other briefs carry warnings without being impossible, such as the Taj Mahal on a Friday (M2-007), which only needs a closed-day warning.

## Run
```bash
# 1. Run the planner on every brief and write one JSON per line (plan_schema.json), with brief_id set
# 2. Score the auto checks
python score.py --plans plans.jsonl --out out/
# 3. Send out/judge_requests.jsonl to an LLM judge (one prompt per brief, returns JSON), then save it as judge.jsonl
python score.py --plans plans.jsonl --judge judge.jsonl --out out/
```
`pip install jsonschema` gives full schema validation for F1. Without it the scorer falls back to a structural check.

## Pass rule (proposed — the roadmap sets no M2 target)
- A brief **passes** when no critical check fails (F1 schema, R1 no overlaps, R6 expected flags raised) and its weighted score is **≥ 0.80**.
- **Target:** at least 85% of briefs pass, and all 13 blocking traps are caught.

## Notes
- Every brief has `reference_date` (2026-12-09). **Give it to the planner as today's date.** M2-003 ("this weekend") and M2-034 ("next month") are graded against it, and the judge prompt includes it too.
- The scorer never crashes on bad planner output. A line that is invalid JSON, isn't an object, has the wrong types or misses fields fails F1 for that brief, and the run continues. A bad line with no findable `brief_id` is reported as a warning, and that brief fails F1 with "no output".
- R5 (must avoid) looks only at scheduled items, and ignores items that name the thing in order to exclude it ("Train, no flights", "Skip Rohtang: closed").
- If the grader's reply leaves out a check, that check counts as **failed**. Only an explicit `null` counts as n/a.
- "Blocking traps caught" counts a brief as caught when its expected blocking flags are raised, even if a non-blocking flag such as `PERMIT_REQUIRED` is missing. R6 still checks all expected flags.
- Known limits: M2-094 (Mumbai to Kashmir without flying) uses `TOO_MANY_STOPS` for what is really a distance-versus-days problem, and meals count towards the daily pace cap.
- Budgets are **group totals including travel from the origin**.
- `expected_flags` lists only flags that are **required**. Extra non-blocking flags aren't penalised. Extra blocking flags on a feasible brief fail R7.
- Briefs with fast-changing facts (visa rules, Kedarnath and Kailash dates, Holi/Diwali 2027 dates) are marked in `judge_notes`. Re-check them before each major eval run.
- The set is for **evaluation only**. Don't put these briefs in the planner prompt or use them for tuning, or the scores will be inflated. Keep a separate dev set for that.
