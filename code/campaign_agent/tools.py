"""Tools the agent can call while working one request.

Every tool is bound to a single request (`CaseTools`) and enforces its `as_of`
cutoff, so the model cannot see evidence published later even if it asks for it.
Tools return compact JSON; `inspect_creative` also returns images (ad stills or
video frames) so the model can look at the creative itself.

Planning tools:
  check_plan   - validates a draft allocation against hard rules and flags better options (the critic)
  submit_plan  - final answer; rejected with reasons if it breaks a hard rule
"""
from __future__ import annotations

import base64
import json
import re
import subprocess
from pathlib import Path

from . import writer as W
from .data import Dataset
from .planner import CaseEvidence, allocate, gather, is_fundable, is_reservation_case

DATASET = Path(__file__).resolve().parents[2] / "dataset"

# ---------------------------------------------------------------- schemas
_ALLOC = {"type": "array", "items": {"type": "object", "properties": {
    "ad_variant_id": {"type": "string"}, "scope_id": {"type": "string"},
    "allocation_usd": {"type": "number"}}, "required": ["ad_variant_id", "scope_id", "allocation_usd"]}}

TOOL_SPECS = [
    {"name": "get_case_overview",
     "description": "Start here. Returns the client brief, every scope for this case (eligibility, spend cap, "
                    "market, audience, placement), the ads that ran (copy, CTA, media type, client or peer), ad-specific "
                    "spend limits, completed A/B comparisons, and which deliveries have video segment data. "
                    "Everything is cut off at the request's as_of date.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "get_performance",
     "description": "Performance calculator. For each ad x scope (optionally filtered) returns spend, qualifying "
                    "outcomes for the request's success event, the primary metric (cost per outcome / net value / "
                    "confirmed outcomes), the secondary metric counts and rate vs the limit, whether each value is "
                    "confirmed or pending at cutoff, the effective spend cap, other funnel events, and source report IDs.",
     "input_schema": {"type": "object", "properties": {
         "ad_id": {"type": "string", "description": "optional filter"},
         "scope_id": {"type": "string", "description": "optional filter"}}}},
    {"name": "get_report_history",
     "description": "Raw outcome and secondary-metric snapshots for one delivery that were published by as_of "
                    "(count, publication date, settles_on, measurement definition). Use it to check whether a "
                    "result is settled or which snapshot supersedes another.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "string"}}, "required": ["delivery_id"]}},
    {"name": "get_ab_test",
     "description": "One completed A/B comparison: what changed, what was held fixed, assignment, and each arm's "
                    "measured spend, outcomes, primary and secondary results.",
     "input_schema": {"type": "object", "properties": {"comparison_id": {"type": "string"}}, "required": ["comparison_id"]}},
    {"name": "get_video_segments",
     "description": "Per-timestamp engagement for a video delivery: playbacks at start/end of each segment and "
                    "call-to-action clicks. Use to find the strongest moment of a video.",
     "input_schema": {"type": "object", "properties": {"delivery_id": {"type": "string"}}, "required": ["delivery_id"]}},
    {"name": "inspect_creative",
     "description": "Look at an ad's creative. For an image ad returns the image. For a video ad returns frames at "
                    "the requested seconds (default: start, middle, end). Use when the question depends on what "
                    "the viewer actually saw (a scene, an image detail, an on-screen line, an opening shot).",
     "input_schema": {"type": "object", "properties": {
         "ad_id": {"type": "string"},
         "at_seconds": {"type": "array", "items": {"type": "number"}, "description": "video only, up to 4"}},
         "required": ["ad_id"]}},
    {"name": "get_peer_evidence",
     "description": "Competitor (peer) deliveries by delivery ID or brand name: copy, CTA, media, date, market, "
                    "audience, placement, spend, CTR, engagement and outcome events. Peer ads are benchmarks and "
                    "idea sources only; they are never funded.",
     "input_schema": {"type": "object", "properties": {
         "delivery_id": {"type": "string"}, "brand": {"type": "string"}}}},
    {"name": "check_plan",
     "description": "Critic. Validates a draft allocation: hard-rule violations (ineligible scope, peer ad, pending "
                    "or failing evidence, caps, budget) and improvement hints (a better passing ad, unused capacity). "
                    "Call before submit_plan; call again after changes.",
     "input_schema": {"type": "object", "properties": {"allocations": _ALLOC}, "required": ["allocations"]}},
    {"name": "submit_plan",
     "description": "Submit the final plan. Rejected with reasons if it breaks a hard rule; fix and resubmit. "
                    "The first submission may come back once with critic review notes (better ad, unused capacity) "
                    "to act on or justify.",
     "input_schema": {"type": "object", "properties": {
         "allocations": _ALLOC,
         "rationale": {"type": "string", "description": "<= 55 words, plain language, decision first"},
         "creative_recommendations": {"type": "array", "items": {"type": "object", "properties": {
             "ad_variant_id": {"type": ["string", "null"]}, "element": {"type": "string"},
             "proposed_change": {"type": "string"}, "reference": {"type": ["string", "null"]},
             "reason": {"type": "string"}, "source_id": {"type": ["string", "null"]}},
             "required": ["element", "proposed_change", "reason"]}},
         "comparison_findings": {"type": "array", "items": {"type": "object", "properties": {
             "comparison_id": {"type": "string"}, "finding": {"type": "string"}},
             "required": ["comparison_id", "finding"]}},
         "proposed_tests": {"type": "array", "items": {"type": "object", "properties": {
             "arms": {"type": "array", "items": {"type": "string"}},
             "varied": {"type": "array", "items": {"type": "string"}},
             "held_fixed": {"type": "array", "items": {"type": "string"}},
             "decision_rule": {"type": "string"},
             "estimated_cost_usd": {"type": ["number", "null"]},
             "available_for_test_usd": {"type": ["number", "null"]},
             "fits_budget": {"type": ["boolean", "null"]},
             "fits_deadline": {"type": ["boolean", "null"]}},
             "required": ["arms", "varied", "held_fixed", "decision_rule"]}},
         "evidence": {"type": "array", "items": {"type": "object", "properties": {
             "source_id": {"type": "string"}, "detail": {"type": "string"}}, "required": ["source_id", "detail"]},
             "description": "sources your reasoning relied on beyond the metric reports (brief, limits, segments, "
                            "creative, peer deliveries, comparisons)"}},
         "required": ["allocations", "rationale", "creative_recommendations", "comparison_findings",
                      "proposed_tests", "evidence"]}},
]


# ---------------------------------------------------------------- executor
class CaseTools:
    def __init__(self, ds: Dataset, req: dict):
        self.ds, self.req, self.as_of = ds, req, req["as_of"]
        self.ev: CaseEvidence = gather(ds, req)
        # reference plan: used only by the critic to phrase hints, never returned as an answer
        self._ref_alloc, self._ref_unalloc = allocate(self.ev)
        self.analyzed, self.analyzed_facts = W.comparisons_analyzed(self.ev)
        self.calls: list[dict] = []
        self.submitted: dict | None = None
        self.review_done = False  # submit_plan returns critic hints once before accepting
        self.known_ids = self._known_ids()

    # ---------------- dispatch
    def run(self, name: str, args: dict) -> list[dict]:
        """Return tool_result content blocks."""
        fn = getattr(self, f"t_{name}", None)
        try:
            out = fn(**(args or {})) if fn else {"error": f"unknown tool {name}"}
        except TypeError as e:
            out = {"error": f"bad arguments for {name}: {e}"}
        except Exception as e:  # tool bug: tell the model, keep the loop alive
            out = {"error": f"{name} failed: {e!r}"}
        if isinstance(out, list):  # already content blocks (images)
            blocks = out
        else:
            blocks = [{"type": "text", "text": json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str)}]
        self.calls.append({"tool": name, "args": args, "result_preview": _preview(blocks)})
        return blocks

    # ---------------- tools
    def t_get_case_overview(self):
        ev = self.ev
        brief = self.ds.brief(self.req["campaign_id"])
        seg_deliveries = sorted({s["delivery_id"] for s in ev.segments})
        return {
            "brief": brief,
            "scopes": [{"scope_id": s["scope_id"], "market": s.get("region") or s.get("country"),
                        "audience": s.get("audience"), "placement": f"{s.get('platform')}/{s.get('channel')}",
                        "device": f"{s.get('device')}/{s.get('os')}", "eligible": s.get("eligible") == 1,
                        "cap_usd": s.get("max_spend_usd")} for s in ev.scopes],
            "ads": [{"ad_id": a["ad_id"], "source": a["ad_source"], "brand": a["brand"],
                     "client_campaign": a["campaign_id"] == self.req["campaign_id"], "copy": a["ad_copy"],
                     "cta": a["cta"], "media": _media_kind(a["media_path"])} for a in ev.ads.values()],
            "deliveries": [{"delivery_id": d["delivery_id"], "ad_id": d["ad_id"], "scope_id": d["scope_id"],
                            "date": d["delivery_date"], "spend_usd": d["spend_usd"],
                            "has_video_segments": d["delivery_id"] in seg_deliveries} for d in ev.deliveries],
            "ad_limits": [{"limit_id": l["limit_id"], "ad_id": l["ad_id"], "scope_id": l["scope_id"],
                           "max_spend_usd": l["max_spend_usd"], "effective_on": l["effective_on"],
                           "note": l["reason"]} for l in ev.limits],
            "completed_comparisons": sorted({r["comparison_id"] for r in ev.ab_rows}),
            "reservation_request": is_reservation_case(self.req),
            "per_ad_unit_values": ev.unit_values or None,
        }

    def t_get_performance(self, ad_id: str | None = None, scope_id: str | None = None):
        out = []
        for p in self.ev.pairs:
            if (ad_id and p.ad_id != ad_id) or (scope_id and p.scope_id != scope_id):
                continue
            ok, why = is_fundable(self.ev, p)
            out.append({
                "ad_id": p.ad_id, "scope_id": p.scope_id, "market": W.scope_label(self.ev, p.scope_id),
                "spend_usd": p.spend_usd, "qualifying_outcomes": p.outcomes, "outcome_status": p.outcome_status,
                "primary": {"name": p.primary_name, "value": p.primary_value},
                "secondary": {"metric": p.secondary_name,
                              "counts": None if p.secondary_num is None else f"{p.secondary_num}/{p.secondary_den}",
                              "rate_pct": p.secondary_value, "status": p.secondary_status,
                              "limit": f"{p.operator} {p.limit:g}%", "meets_limit": p.meets_limit},
                "effective_cap_usd": self.ev.caps.get((p.ad_id, p.scope_id)),
                "fundable_by_rules": ok, "blocker": None if ok else why,
                "other_events": _other_events(self.ev, p.delivery_ids) or None,
                "source_ids": [r["source_id"] for r in p.refs],
            })
        res = {"objective": self.req["objective"], "success_event": self.req["success_event"],
               "budget_usd": float(self.req["budget_usd"]), "pairs": out}
        if self.ev.reservations or is_reservation_case(self.req):
            res["reservation_projections"] = self.ev.reservations
        return res

    def t_get_report_history(self, delivery_id: str):
        if delivery_id not in {d["delivery_id"] for d in self.ev.deliveries} and not self._peer_delivery_ok(delivery_id):
            return {"error": f"{delivery_id} is not part of this case or not visible by {self.as_of}"}
        outs = self.ds.outcomes([delivery_id], self.as_of)
        secs = self.ds.secondary([delivery_id], self.as_of)
        return {"as_of": self.as_of,
                "outcome_snapshots": [{k: o[k] for k in ("report_id", "event", "count", "reported_on", "settles_on",
                                                          "measurement_definition")} for o in outs],
                "secondary_snapshots": [{k: s[k] for k in ("report_id", "metric", "numerator", "denominator",
                                                            "reported_on", "settles_on")} for s in secs]}

    def t_get_ab_test(self, comparison_id: str):
        f = next((x for x in self.analyzed_facts if x["comparison_id"] == comparison_id), None)
        return f or {"error": f"no completed comparison {comparison_id} visible for this case by {self.as_of}"}

    def t_get_video_segments(self, delivery_id: str):
        segs = [s for s in self.ev.segments if s["delivery_id"] == delivery_id]
        if not segs:
            return {"error": f"no segment data for {delivery_id} by {self.as_of}"}
        return {"delivery_id": delivery_id, "segments": [
            {"segment_report_id": s["segment_report_id"],
             "window": f"{W._ms(s['segment_start_ms'])}–{W._ms(s['segment_end_ms'])}",
             "playbacks_at_start": s["playbacks_at_start"], "playbacks_at_end": s["playbacks_at_end"],
             "cta_clicks": s["cta_clicks"],
             "cta_rate_pct": round(100 * s["cta_clicks"] / s["playbacks_at_start"], 2) if s["playbacks_at_start"] else None}
            for s in segs]}

    def t_inspect_creative(self, ad_id: str, at_seconds: list | None = None):
        ad = self.ev.ads.get(ad_id) or (self.ds.ads([ad_id]) or [None])[0]
        if ad is None:
            return {"error": f"unknown ad {ad_id}"}
        path = ad["media_path"]
        head = {"type": "text", "text": json.dumps({"ad_id": ad_id, "brand": ad["brand"], "source": ad["ad_source"],
                                                   "copy": ad["ad_copy"], "cta": ad["cta"], "media": path})}
        if not path:
            return [head]
        f = DATASET / path
        if not f.exists():
            return [head, {"type": "text", "text": "media file not found"}]
        if f.suffix.lower() in (".jpg", ".jpeg", ".png"):
            mt = "image/png" if f.suffix.lower() == ".png" else "image/jpeg"
            return [head, {"type": "image", "source": {"type": "base64", "media_type": mt,
                                                      "data": base64.b64encode(f.read_bytes()).decode()}}]
        frames = _video_frames(f, at_seconds)
        if not frames:
            return [head, {"type": "text", "text": "could not extract frames (ffmpeg unavailable); "
                                                   "use get_video_segments and the copy instead"}]
        blocks = [head]
        for t, jpg in frames:
            blocks.append({"type": "text", "text": f"frame at {t:.1f}s"})
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                       "data": base64.b64encode(jpg).decode()}})
        return blocks

    def t_get_peer_evidence(self, delivery_id: str | None = None, brand: str | None = None):
        q = " ".join(x for x in (delivery_id, brand) if x)
        from .agent import peer_references  # reuse retrieval
        fake = dict(self.ev.request, question=q)
        ev2 = CaseEvidence(fake, self.ev.scopes, self.ev.deliveries, self.ev.ads, [], [], [], [])
        refs = peer_references(self.ds, ev2)
        for r in refs:
            self.known_ids |= {r["delivery_id"], r["ad_id"]} | {o["report_id"] for o in r["outcomes"]}
        return {"peer_deliveries": refs} if refs else {"error": f"no peer delivery found for {q!r} by {self.as_of}"}

    def t_check_plan(self, allocations: list):
        return self._validate(allocations)

    def t_submit_plan(self, **plan):
        plan, problems = normalize_plan(plan)
        if problems:
            return {"accepted": False, "format_errors": problems,
                    "message": "Plan rejected: fix the field formats described in submit_plan's schema and resubmit."}
        v = self._validate(plan.get("allocations") or [])
        if v["violations"]:
            return {"accepted": False, "violations": v["violations"],
                    "message": "Plan rejected. Fix the violations and call submit_plan again."}
        if v["hints"] and not self.review_done:
            self.review_done = True
            return {"accepted": False, "review": v["hints"],
                    "message": "Critic review before acceptance. Improve the plan, or if your plan is right "
                               "(for example the question asks to hold money back), call submit_plan again unchanged "
                               "and explain why in the rationale."}
        self.submitted = plan
        return {"accepted": True, "unallocated_budget_usd": v["unallocated_budget_usd"]}

    # ---------------- critic
    def _validate(self, allocations: list) -> dict:
        ev, req = self.ev, self.req
        budget = float(req["budget_usd"])
        pairs = {(p.ad_id, p.scope_id): p for p in ev.pairs}
        scopes = {s["scope_id"]: s for s in ev.scopes}
        violations, hints = [], []
        per_scope: dict[str, float] = {}
        total = 0.0
        for a in allocations:
            ad, sc, amt = a.get("ad_variant_id"), a.get("scope_id"), float(a.get("allocation_usd") or 0)
            total += amt
            per_scope[sc] = per_scope.get(sc, 0) + amt
            if amt <= 0:
                violations.append(f"{ad}@{sc}: allocation must be positive")
                continue
            p = pairs.get((ad, sc))
            if sc not in scopes:
                violations.append(f"{sc}: not a scope of this case")
                continue
            if p is None:
                violations.append(f"{ad}@{sc}: no delivery evidence for this ad in this scope")
                continue
            ok, why = is_fundable(ev, p)
            if is_reservation_case(req):
                res = next((r for r in ev.reservations if r["ad_id"] == ad and r["scope_id"] == sc), None)
                if res is None:
                    violations.append(f"{ad}@{sc}: no reservation offered for this pair")
                elif abs(amt - res["price_usd"]) > 0.01:
                    violations.append(f"{ad}@{sc}: a reservation is booked at its full price ${res['price_usd']:g}")
                elif res.get("projected_net_usd") is None or res["projected_net_usd"] <= 0:
                    violations.append(f"{ad}@{sc}: projected net value is not positive")
            if not ok:
                violations.append(f"{ad}@{sc}: {_explain(p, why)}")
            cap = ev.caps.get((ad, sc))
            if cap is not None and amt > cap + 0.01:
                violations.append(f"{ad}@{sc}: ${amt:g} exceeds the effective cap ${cap:g}")
        for sc, amt in per_scope.items():
            cap = scopes.get(sc, {}).get("max_spend_usd")
            if cap is not None and amt > cap + 0.01:
                violations.append(f"{sc}: ${amt:g} total exceeds the scope cap ${cap:g}")
        if is_reservation_case(req) and len(allocations) > 1:
            violations.append("reservations are full-budget alternatives: book at most one")
        if total > budget + 0.01:
            violations.append(f"total ${total:g} exceeds the budget ${budget:g}")

        # improvement hints (soft): better passing ad in a funded scope; unused fundable capacity
        fundable = [p for p in ev.pairs if is_fundable(ev, p)[0]]
        if not violations and not is_reservation_case(req):
            funded = {(a["ad_variant_id"], a["scope_id"]) for a in allocations}
            used = {}
            for a in allocations:
                k = (a["ad_variant_id"], a["scope_id"])
                used[k] = used.get(k, 0) + float(a["allocation_usd"])
            for (ad, sc) in funded:
                p = pairs[(ad, sc)]
                for q in fundable:
                    if q.scope_id != sc or q.rank_value <= p.rank_value:
                        continue
                    qcap = ev.caps.get((q.ad_id, q.scope_id))
                    room = None if qcap is None else qcap - used.get((q.ad_id, q.scope_id), 0)
                    if (q.ad_id, q.scope_id) not in funded:
                        hints.append(f"In {sc}, {q.ad_id} passes the limit and ranks better on {p.primary_name} "
                                     f"than {ad}, which you funded.")
                        break
                    if room is None or room > 0.01:
                        hints.append(f"In {sc}, money goes to {ad} while the better-ranked {q.ad_id} still has room "
                                     f"under its own cap; move the money to {q.ad_id} first.")
                        break
            left = budget - total
            if left > 0.01:
                for q in sorted(fundable, key=lambda q: -q.rank_value):
                    used_pair = sum(float(a["allocation_usd"]) for a in allocations
                                    if (a["ad_variant_id"], a["scope_id"]) == (q.ad_id, q.scope_id))
                    rooms = []
                    if ev.caps.get((q.ad_id, q.scope_id)) is not None:
                        rooms.append(ev.caps[(q.ad_id, q.scope_id)] - used_pair)
                    if scopes[q.scope_id].get("max_spend_usd") is not None:
                        rooms.append(scopes[q.scope_id]["max_spend_usd"] - per_scope.get(q.scope_id, 0))
                    if not rooms or min(rooms) > 0.01:
                        hints.append(f"${left:g} is unallocated while {q.ad_id}@{q.scope_id} passes every rule "
                                     f"and has spare capacity.")
                        break
        return {"valid": not violations, "violations": violations, "hints": hints,
                "allocated_usd": round(total, 2), "unallocated_budget_usd": round(budget - total, 2)}

    # ---------------- helpers
    def _peer_delivery_ok(self, delivery_id: str) -> bool:
        """Only peer deliveries the agent already retrieved (or the question names), visible by as_of."""
        if delivery_id not in self.known_ids and delivery_id not in self.req["question"]:
            return False
        rows = self.ds.q("SELECT d.delivery_date, a.ad_source FROM delivery_report.delivery_report d "
                         "JOIN ads.ads a ON a.ad_id=d.ad_id WHERE d.delivery_id=?", (delivery_id,))
        return bool(rows) and rows[0]["delivery_date"] <= self.as_of and rows[0]["ad_source"] == "peer"

    def _known_ids(self) -> set[str]:
        ev = self.ev
        ids = {self.req["case_id"], self.req["campaign_id"]} | {s["scope_id"] for s in ev.scopes}
        ids |= {d["delivery_id"] for d in ev.deliveries} | set(ev.ads) | {l["limit_id"] for l in ev.limits}
        ids |= {r["comparison_id"] for r in ev.ab_rows} | {s["segment_report_id"] for s in ev.segments}
        ids |= {r["report_id"] for r in ev._outcomes} | {r["report_id"] for r in ev._secondary}
        return ids


# ---------------------------------------------------------------- plan shape
_LIST_FIELDS = {"allocations": ("ad_variant_id", "scope_id", "allocation_usd"),
                "creative_recommendations": ("element", "proposed_change"),
                "comparison_findings": ("comparison_id", "finding"),
                "proposed_tests": ("arms", "decision_rule"),
                "evidence": ("source_id", "detail")}


def normalize_plan(plan: dict) -> tuple[dict, list[str]]:
    """Parse JSON-encoded fields and check each list item is an object with its required keys."""
    out, problems = dict(plan or {}), []
    for field, required in _LIST_FIELDS.items():
        v = out.get(field)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except ValueError:
                problems.append(f"{field} must be a JSON array, got text")
                v = []
        if v is None:
            v = []
        if not isinstance(v, list):
            problems.append(f"{field} must be an array")
            v = []
        good = []
        for i, item in enumerate(v):
            if not isinstance(item, dict):
                problems.append(f"{field}[{i}] must be an object with keys {list(required)}")
                continue
            missing = [k for k in required if k not in item]
            if missing:
                problems.append(f"{field}[{i}] is missing {missing}")
                continue
            good.append(item)
        out[field] = good
    if not isinstance(out.get("rationale"), str) or not out["rationale"].strip():
        problems.append("rationale must be a non-empty string")
    return out, problems


# ---------------------------------------------------------------- helpers
def _explain(p, why: str) -> str:
    if why.startswith("secondary"):
        if p.secondary_status != "confirmed":
            return f"{p.secondary_name} is {p.secondary_status} at cutoff, so it cannot justify spend"
        return f"{p.secondary_name} {p.secondary_value}% fails the {p.operator} {p.limit:g}% limit"
    if why.startswith("primary"):
        return f"qualifying outcomes are {p.outcome_status} at cutoff, so the primary metric cannot justify spend"
    return why


def _media_kind(path: str | None) -> str:
    if not path:
        return "text only"
    return "video" if path.lower().endswith(".mp4") else "image"


def _other_events(ev: CaseEvidence, delivery_ids: list[str]) -> dict:
    from .agent import _other_events as oe
    return oe(ev, delivery_ids)


def _ffmpeg() -> str | None:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        import shutil
        return shutil.which("ffmpeg")


def _duration(ff: str, f: Path) -> float | None:
    try:
        r = subprocess.run([ff, "-i", str(f)], capture_output=True, text=True, timeout=20)
        m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    except Exception:
        return None


def _video_frames(f: Path, at_seconds: list | None) -> list[tuple[float, bytes]]:
    ff = _ffmpeg()
    if not ff:
        return []
    dur = _duration(ff, f) or 6.0
    times = [float(t) for t in (at_seconds or [])][:4] or [0.5, dur / 2, max(dur - 0.5, 0)]
    out = []
    for t in times:
        t = min(max(t, 0), max(dur - 0.05, 0))
        try:
            r = subprocess.run([ff, "-v", "error", "-ss", f"{t:.2f}", "-i", str(f), "-frames:v", "1",
                                "-vf", "scale=480:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "-"],
                               capture_output=True, timeout=30)
            if r.returncode == 0 and r.stdout:
                out.append((t, r.stdout))
        except Exception:
            continue
    return out


def _preview(blocks: list[dict]) -> str:
    parts = []
    for b in blocks:
        if b["type"] == "text":
            parts.append(b["text"][:400])
        else:
            parts.append("[image]")
    return " ".join(parts)[:600]
