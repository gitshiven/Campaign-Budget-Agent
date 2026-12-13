"""The agent: an LLM that investigates a request with tools, decides the plan, critiques it and submits it.

Loop per request:
  1. The model receives the request and the tool list (no data yet).
  2. It decides which tools to call (it may call several in one turn), reads the results,
     and keeps investigating until it is ready.
  3. It drafts allocations and calls check_plan (the critic) to catch rule breaks and missed
     better options, revises, then calls submit_plan with the plan and its explanation.
  4. submit_plan rejects plans that break a hard rule; the model must fix and resubmit.
  5. If the model never produces an accepted plan within the turn limit, the case falls back to
     the deterministic reference planner and the trace records why.

Lessons learned from feedback on the worked samples (code/memory/lessons.md, written by
`main.py --sample --learn`) are loaded into the system prompt, so the agent improves between runs.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from . import writer as W
from .agent import _default_rule
from .llm import CACHE_DIR, PRICES, UsageMeter  # noqa: F401  (PRICES re-exported for reports)
from .planner import _clean
from .tools import TOOL_SPECS, CaseTools

CODE_DIR = Path(__file__).resolve().parents[1]
LESSONS_FILE = CODE_DIR / "memory" / "lessons.md"

AGENT_PROMPT = """You are a marketing budget agent at an agency. For one client request you decide which ads to fund,
in which placements (scopes), and how to split the budget; you may also recommend a creative edit or a test.
You work like a careful analyst: investigate with your tools, decide, check your plan, then submit it.

How to work
- Start with get_case_overview, then get_performance. Investigate whatever else the question needs:
  report history for pending or superseded results, A/B comparisons, video segments, the creative itself
  (inspect_creative) when the question depends on what viewers saw, peer evidence when the question mentions
  a competitor or a reference delivery. Call independent tools in the same turn.
- Draft allocations, call check_plan, act on its violations and hints, then call submit_plan.

The client's rules (hard)
- Fund only eligible client scopes and the client's own campaign ads. Peer ads are benchmarks and idea sources,
  never funded.
- Evidence published after as_of does not exist. A pending or unavailable result cannot justify spend: an ad needs
  confirmed qualifying outcomes and a confirmed pass on the secondary limit (with the request's operator).
- Respect every cap: an ad-specific limit caps that ad in that scope; a scope cap is shared by all ads in the scope.
- Never exceed the budget. Spend the evidence cannot support stays unallocated.
- Objective: cost_per_outcome = fund the cheapest qualifying ads first; net_value = highest net value per dollar
  first; max_confirmed_outcomes = most confirmed outcomes first. When the best ad in a scope hits its own limit,
  the rest of that scope's cap can go to the next-best passing ad.
- Full-budget reservation requests: book at most one reservation, at its full price, only if its projected net
  value is positive (get_performance gives the projections).

What to submit (submit_plan)
- allocations: [{ad_variant_id, scope_id, allocation_usd}]
- rationale: at most 55 words, plain language for the client, decision first, then the one or two numbers that
  justify it; answer every explicit ask (rankings, gaps, thresholds, what-ifs, why something cannot be funded).
  Name markets and creatives in words, not IDs. Only numbers from tool results or simple arithmetic on them.
- comparison_findings: one per completed comparison (what changed, each arm's primary and secondary with counts,
  which arm met the limit, whether it changes the plan). Credit an element only when the design isolates it.
- creative_recommendations: only when the question asks to change, edit, test or write creative. Cite the
  timestamp, image detail or exact copy line (reference) and the source_id. A new creative brief describes the
  scene or image, the headline or copy, and the CTA. Never a "run as is" recommendation.
- proposed_tests: when the question asks for a test or more evidence would change the decision; arms, what
  varies, what stays fixed, and a decision_rule ("Switch if ... and <secondary> stays <op> <limit> after both arms
  settle"). With prices or a per-arm minimum: estimated_cost_usd (arms + fees), available_for_test_usd (budget
  left after your rollout), fits_budget; fits_deadline when a date is given. If the question makes a test
  conditional, check the condition and propose nothing when it is not met.
- evidence: the sources your reasoning used beyond the metric reports (brief, limits, segments, creative, peer
  deliveries, comparisons), each with a one-line detail.
Keep strings short and concrete."""


class CampaignAgent:
    def __init__(self, model: str | None = None, effort: str | None = None, max_turns: int = 12,
                 max_tokens: int = 6000):
        import anthropic
        self.client = anthropic.Anthropic()
        self.model = model or os.environ.get("ORCH_MODEL", "claude-sonnet-5-5")
        self.effort = (effort or os.environ.get("ORCH_EFFORT", "low")).lower()
        self.max_turns = max_turns
        self.max_tokens = max_tokens
        self.meter = UsageMeter()
        self.failures: list[str] = []
        self.lessons = LESSONS_FILE.read_text(encoding="utf-8").strip() if LESSONS_FILE.exists() else ""
        self.system = AGENT_PROMPT + (f"\n\nLessons learned from feedback on worked examples\n{self.lessons}"
                                      if self.lessons else "")
        CACHE_DIR.mkdir(exist_ok=True)

    # ------------------------------------------------------------ public
    def run(self, tools: CaseTools) -> dict:
        """Run the agent on one case. Returns {"plan": submitted plan or None, "transcript": [...], ...}."""
        req = tools.req
        key = hashlib.sha256(json.dumps([self.model, self.effort, self.system, TOOL_SPECS, _request_view(req)],
                                        sort_keys=True, default=str).encode()).hexdigest()[:24]
        cache_file = CACHE_DIR / f"agent_{req['case_id']}_{key}.json"
        if cache_file.exists():
            rec = json.loads(cache_file.read_text(encoding="utf-8"))
            for u in rec.get("usage_per_turn", []):
                self.meter.add(self.model, u, cached=True)
            tools.submitted = rec.get("plan")
            for pid in rec.get("peer_ids", []):
                tools.known_ids.add(pid)
            rec["from_local_cache"] = True
            return rec

        messages = [{"role": "user", "content": "REQUEST\n" + json.dumps(_request_view(req), ensure_ascii=False)}]
        transcript, usage_turns, nudges = [], [], 0
        t0 = time.time()
        for turn in range(self.max_turns):
            resp = self._call(messages)
            usage = _usage(resp)
            usage_turns.append(usage)
            self.meter.add(self.model, usage, cached=False)
            content = [_block_to_dict(b) for b in resp.content]
            messages.append({"role": "assistant", "content": content})
            thoughts = " ".join(b.get("text", "") for b in content if b["type"] == "text").strip()
            calls = [b for b in content if b["type"] == "tool_use"]
            step = {"turn": turn + 1, "stop_reason": resp.stop_reason, "say": thoughts[:800] or None, "tool_calls": []}
            transcript.append(step)
            if not calls:
                if tools.submitted:
                    break
                nudges += 1
                if nudges > 2:
                    break
                messages.append({"role": "user", "content": "Continue: finish the investigation if needed, then call "
                                                            "check_plan and submit_plan. The plan is only recorded "
                                                            "through submit_plan."})
                continue
            results = []
            for c in calls:
                blocks = tools.run(c["name"], c.get("input") or {})
                step["tool_calls"].append({"tool": c["name"], "input": _short(c.get("input")),
                                           "result": tools.calls[-1]["result_preview"]})
                results.append({"type": "tool_result", "tool_use_id": c["id"], "content": blocks})
            messages.append({"role": "user", "content": results})
            if tools.submitted:
                break

        rec = {"case_id": req["case_id"], "model": self.model, "effort": self.effort, "turns": len(transcript),
               "seconds": round(time.time() - t0, 1), "plan": tools.submitted, "transcript": transcript,
               "usage_per_turn": usage_turns,
               "peer_ids": sorted(i for i in tools.known_ids if i.startswith(("delivery_", "ad_", "outcome-report_")))}
        if tools.submitted:
            cache_file.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
        return rec

    # ------------------------------------------------------------ model call
    def _call(self, messages):
        last = None
        for attempt in range(4):
            try:
                return self.client.messages.create(
                    model=self.model, max_tokens=self.max_tokens,
                    system=[{"type": "text", "text": self.system, "cache_control": {"type": "ephemeral"}}],
                    tools=TOOL_SPECS, messages=messages,
                    cache_control={"type": "ephemeral"},          # cache the growing conversation prefix
                    output_config={"effort": self.effort},
                )
            except (TypeError, ValueError):
                raise
            except Exception as e:
                last = e
                if getattr(e, "status_code", None) in (400, 401, 403, 404):
                    break
                time.sleep(2 ** attempt)
        raise RuntimeError(f"model call failed: {last!r}")


# ---------------------------------------------------------------- build the CSV row from the agent's plan
def plan_to_row(tools: CaseTools, rec: dict | None) -> tuple[dict, dict]:
    """Build the CSV row; any unexpected problem falls back to the reference plan instead of stopping the run."""
    try:
        return _plan_to_row(tools, rec)
    except Exception as e:
        rec = dict(rec or {}, plan=None, error=f"row build failed: {e!r}")
        return _plan_to_row(tools, rec)


def _plan_to_row(tools: CaseTools, rec: dict | None) -> tuple[dict, dict]:
    from .tools import normalize_plan
    ev, req = tools.ev, tools.req
    plan = (rec or {}).get("plan")
    if plan is not None:
        plan, _ = normalize_plan(plan)
    budget = float(req["budget_usd"])
    fallback = plan is None
    if fallback:
        allocations, unallocated = tools._ref_alloc, tools._ref_unalloc
        rationale = W.rationale(ev, allocations, unallocated)
        creative, comparisons = [], [dict(c) for c in tools.analyzed]
        extra = []
    else:
        allocations = [{"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]},
                        "allocation_usd": _clean(a["allocation_usd"])} for a in plan["allocations"]]
        unallocated = _clean(budget - sum(float(a["allocation_usd"]) for a in allocations))
        rationale = plan.get("rationale") or W.rationale(ev, allocations, unallocated)
        findings = {f.get("comparison_id"): f.get("finding") for f in plan.get("comparison_findings") or []}
        comparisons = []
        for c in tools.analyzed:
            c = dict(c)
            if findings.get(c["comparison_id"]):
                c["finding"] = findings[c["comparison_id"]]
            comparisons.append(c)
        for t in plan.get("proposed_tests") or []:
            t = {k: v for k, v in t.items() if v is not None}
            if not (t.get("decision_rule") or "").strip():
                t["decision_rule"] = _default_rule(req, t)
            comparisons.append({"status": "proposed", "comparison_id": None, **t})
        creative = []
        for c in plan.get("creative_recommendations") or []:
            if c.get("ad_variant_id") not in (None, *ev.ads.keys(), *tools.known_ids):
                continue
            if c.get("source_id") and c["source_id"] not in tools.known_ids:
                c = {k: v for k, v in c.items() if k != "source_id"}
            creative.append({k: v for k, v in c.items() if v is not None or k == "ad_variant_id"})
        extra = [e for e in plan.get("evidence") or [] if e.get("source_id") in tools.known_ids]

    segment = W.best_segment(ev) if creative else None
    refs = W.evidence_refs(ev, allocations, comparisons, segment)
    have = {r["source_id"] for r in refs}
    refs += [e for e in extra if e["source_id"] not in have and not have.add(e["source_id"])]
    row = W.row(ev, allocations, unallocated, W.decision_metrics(ev), creative, comparisons, refs, rationale)
    trace = {"case_id": req["case_id"], "mode": "agent", "fallback_to_reference_planner": fallback,
             "retrieval": ev.trace[:2], "agent": {k: v for k, v in (rec or {}).items() if k != "plan"},
             "tool_calls": len(tools.calls), "final_plan": plan,
             "allocations": allocations, "unallocated_budget_usd": unallocated}
    return row, trace


# ---------------------------------------------------------------- helpers
def _request_view(req: dict) -> dict:
    keep = ("case_id", "campaign_id", "question", "as_of", "decision_deadline", "budget_usd", "objective",
            "success_event", "outcome_value_usd", "incentive_cost_usd", "secondary_metric", "secondary_operator",
            "secondary_limit_pct")
    return {k: req.get(k) for k in keep if req.get(k) not in (None, "")}


def _usage(resp) -> dict:
    u = {k: getattr(resp.usage, k, 0) or 0 for k in
         ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}
    d = getattr(resp.usage, "output_tokens_details", None)
    u["thinking_tokens"] = int(getattr(d, "thinking_tokens", 0) or 0)
    return u


def _block_to_dict(b) -> dict:
    d = b.model_dump(exclude_none=True) if hasattr(b, "model_dump") else dict(b)
    if d.get("type") == "text":
        return {"type": "text", "text": d.get("text", "")}
    if d.get("type") == "tool_use":
        return {"type": "tool_use", "id": d["id"], "name": d["name"], "input": d.get("input") or {}}
    return d  # thinking / redacted_thinking blocks are passed back unchanged


def _short(x) -> str:
    s = json.dumps(x, ensure_ascii=False, default=str)
    return s if len(s) <= 300 else s[:300] + "…"
