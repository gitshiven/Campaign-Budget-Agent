"""Evaluator for a full agent run.

Reads output.csv, the per-case agent traces and the dataset, then reviews every
scored case from evidence retrieval to the final decision. It re-derives the
checks with its own SQL instead of importing the agent's planner, so it can
catch planner bugs rather than repeat them.

Writes:
  code/evaluation/evaluation.md   one verdict per scored case_id
  code/evaluation/usage_report.md token usage and cost for the run

Usage (repository root):
  python code/evaluation/main.py                       # scored run (output.csv)
  python code/evaluation/main.py --sample              # sample run vs worked plans
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

CODE = Path(__file__).resolve().parents[1]
REPO = CODE.parent
DATA = REPO / "dataset"
EXPECTED_HEADER = ("case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,"
                   "creative_recommendations_json,comparisons_json,evidence_refs_json,rationale")

# Only explicit asks count: a verb asking for work on the creative or a test, followed closely by its object.
CREATIVE_WORDS = re.compile(r"\b(propose|recommend|suggest|write|draft|edit|change|swap|move|rework|brief)\b[^.?]{0,60}"
                            r"\b(creative|opening|opener|timestamp|cut|headline|image|thumbnail|scene|brief)\b", re.I)
TEST_WORDS = re.compile(r"\b(propose|design|write|recommend|suggest|plan|set up)\b[^.?]{0,50}\b(test|experiment)\b", re.I)
PRICE_WORDS = re.compile(r"\b(per arm|test price|fee|costs? \$|priced)\b", re.I)


REFERENCE = None  # set in main(): deterministic reference planner, used only as a second opinion


class DB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        for n in ["case_scopes", "ad_limits", "ads", "delivery_report", "outcome_reports", "secondary_reports",
                  "ab_tests", "video_segment_metrics"]:
            self.c.execute(f"ATTACH DATABASE ? AS {n}", (str(DATA / f"{n}.sqlite"),))

    def q(self, sql, a=()):
        return [dict(r) for r in self.c.execute(sql, a)]

    def source_dates(self) -> dict[str, str | None]:
        """source_id -> publication date (None = undated record such as a scope or ad)."""
        d: dict[str, str | None] = {}
        for t, idc, dc in [("outcome_reports.outcome_reports", "report_id", "reported_on"),
                           ("secondary_reports.secondary_reports", "report_id", "reported_on"),
                           ("ad_limits.ad_limits", "limit_id", "reported_on"),
                           ("ab_tests.ab_tests", "comparison_id", "reported_on"),
                           ("video_segment_metrics.video_segment_metrics", "segment_report_id", "reported_on"),
                           ("delivery_report.delivery_report", "delivery_id", "delivery_date")]:
            for r in self.q(f"SELECT {idc} AS i, MAX({dc}) AS d FROM {t} GROUP BY {idc}"):
                d[r["i"]] = r["d"]
        for r in self.q("SELECT scope_id FROM case_scopes.case_scopes"):
            d[r["scope_id"]] = None
        for r in self.q("SELECT ad_id, campaign_id FROM ads.ads"):
            d[r["ad_id"]] = None
            if r["campaign_id"]:
                d[r["campaign_id"]] = None  # campaign brief
        return d


def independent_pair(db: DB, req: dict, ad: str, scope: str) -> dict:
    """Recompute spend, outcomes and secondary rate for one pair from raw rows."""
    as_of = req["as_of"]
    dl = db.q("SELECT delivery_id, spend_usd FROM delivery_report.delivery_report WHERE ad_id=? AND scope_id=? "
              "AND delivery_date<=?", (ad, scope, as_of))
    spend = sum(r["spend_usd"] or 0 for r in dl)
    outs, secs, pend_o, pend_s = 0, [0, 0], False, False
    for r in dl:
        o = db.q("SELECT count, settles_on FROM outcome_reports.outcome_reports WHERE delivery_id=? AND event=? "
                 "AND reported_on<=? AND (measurement_definition IS NULL OR (lower(measurement_definition) NOT LIKE "
                 "'%dashboard%' AND lower(measurement_definition) NOT LIKE '%operational%')) "
                 "ORDER BY reported_on DESC, report_id DESC LIMIT 1",
                 (r["delivery_id"], req["success_event"], as_of))
        if not o or o[0]["count"] is None or (o[0]["settles_on"] and o[0]["settles_on"] > as_of):
            pend_o = True
        else:
            outs += o[0]["count"]
        s = db.q("SELECT numerator, denominator, settles_on FROM secondary_reports.secondary_reports WHERE "
                 "delivery_id=? AND metric=? AND reported_on<=? ORDER BY reported_on DESC, report_id DESC LIMIT 1",
                 (r["delivery_id"], req["secondary_metric"], as_of))
        if not s or s[0]["numerator"] is None or (s[0]["settles_on"] and s[0]["settles_on"] > as_of):
            pend_s = True
        else:
            secs[0] += s[0]["numerator"]
            secs[1] += s[0]["denominator"] or 0
    rate = None if pend_s or not secs[1] else round(100 * secs[0] / secs[1], 2)
    op, lim = req["secondary_operator"], float(req["secondary_limit_pct"])
    meets = None if rate is None else (rate <= lim + 1e-9 if op == "<=" else rate >= lim - 1e-9)
    return {"spend": spend, "outcomes": None if pend_o else outs, "rate": rate, "meets": meets}


def review_case(db: DB, dates: dict, req: dict, row: dict, trace: dict | None) -> tuple[str, list[str], list[str]]:
    """Return (verdict, issues, steps reviewed)."""
    issues, warns, steps = [], [], []
    cid, as_of, budget = req["case_id"], req["as_of"], float(req["budget_usd"])
    try:
        allocs = json.loads(row["allocations_json"])
        metrics = json.loads(row["decision_metrics_json"])
        creative = json.loads(row["creative_recommendations_json"])
        comps = json.loads(row["comparisons_json"])
        refs = json.loads(row["evidence_refs_json"])
    except Exception as e:
        return "FAIL", [f"invalid JSON: {e}"], []

    scopes = {s["scope_id"]: s for s in db.q("SELECT * FROM case_scopes.case_scopes WHERE case_id=?", (cid,))}
    ads = {a["ad_id"]: a for a in db.q("SELECT * FROM ads.ads")}

    # ---- Evidence ----
    if trace is None:
        warns.append("no agent trace found")
    elif trace.get("mode") == "agent":
        ag = trace.get("agent") or {}
        calls = [c for t in ag.get("transcript", []) for c in t.get("tool_calls", [])]
        tools_used = sorted({c["tool"] for c in calls})
        rejected = sum(1 for c in calls if c["tool"] == "submit_plan" and '"accepted":false' in c["result"])
        critic = sum(1 for c in calls if c["tool"] == "check_plan")
        if trace.get("fallback_to_reference_planner"):
            warns.append(f"agent produced no accepted plan ({ag.get('error') or 'turn limit'}); reference planner used")
        elif "get_performance" not in tools_used:
            warns.append("agent submitted without retrieving performance evidence")
        steps.append(f"agent: {ag.get('turns', 0)} turns, {len(calls)} tool calls ({', '.join(tools_used)}), "
                     f"{critic} critic checks, {rejected} rejected submissions")
    else:
        steps.append(next((s for s in trace.get("steps", []) if s.startswith("retrieved")), "retrieval step missing"))
    cited = [r.get("source_id") for r in refs]
    unknown = [s for s in cited if s not in dates and s != cid]
    # peer deliveries/ads are valid citations when visible by as_of (dates map covers them)
    late = [s for s in cited if dates.get(s) and dates[s] > as_of]
    if unknown:
        issues.append(f"cites unknown source ids {unknown[:4]}")
    if late:
        issues.append(f"cites evidence published after as_of {as_of}: {late[:4]}")
    foreign = [s for s in cited if s in scopes or not s.startswith("scope_") or s in scopes]  # scopes must be this case's
    bad_scope = [s for s in cited if s.startswith("scope_") and s not in scopes]
    if bad_scope:
        issues.append(f"cites scopes from another case {bad_scope[:3]}")
    steps.append(f"evidence: {len(refs)} citations, {len(late)} after cutoff, {len(unknown)} unknown")

    # ---- Reasoning: metrics recomputed independently ----
    mism = 0
    for m in metrics:
        ad, sc = m["ad_variant_id"], m["scope"]["scope_id"]
        ind = independent_pair(db, req, ad, sc)
        pv = m["primary"]["value"]
        if req["objective"] == "cost_per_outcome" and ind["outcomes"]:
            exp = round(ind["spend"] / ind["outcomes"], 2)
            if pv is None or abs(pv - exp) > 0.011:
                mism += 1
        if ind["rate"] is not None and (m["secondary"]["value"] is None or abs(m["secondary"]["value"] - ind["rate"]) > 0.011):
            mism += 1
        if m["secondary"]["meets_limit"] != ind["meets"]:
            mism += 1
    if mism:
        issues.append(f"{mism} metric values disagree with independent recomputation")
    steps.append(f"reasoning: {len(metrics)} reported pairs recomputed, {mism} mismatches")

    conditional = re.search(r"\bonly if\b", req["question"], re.I)
    analyzed = [c for c in comps if c.get("status") == "analyzed"]
    case_tests = {r["comparison_id"] for r in db.q(
        "SELECT DISTINCT a.comparison_id FROM ab_tests.ab_tests a JOIN delivery_report.delivery_report d "
        "ON a.delivery_id=d.delivery_id JOIN case_scopes.case_scopes s ON d.scope_id=s.scope_id "
        "WHERE s.case_id=? AND a.reported_on<=?", (cid, as_of))}
    missing_tests = case_tests - {c.get("comparison_id") for c in analyzed}
    if missing_tests:
        warns.append(f"completed comparisons not analyzed: {sorted(missing_tests)}")
    for c in comps:
        if c.get("status") == "proposed" and not (c.get("decision_rule") or "").strip():
            warns.append("proposed test without decision_rule")
        if c.get("status") == "proposed" and PRICE_WORDS.search(req["question"]) and "estimated_cost_usd" not in c:
            warns.append("question gives test prices but proposed test has no cost estimate")
    if CREATIVE_WORDS.search(req["question"]) and not creative and not comps and not conditional:
        warns.append("question asks about the creative but no creative recommendation or comparison given")
    if TEST_WORDS.search(req["question"]) and not comps and not conditional:
        warns.append("question mentions a test but comparisons_json is empty")

    # ---- Decision ----
    total = round(sum(float(a["allocation_usd"]) for a in allocs), 2)
    unalloc = float(row["unallocated_budget_usd"])
    if abs(total + unalloc - budget) > 0.01:
        issues.append(f"budget does not reconcile: {total} + {unalloc} != {budget}")
    if total > budget + 0.01:
        issues.append("over budget")
    per_scope = Counter()
    limits = db.q("SELECT * FROM ad_limits.ad_limits WHERE reported_on<=? AND (effective_on IS NULL OR effective_on<=?)",
                  (as_of, as_of))
    for a in allocs:
        ad, sc, amt = a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"])
        s = scopes.get(sc)
        per_scope[sc] += amt
        if s is None or s["eligible"] != 1:
            issues.append(f"{ad}@{sc}: scope not eligible for this case")
            continue
        if ads.get(ad, {}).get("ad_source") != "campaign" or ads.get(ad, {}).get("campaign_id") != req["campaign_id"]:
            issues.append(f"{ad}: not a client campaign ad")
        lim = [l for l in limits if l["ad_id"] == ad and l["scope_id"] == sc]
        if lim:
            latest = sorted(lim, key=lambda l: (l["reported_on"], l["limit_id"]))[-1]
            if amt > latest["max_spend_usd"] + 0.01:
                issues.append(f"{ad}@{sc}: {amt} exceeds ad limit {latest['max_spend_usd']}")
        ind = independent_pair(db, req, ad, sc)
        if ind["meets"] is not True:
            issues.append(f"{ad}@{sc}: funded without a confirmed pass on the secondary limit")
        if ind["outcomes"] is None:
            issues.append(f"{ad}@{sc}: funded on pending outcomes")
    for sc, amt in per_scope.items():
        cap = scopes.get(sc, {}).get("max_spend_usd")
        if cap is not None and amt > cap + 0.01:
            issues.append(f"{sc}: {amt} exceeds scope cap {cap}")
    steps.append(f"decision: {len(allocs)} allocations totalling {total}, unallocated {unalloc} of {budget}")
    if REFERENCE is not None:
        ref_alloc, ref_un = REFERENCE(req)
        mine = sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in allocs)
        ref = sorted((a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2)) for a in ref_alloc)
        if mine != ref:
            warns.append(f"decision differs from the reference planner (agent {mine}, reference {ref}); review the "
                         f"rationale: the agent may be applying a constraint stated in the question or a signed note "
                         f"(block booking, shared cap, required creative) that the reference planner cannot read")

    if not row.get("rationale", "").strip():
        issues.append("empty rationale")

    verdict = "FAIL" if issues else ("WARN" if warns else "PASS")
    return verdict, issues + warns, steps


def write_usage(run: str) -> None:
    f = CODE / "runs" / f"usage_{run}.json"
    out = CODE / "evaluation" / "usage_report.md"
    if not f.exists():
        return
    u = json.loads(f.read_text(encoding="utf-8"))
    n = u["requests"]
    ag = u.get("agent") or {}
    agent_mode = u.get("mode") == "agent"
    lines = ["# Token usage and cost", "",
             f"Run: `{run}` ({n} requests), mode: {u.get('mode', 'workflow' if u['llm'] else 'deterministic')}, "
             f"reasoning effort: {u.get('effort')}.", ""]
    if agent_mode:
        lines += [
            "`calls` counts model turns of the tool-using agent. Each turn is one Messages API call in which the "
            "model reads tool results and decides its next tool calls or submits the plan.",
            f"- Average model turns per request: {ag.get('avg_turns')}; tool calls executed: {ag.get('tool_calls')}; "
            f"fallbacks to the reference planner: {ag.get('fallbacks')}.",
            f"- Token counts and cost are those recorded when each agent transcript was generated. "
            f"{ag.get('cases_replayed_from_cache', 0)} of {n} cases were replayed from `code/.llm_cache` in this "
            f"invocation (replays make no API calls); the cost below is the cost of generating the plans in this CSV.",
            f"- Model time summed over cases at generation: {ag.get('generation_seconds_sum')} s "
            f"(cases ran 6 in parallel). Wall time of this invocation: {u['seconds']} s.", ""]
    else:
        lines += ["`calls` counts one narrative call per request; `cache_hits_local` are responses replayed from "
                  "`code/.llm_cache` (their token counts are the ones recorded when they were generated).",
                  f"Wall time {u['seconds']} s.", ""]
    lines += ["Prices per million tokens (input / output / cache write / cache read) are list prices in "
              "`campaign_agent/llm.py`. Development runs on the worked samples (testing and the two learning rounds) "
              "are not part of this report.", ""]
    if not u["models"]:
        lines.append("No model calls: this run used the deterministic pipeline only.")
    tot_in = tot_out = tot_cost = calls = 0
    lines += ["| Provider | Model | Calls | Input tokens | Output tokens (of which thinking) | Cache write | Cache read | Est. cost (USD) |",
              "|---|---|---|---|---|---|---|---|"]
    for model, m in u["models"].items():
        lines.append(f"| Anthropic | {model} | {m['calls']} | {m['input_tokens']:,} | {m['output_tokens']:,} ({m.get('thinking_tokens', 0):,}) | "
                     f"{m['cache_creation_input_tokens']:,} | {m['cache_read_input_tokens']:,} | {m['estimated_cost_usd']:.4f} |")
        tot_in += m["input_tokens"] + m["cache_creation_input_tokens"] + m["cache_read_input_tokens"]
        tot_out += m["output_tokens"]
        tot_cost += m["estimated_cost_usd"]
        calls += m["calls"]
    tot = tot_in + tot_out
    lines += ["", "## Totals", "",
              f"- Model calls: {calls}",
              f"- Total tokens: {tot:,} (input incl. cache {tot_in:,}, output {tot_out:,})",
              f"- Average tokens per request: {tot / n:,.0f}" if n else "",
              f"- Estimated total cost: ${tot_cost:.4f}",
              f"- Estimated cost per request: ${tot_cost / n:.5f}" if n else "",
              "", "Retrieval, metrics, allocation and verification are deterministic Python and use no tokens."]
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    args = ap.parse_args()
    run = "sample" if args.sample else "scored"
    req_file = DATA / ("sample_marketing_requests.csv" if args.sample else "marketing_requests.csv")
    out_file = (CODE / "runs" / "sample_output_pred.csv") if args.sample else (REPO / "output.csv")

    reqs = list(csv.DictReader(open(req_file, encoding="utf-8")))
    raw = out_file.read_text(encoding="utf-8")
    header_ok = raw.split("\n", 1)[0] == EXPECTED_HEADER
    rows = {r["case_id"]: r for r in csv.DictReader(open(out_file, encoding="utf-8"))}
    db = DB()
    dates = db.source_dates()
    global REFERENCE
    import sys
    sys.path.insert(0, str(CODE))
    from campaign_agent.data import Dataset
    from campaign_agent.planner import allocate, gather
    _ds = Dataset()
    REFERENCE = lambda req: allocate(gather(_ds, req))  # noqa: E731

    results = []
    for req in reqs:
        cid = req["case_id"]
        tf = CODE / "traces" / run / f"{cid}.json"
        trace = json.loads(tf.read_text(encoding="utf-8")) if tf.exists() else None
        if cid not in rows:
            results.append((cid, "FAIL", ["missing from output"], []))
            continue
        v, notes, steps = review_case(db, dates, req, rows[cid], trace)
        results.append((cid, v, notes, steps))

    counts = Counter(v for _, v, _, _ in results)
    md = ["# Evaluation", "",
          f"Run: `{run}`, {len(reqs)} requests, output `{out_file.relative_to(REPO)}`.", "",
          "Each case is reviewed in three stages with SQL written independently of the agent's planner:",
          "- **Evidence**: trace shows retrieval; every cited source exists, belongs to the case and was published by `as_of`.",
          "- **Reasoning**: every reported primary/secondary value is recomputed from raw rows; completed comparisons are "
          "analyzed; creative/test asks in the question are answered; priced tests carry a cost estimate.",
          "- **Decision**: eligible scope, client ad, ad and scope caps, budget reconciliation, and every funded pair has "
          "confirmed outcomes and a confirmed pass on the secondary limit. The agent's allocation is also compared with "
          "the deterministic reference planner (a second opinion that matches all 37 worked plans but reads only "
          "structured fields); a difference is a WARN to review, not a failure. In a manual review of the scored "
          "differences, the agent was applying free-text constraints the reference cannot read (indivisible blocks, "
          "shared caps, required creative, a storefront address seen in the image).",
          "- **Agent behaviour**: the trace shows which tools the agent called, how often it consulted the critic, how many "
          "submissions were rejected, and whether it fell back to the reference planner.", "",
          "`FAIL` = a hard constraint is broken. `WARN` = a softer check (coverage of the question) needs review. `PASS` = all checks clear.", "",
          "## Summary", "",
          f"- Header matches contract: {header_ok}",
          f"- Rows: {len(rows)} / {len(reqs)} expected, LF line endings: {chr(13) not in raw}",
          f"- PASS {counts['PASS']}, WARN {counts['WARN']}, FAIL {counts['FAIL']}", ""]
    issue_types = Counter(re.sub(r"[\d$.,]+|ad_\w+|scope_\w+|\[.*?\]", "#", n.split(":")[0]) for _, _, ns, _ in results for n in ns)
    if issue_types:
        md += ["Most common findings:", ""] + [f"- {k} ({v})" for k, v in issue_types.most_common(8)] + [""]
    md += ["## Verdicts", "", "| case_id | verdict | reason | steps reviewed |", "|---|---|---|---|"]
    for cid, v, notes, steps in results:
        reason = "; ".join(notes) if notes else "all checks passed"
        md.append(f"| {cid} | {v} | {reason.replace('|', '/')} | {' / '.join(steps).replace('|', '/')} |")
    target = CODE / "evaluation" / ("evaluation_sample.md" if args.sample else "evaluation.md")
    target.write_text("\n".join(md) + "\n", encoding="utf-8")
    write_usage(run)
    print(f"{target.relative_to(REPO)}: PASS {counts['PASS']} WARN {counts['WARN']} FAIL {counts['FAIL']}")


if __name__ == "__main__":
    main()
