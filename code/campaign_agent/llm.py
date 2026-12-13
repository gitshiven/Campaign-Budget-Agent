"""LLM layer: turns computed facts into the narrative fields.

The model sees only the facts the deterministic planner produced for this case
(already cut off at as_of) and must return JSON. It cannot change allocations,
metric values or the unallocated amount; any source_id it cites that is not in
the provided facts is dropped.

Config (environment variables, see .env.example):
  ANTHROPIC_API_KEY   required for LLM runs
  ORCH_MODEL          default claude-sonnet-5-5
  ORCH_MAX_OUTPUT_TOKENS default 4000
  ORCH_EFFORT         default low (low|medium|high): how much the model reasons before answering.
                      Facts and numbers are precomputed, so low effort keeps cost down without
                      changing any allocation or metric.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
CACHE_DIR = CODE_DIR / ".llm_cache"

# USD per million tokens (input, output, cache_write, cache_read). Source: platform.claude.com pricing page.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "claude-sonnet-5-5": (2.00, 10.00, 2.50, 0.10),
    "claude-opus-5-5": (4.00, 20.00, 5.00, 0.20),
}

SYSTEM_PROMPT = """You are the narrative layer of a marketing budget agent. A deterministic planner has
already retrieved the evidence available by the request's as_of cutoff, computed every metric, and fixed
the allocation. Your job is to explain and extend that plan for the client, answering the request's
specific question.

Hard rules
- Never change allocations, the unallocated amount, or any metric value. Use only numbers present in FACTS,
  or simple arithmetic on them (show the inputs in the sentence, e.g. "3 of 25 = 12%").
- Evidence after as_of does not exist. Pending or unavailable results cannot justify spend; say so when relevant.
- Peer (competitor) ads are benchmarks only, never funded, and only comparable when goal, audience and window match.
- Give a creative element credit only when a comparison isolates it (same audience, placement, offer).
- Cite only source_ids that appear in FACTS.
- eligible_pairs[].other_events holds counts of non-success events (e.g. order starts) for questions that ask
  for funnel shares or ratios; they are never the success metric. scopes[] notes markets with no capacity.
- peer_references holds competitor deliveries the question points at (copy, CTA, media, date, region, audience,
  placement, spend, CTR, engagement, outcome events). Use them for one concrete creative idea (quote the copy or
  media detail that inspired it) and to judge comparability: a peer number can only set a target when goal,
  audience, placement and window match the client's; otherwise say which differs. Cite the peer ad and delivery.

What to return (JSON only, no prose outside it)
{
  "rationale": "Brief, plain language for the client: lead with the decision, then the one or two numbers
                that justify it. Answer every explicit ask in the question (rankings, gaps, thresholds, what-if
                impacts, why something cannot be funded). Name markets and creatives in words (\"the Seattle
                video\"), not scope or ad IDs.",
  "creative_recommendations": [ {"ad_variant_id": "ad_x" or null, "element": "...", "proposed_change": "...",
                                 "reference": "timestamp like 00:03–00:04, image detail, or exact copy line",
                                 "reason": "...", "source_id": "..."} ],
  "comparison_findings": [ {"comparison_id": "...", "finding": "1-2 sentences: what changed, how primary and
                           secondary moved per arm (with the counts), which arm met the limit, and whether it
                           changes the plan."} ],
  "proposed_tests": [ {"arms": ["...", "..."], "varied": ["..."], "held_fixed": ["..."],
                       "decision_rule": "Switch if <primary result> and <secondary limit condition> after both arms settle.",
                       "estimated_cost_usd": number or null (only if the question gives test prices: both arms +
                                             one-time fees),
                       "available_for_test_usd": number or null (budget left after rollout; only with prices),
                       "fits_budget": bool or null (only with prices),
                       "fits_deadline": bool or null (only if the question gives a date for using the result;
                                         include delivery plus reporting time) } ],
  "extra_evidence": [ {"source_id": "...", "detail": "..."} ]
}

When to fill the optional arrays
- creative_recommendations: only when the question asks you to change, edit, test or write creative (an opening,
  a timestamp, an image or copy detail, a new creative brief). Prefer the best video segment in FACTS for
  timestamps. For a new creative brief, describe scene/image, headline/copy and CTA. Never add a "run as is"
  recommendation; describing what existing copy emphasizes belongs in the rationale. Otherwise [].
- comparison_findings: one entry for every completed comparison in FACTS.
- proposed_tests: when the question asks for a test or more evidence would change the decision. Otherwise [].
  Every proposed test needs a non-empty decision_rule. When the question gives prices, fees or a minimum spend per
  arm, always fill estimated_cost_usd (sum over arms plus fees), available_for_test_usd (the plan's
  unallocated_budget_usd) and fits_budget; fill fits_deadline when a review or decision date is given.
  If the question makes a test conditional (e.g. "only if the settled count is zero"), check the condition in
  FACTS and propose nothing when it is not met, saying why in the rationale.
Length limits: rationale at most 55 words; every other string at most 40 words; at most 2 creative
recommendations, 2 proposed tests and 5 extra_evidence entries. Do not repeat evidence the plan already
cites for every metric; use extra_evidence only for sources your prose relies on (briefs, limits, segments,
comparisons)."""


# ---------------- structured output schema ----------------
from typing import List, Optional  # noqa: E402

import pydantic  # noqa: E402


class CreativeRec(pydantic.BaseModel):
    ad_variant_id: Optional[str]
    element: str
    proposed_change: str
    reference: Optional[str]
    reason: str
    source_id: Optional[str]


class Finding(pydantic.BaseModel):
    comparison_id: str
    finding: str


class ProposedTest(pydantic.BaseModel):
    arms: List[str]
    varied: List[str]
    held_fixed: List[str]
    decision_rule: str
    estimated_cost_usd: Optional[float]
    available_for_test_usd: Optional[float]
    fits_budget: Optional[bool]
    fits_deadline: Optional[bool]


class Evidence(pydantic.BaseModel):
    source_id: str
    detail: str


class Narrative(pydantic.BaseModel):
    rationale: str
    creative_recommendations: List[CreativeRec]
    comparison_findings: List[Finding]
    proposed_tests: List[ProposedTest]
    extra_evidence: List[Evidence]


def _output_format() -> dict:
    try:
        from anthropic.lib._parse._transform import to_json_output_format
        return to_json_output_format(Narrative)
    except Exception:  # older/newer SDK layout: plain pydantic schema
        sch = Narrative.model_json_schema()
        return {"type": "json_schema", "schema": sch}


class UsageMeter:
    def __init__(self):
        self.lock = threading.Lock()
        self.by_model: dict[str, dict] = {}

    def add(self, model: str, usage: dict, cached: bool):
        with self.lock:
            m = self.by_model.setdefault(model, {"calls": 0, "cache_hits_local": 0, "input_tokens": 0,
                                                 "output_tokens": 0, "thinking_tokens": 0,
                                                 "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0})
            m["calls"] += 1
            m["cache_hits_local"] += int(cached)
            for k in ("input_tokens", "output_tokens", "thinking_tokens", "cache_creation_input_tokens",
                      "cache_read_input_tokens"):
                m[k] += int(usage.get(k) or 0)

    def cost(self, model: str) -> float:
        m = self.by_model.get(model, {})
        pi, po, pw, pr = PRICES.get(model, (0, 0, 0, 0))
        return (m.get("input_tokens", 0) * pi + m.get("output_tokens", 0) * po
                + m.get("cache_creation_input_tokens", 0) * pw + m.get("cache_read_input_tokens", 0) * pr) / 1e6


class NarrativeLLM:
    def __init__(self, model: str | None = None, max_tokens: int | None = None, effort: str | None = None):
        import anthropic  # imported lazily so --no-llm runs need no dependency
        self.client = anthropic.Anthropic()
        self.model = model or os.environ.get("ORCH_MODEL", "claude-sonnet-5-5")
        self.max_tokens = int(max_tokens or os.environ.get("ORCH_MAX_OUTPUT_TOKENS", 4000))
        self.output_format = _output_format()
        self.effort = (effort or os.environ.get("ORCH_EFFORT", "low")).lower()
        self.meter = UsageMeter()
        self.failures: list[str] = []
        CACHE_DIR.mkdir(exist_ok=True)

    def narrate(self, facts: dict) -> tuple[dict, dict]:
        """Return (parsed JSON, call record for the trace)."""
        payload = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        key = hashlib.sha256(f"{self.model}|effort={self.effort}|{SYSTEM_PROMPT}|{json.dumps(self.output_format, sort_keys=True)}|{payload}".encode()).hexdigest()[:24]
        cache_file = CACHE_DIR / f"{facts['request']['case_id']}_{key}.json"
        if cache_file.exists():
            rec = json.loads(cache_file.read_text(encoding="utf-8"))
            self.meter.add(self.model, rec["usage"], cached=True)
            rec["from_local_cache"] = True
            return _parse(rec["text"]), rec

        last_err = None
        for attempt in range(4):
            try:
                t0 = time.time()
                resp = self.client.messages.create(
                    model=self.model, max_tokens=self.max_tokens,
                    system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
                    messages=[{"role": "user", "content": "FACTS\n" + payload}],
                    output_config={"format": self.output_format, "effort": self.effort},
                )
                text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
                usage = {k: getattr(resp.usage, k, 0) or 0 for k in
                         ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}
                details = getattr(resp.usage, "output_tokens_details", None)
                usage["thinking_tokens"] = int(getattr(details, "thinking_tokens", 0) or 0)
                rec = {"model": self.model, "latency_s": round(time.time() - t0, 2), "usage": usage,
                       "stop_reason": getattr(resp, "stop_reason", None), "text": text}
                self.meter.add(self.model, usage, cached=False)
                if rec["stop_reason"] == "max_tokens":
                    raise RuntimeError(f"output truncated at max_tokens={self.max_tokens}")
                parsed = _parse(text)
                cache_file.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
                return parsed, rec
            except (TypeError, ValueError) as e:
                if isinstance(e, json.JSONDecodeError) and attempt == 0:   # malformed JSON: one retry
                    last_err = e
                    continue
                if isinstance(e, json.JSONDecodeError):
                    last_err = e
                    break
                raise                                    # programming / SDK error: fail fast
            except RuntimeError as e:  # truncated output: do not pay for blind retries
                last_err = e
                break
            except Exception as e:  # rate limits, overload, network
                last_err = e
                status = getattr(e, "status_code", None)
                if status in (400, 401, 403, 404):       # not retryable
                    break
                time.sleep(2 ** attempt)
        raise RuntimeError(f"LLM failed for {facts['request']['case_id']}: {last_err!r}")


def _parse(text: str) -> dict:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1].rsplit("```", 1)[0]
    start, end = t.find("{"), t.rfind("}")
    return json.loads(t[start:end + 1])
