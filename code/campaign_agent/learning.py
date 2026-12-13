"""Learning from feedback.

`main.py --sample --learn` runs the agent on the 37 worked samples, then:
  1. scores each plan against the worked plan (allocations, unallocated budget, tests/creative asked for),
  2. sends the mistakes, with the agent's own tool trail, to the model and asks for a short list of
     GENERAL lessons (no case IDs, no case-specific numbers), merged with the lessons it already has,
  3. writes them to code/memory/lessons.md, which the agent loads into its instructions on every later run,
  4. appends the score and lesson count to code/memory/learning_log.md.

Only the public worked samples are used; scored requests never feed back into lessons.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from .agent_loop import LESSONS_FILE

DATASET = Path(__file__).resolve().parents[2] / "dataset"
LOG_FILE = LESSONS_FILE.parent / "learning_log.md"

LESSON_SCHEMA = {"type": "object", "properties": {"lessons": {"type": "array", "items": {"type": "string"}}},
                 "required": ["lessons"], "additionalProperties": False}


def _alloc_key(allocs: list) -> list:
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in allocs)


def score(rows: dict, reqs: list) -> tuple[int, int, list[dict]]:
    gold = {r["case_id"]: r for r in csv.DictReader(open(DATASET / "sample_output.csv", encoding="utf-8"))}
    exact, mistakes = 0, []
    for req in reqs:
        cid = req["case_id"]
        mine, g = rows[cid], gold.get(cid)
        if g is None:
            continue
        ma, ga = _alloc_key(json.loads(mine["allocations_json"])), _alloc_key(json.loads(g["allocations_json"]))
        same_alloc = ma == ga and abs(float(mine["unallocated_budget_usd"]) - float(g["unallocated_budget_usd"])) < 0.01
        g_tests = [c for c in json.loads(g["comparisons_json"]) if c.get("status") == "proposed"]
        m_tests = [c for c in json.loads(mine["comparisons_json"]) if c.get("status") == "proposed"]
        g_cr, m_cr = json.loads(g["creative_recommendations_json"]), json.loads(mine["creative_recommendations_json"])
        issues = []
        if not same_alloc:
            issues.append(f"allocation differs: agent {ma} unallocated {mine['unallocated_budget_usd']}; "
                          f"worked plan {ga} unallocated {g['unallocated_budget_usd']}")
        if bool(g_tests) != bool(m_tests):
            issues.append(f"proposed test: worked plan {'has one' if g_tests else 'has none'}, agent "
                          f"{'has one' if m_tests else 'has none'}")
        if bool(g_cr) != bool(m_cr):
            issues.append(f"creative recommendation: worked plan {'has one' if g_cr else 'has none'}, agent "
                          f"{'has one' if m_cr else 'has none'}")
        exact += same_alloc
        if issues:
            mistakes.append({"case_id": cid, "question": req["question"][:600], "issues": issues,
                             "agent_rationale": mine["rationale"], "worked_rationale": g["rationale"]})
    return exact, len(reqs), mistakes


def learn_from_samples(agent, rows: dict, traces: dict, reqs: list) -> None:
    exact, n, mistakes = score(rows, reqs)
    print(f"learning: allocations exact {exact}/{n}; {len(mistakes)} case(s) with differences")
    for m in mistakes:
        t = traces.get(m["case_id"], {})
        steps = (t.get("agent") or {}).get("transcript") or []
        m["agent_tool_trail"] = [c["tool"] for s in steps for c in s.get("tool_calls", [])]
        m["critic_feedback"] = [c["result"][:300] for s in steps for c in s.get("tool_calls", [])
                                if c["tool"] in ("check_plan", "submit_plan")][-2:]

    old = LESSONS_FILE.read_text(encoding="utf-8") if LESSONS_FILE.exists() else ""
    new_lessons = None
    if mistakes:
        prompt = (
            "You are improving a marketing budget agent. Below are its current lessons and the cases where its "
            "plan differed from the worked answer, with its tool trail and critic feedback. Write the updated "
            "list of lessons: at most 10 short, general, actionable rules that would have prevented these "
            "mistakes on new cases. Keep useful existing lessons, merge duplicates, drop ones that are wrong. "
            "No case IDs, ad IDs, scope IDs or case-specific numbers. Do not restate the rules the agent already "
            "follows unless the mistakes show it misapplies them.\n\n"
            f"CURRENT LESSONS\n{old or '(none)'}\n\nMISTAKES\n{json.dumps(mistakes, ensure_ascii=False)[:60000]}")
        resp = agent.client.messages.create(
            model=agent.model, max_tokens=2000, messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": LESSON_SCHEMA}, "effort": "medium"})
        from .agent_loop import _usage
        agent.meter.add(agent.model, _usage(resp), cached=False)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        new_lessons = [l.strip() for l in json.loads(text[text.find("{"): text.rfind("}") + 1])["lessons"] if l.strip()]
        LESSONS_FILE.parent.mkdir(parents=True, exist_ok=True)
        LESSONS_FILE.write_text("\n".join(f"- {l}" for l in new_lessons[:10]) + "\n", encoding="utf-8")
        print(f"learning: wrote {len(new_lessons[:10])} lessons to {LESSONS_FILE.relative_to(LESSONS_FILE.parents[2])}")

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"\n## {stamp} - model {agent.model}, effort {agent.effort}\n"
                f"- allocations exact vs worked plans: {exact}/{n}\n"
                f"- cases with differences: {len(mistakes)}"
                + (f" ({', '.join(m['case_id'] for m in mistakes)})" if mistakes else "") + "\n"
                + (f"- lessons now: {len(new_lessons[:10])}\n" if new_lessons is not None else "- lessons unchanged\n"))
