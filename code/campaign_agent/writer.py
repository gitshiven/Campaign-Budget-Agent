"""Build every output column deterministically from CaseEvidence.

The LLM layer (llm.py) may replace prose fields (rationale, findings, creative
recommendations, proposed tests) but never allocations or metric values.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict

from .metrics import PairMetrics, compute_pair
from .planner import CaseEvidence, is_fundable

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def _money(x) -> str:
    return f"${x:,.2f}".replace(".00", "")


def _ms(ms: int) -> str:
    s = int(ms) // 1000
    return f"{s // 60:02d}:{s % 60:02d}"


def scope_label(ev: CaseEvidence, scope_id: str) -> str:
    s = next((x for x in ev.scopes if x["scope_id"] == scope_id), {})
    return s.get("region") or s.get("country") or scope_id


def eligible_pairs(ev: CaseEvidence) -> list[PairMetrics]:
    elig = {s["scope_id"] for s in ev.scopes if s.get("eligible") == 1}
    return [p for p in ev.pairs if p.scope_id in elig
            and ev.ads.get(p.ad_id, {}).get("ad_source") == "campaign"]


# ---------------- decision metrics ----------------
def decision_metrics(ev: CaseEvidence) -> list[dict]:
    pairs = eligible_pairs(ev)
    pairs.sort(key=lambda p: (p.scope_id, -(p.rank_value if p.rank_value is not None else -1e18), p.ad_id))
    return [p.to_json() for p in pairs]


# ---------------- completed comparisons ----------------
def _held_fixed(text: str) -> list[str]:
    m = re.search(r"shared ([^.]+)\.", text or "")
    if not m:
        return []
    parts = re.split(r",\s*(?:and\s+)?|\s+and\s+", m.group(1))
    return [p.strip() for p in parts if p.strip()]


def _varied(text: str) -> list[str]:
    m = re.search(r"The ([^.]*?) changed from ([^.]+)\.", text or "")
    if m:
        return [f"{m.group(1).strip()}: {m.group(2).strip()}"]
    m = re.search(r"([^.]*changed[^.]*)\.", text or "")
    return [m.group(1).strip()] if m else []


def comparisons_analyzed(ev: CaseEvidence, outcomes_by_delivery=None) -> tuple[list[dict], list[dict]]:
    """Return (comparison objects, arm-level facts for the LLM)."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in ev.ab_rows:
        groups[r["comparison_id"]].append(r)
    deliveries = {d["delivery_id"]: d for d in ev.deliveries}
    out, facts = [], []
    for cid, rows in sorted(groups.items()):
        arms = sorted({r["arm_id"] for r in rows})
        arm_facts = []
        for arm in arms:
            dl = [deliveries[r["delivery_id"]] for r in rows if r["arm_id"] == arm and r["delivery_id"] in deliveries]
            if not dl:
                continue
            p = _pair_for_deliveries(ev, dl)
            arm_facts.append({
                "arm_id": arm, "ad_id": dl[0]["ad_id"], "scope_id": dl[0]["scope_id"],
                "region": scope_label(ev, dl[0]["scope_id"]),
                "delivery_ids": [d["delivery_id"] for d in dl], "spend_usd": p.spend_usd,
                "qualifying_outcomes": p.outcomes, "primary": p.primary_value, "primary_status": p.outcome_status,
                "secondary_value": p.secondary_value, "secondary_num": p.secondary_num,
                "secondary_den": p.secondary_den, "secondary_status": p.secondary_status,
                "meets_limit": p.meets_limit,
            })
        first = rows[0]
        finding = _finding(ev, arm_facts)
        out.append({"status": "analyzed", "comparison_id": cid, "arms": arms,
                    "varied": _varied(first["changed_element"]) or ["see changed_element"],
                    "held_fixed": _held_fixed(first["held_fixed"]), "finding": finding})
        facts.append({"comparison_id": cid, "changed_element": first["changed_element"],
                      "held_fixed": first["held_fixed"], "assignment": first["assignment_method"], "arms": arm_facts})
    return out, facts


def _pair_for_deliveries(ev: CaseEvidence, dl: list[dict]) -> PairMetrics:
    # Re-use cached evidence: recompute just for these deliveries.
    return compute_pair(ev.request, dl[0]["ad_id"], dl[0]["scope_id"], dl, ev._outcomes, ev._secondary)


def _finding(ev: CaseEvidence, arms: list[dict]) -> str:
    req = ev.request
    parts = []
    for a in arms:
        prim = _primary_text(req, a["primary"], a["primary_status"])
        if a["secondary_status"] == "confirmed":
            sec = f"{req['secondary_metric']} {a['secondary_num']}/{a['secondary_den']} = {a['secondary_value']}% " \
                  f"({'meets' if a['meets_limit'] else 'misses'} {req['secondary_operator']} {float(req['secondary_limit_pct']):g}%)"
        else:
            sec = f"{req['secondary_metric']} {a['secondary_status']}"
        parts.append(f"{a['arm_id']} ({a['ad_id']}, {a['region']}): {_money(a['spend_usd'])} spend, "
                     f"{a['qualifying_outcomes'] if a['qualifying_outcomes'] is not None else 'pending'} outcomes, {prim}; {sec}")
    return ". ".join(parts) + "."


def _primary_text(req, value, status) -> str:
    if value is None:
        return f"primary {status}"
    if req["objective"] == "cost_per_outcome":
        return f"{_money(value)} per outcome"
    if req["objective"] == "net_value":
        return f"{_money(value)} net value"
    return f"{value} confirmed outcomes"


# ---------------- video segments ----------------
def best_segment(ev: CaseEvidence) -> dict | None:
    best = None
    for s in ev.segments:
        if not s["playbacks_at_start"]:
            continue
        rate = s["cta_clicks"] / s["playbacks_at_start"]
        if best is None or rate > best[0]:
            best = (rate, s)
    if best is None:
        return None
    s = best[1]
    ad = next((d["ad_id"] for d in ev.deliveries if d["delivery_id"] == s["delivery_id"]), None)
    return {"segment_report_id": s["segment_report_id"], "delivery_id": s["delivery_id"], "ad_id": ad,
            "window": f"{_ms(s['segment_start_ms'])}–{_ms(s['segment_end_ms'])}",
            "start_ms": s["segment_start_ms"], "end_ms": s["segment_end_ms"],
            "cta_clicks": s["cta_clicks"], "playbacks_at_start": s["playbacks_at_start"],
            "cta_rate_pct": round(100 * best[0], 2)}


# ---------------- evidence refs ----------------
def evidence_refs(ev: CaseEvidence, allocations: list[dict], comparisons: list[dict], segment: dict | None) -> list[dict]:
    req = ev.request
    refs = [{"source_id": req["case_id"],
             "detail": f"{req['objective']} on {req['success_event']}; budget {_money(float(req['budget_usd']))}; "
                       f"{req['secondary_metric']} {req['secondary_operator']} {float(req['secondary_limit_pct']):g}%; cutoff {req['as_of']}."}]
    funded_scopes = {a["scope"]["scope_id"] for a in allocations}
    for s in ev.scopes:
        if s.get("eligible") == 1:
            cap = f"Spend cap {_money(s['max_spend_usd'])}." if s["max_spend_usd"] is not None else "No scope cap."
            refs.append({"source_id": s["scope_id"],
                         "detail": f"Eligible placement in {scope_label(ev, s['scope_id'])} ({s['platform']}/{s['channel']}). {cap}"
                                   + (" Funded." if s["scope_id"] in funded_scopes else "")})
    seen = set()
    for p in eligible_pairs(ev):
        for r in p.refs:
            if r["source_id"] in seen:
                continue
            seen.add(r["source_id"])
            where = f"{scope_label(ev, p.scope_id)} {p.ad_id}"
            if r["kind"] == "outcome":
                detail = f"{where}: {p.outcomes if p.outcomes is not None else 'pending'} qualifying outcomes on {_money(p.spend_usd)} spend."
            else:
                if p.secondary_status == "confirmed":
                    detail = f"{where}: {req['secondary_metric']} {p.secondary_num} of {p.secondary_den} ({p.secondary_value}%)."
                else:
                    srow = next((x for x in ev._secondary if x["report_id"] == r["source_id"]), {})
                    exp = f" Expected {srow['settles_on']}." if srow.get("settles_on") else ""
                    detail = f"{where}: {req['secondary_metric']} {p.secondary_status} at cutoff.{exp}"
            refs.append({"source_id": r["source_id"], "detail": detail})
    for l in ev.limits:
        refs.append({"source_id": l["limit_id"],
                     "detail": f"{l['ad_id']} in {scope_label(ev, l['scope_id'])} capped at {_money(l['max_spend_usd'])}: {l['reason']}"})
    for c in comparisons:
        if c.get("comparison_id"):
            refs.append({"source_id": c["comparison_id"], "detail": "Completed A/B comparison available by cutoff."})
    if segment:
        refs.append({"source_id": segment["segment_report_id"],
                     "detail": f"{segment['ad_id']} video {segment['window']}: {segment['cta_clicks']} CTA clicks from "
                               f"{segment['playbacks_at_start']} playbacks ({segment['cta_rate_pct']}%), the best segment."})
    return refs


# ---------------- rationale (fallback; LLM usually rewrites) ----------------
def rationale(ev: CaseEvidence, allocations: list[dict], unallocated) -> str:
    req = ev.request
    if not allocations:
        return (f"No eligible ad has confirmed {req['objective']} evidence that also meets "
                f"{req['secondary_metric']} {req['secondary_operator']} {float(req['secondary_limit_pct']):g}% by {req['as_of']}, "
                f"so the {_money(float(req['budget_usd']))} stays unallocated until pending results settle.")
    bits = []
    pm = {(p.ad_id, p.scope_id): p for p in ev.pairs}
    for a in allocations:
        p = pm[(a["ad_variant_id"], a["scope"]["scope_id"])]
        bits.append(f"{_money(a['allocation_usd'])} to {p.ad_id} in {scope_label(ev, p.scope_id)} "
                    f"({_primary_text(req, p.primary_value, p.outcome_status)}, {p.secondary_value}% {req['secondary_metric']})")
    tail = f" {_money(unallocated)} stays unallocated because no other eligible ad clears the limit with settled evidence or capacity." \
        if unallocated else ""
    return "Fund " + "; ".join(bits) + "." + tail


def row(ev: CaseEvidence, allocations, unallocated, decision, creative, comparisons, refs, rationale_text) -> dict:
    dump = lambda x: json.dumps(x, ensure_ascii=False, separators=(",", ":"))
    return {"case_id": ev.request["case_id"], "allocations_json": dump(allocations),
            "unallocated_budget_usd": unallocated, "decision_metrics_json": dump(decision),
            "creative_recommendations_json": dump(creative), "comparisons_json": dump(comparisons),
            "evidence_refs_json": dump(refs), "rationale": rationale_text.replace("\n", " ").strip()}
