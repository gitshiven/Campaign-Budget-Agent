"""Per-request orchestration: retrieve -> compute -> allocate -> narrate -> verify -> row."""
from __future__ import annotations

import json
import re

from . import writer as W
from .data import Dataset
from .planner import CaseEvidence, allocate, gather, is_fundable


def _other_events(ev: CaseEvidence, delivery_ids: list[str]) -> dict:
    """Latest count per non-success event for these deliveries (e.g. order starts), visible by as_of."""
    latest: dict[tuple[str, str], dict] = {}
    for o in sorted(ev._outcomes, key=lambda o: (o["reported_on"], o["report_id"])):
        if o["delivery_id"] in delivery_ids and o["event"] != ev.request["success_event"]:
            latest[(o["delivery_id"], o["event"])] = o
    out: dict[str, object] = {}
    for (d, e), o in latest.items():
        if o["count"] is None or (o.get("settles_on") and o["settles_on"] > ev.request["as_of"]):
            out[e] = "pending"
        elif out.get(e) != "pending":
            out[e] = int(out.get(e, 0)) + int(o["count"])
    return out


def peer_references(ds: Dataset, ev: CaseEvidence) -> list[dict]:
    """Competitor (peer) evidence the question points at: deliveries named by ID, or peer ads whose brand the
    question names. Only rows visible by as_of. Used for creative ideas and comparability, never for funding."""
    req, as_of = ev.request, ev.request["as_of"]
    q = req["question"]
    named = set(re.findall(r"delivery_\d+", q)) - {d["delivery_id"] for d in ev.deliveries}
    peer_ads = {a["ad_id"]: a for a in ds.q("SELECT * FROM ads.ads WHERE ad_source='peer'")}
    by_brand = [a for a in peer_ads.values() if a["brand"] and re.search(r"\b" + re.escape(a["brand"]) + r"\b", q, re.I)]
    rows = []
    if named:
        rows += ds.q(f"SELECT * FROM delivery_report.delivery_report WHERE delivery_id IN ({ds._in(list(named))}) "
                     f"AND delivery_date <= ?", (*named, as_of))
    if by_brand:
        ids = [a["ad_id"] for a in by_brand]
        rows += ds.q(f"SELECT * FROM delivery_report.delivery_report WHERE ad_id IN ({ds._in(ids)}) AND delivery_date <= ? "
                     f"ORDER BY delivery_date DESC", (*ids, as_of))[:4]
    seen, out = set(), []
    for d in rows:
        if d["delivery_id"] in seen:
            continue
        seen.add(d["delivery_id"])
        ad = peer_ads.get(d["ad_id"]) or (ds.ads([d["ad_id"]]) or [{}])[0]
        sc = (ds.q("SELECT * FROM case_scopes.case_scopes WHERE scope_id=?", (d["scope_id"],)) or [{}])[0]
        outs = ds.q("SELECT report_id, event, count, settles_on, measurement_definition FROM outcome_reports.outcome_reports "
                    "WHERE delivery_id=? AND reported_on<=? ORDER BY reported_on", (d["delivery_id"], as_of))
        imp = d["impressions"] or 0
        out.append({
            "delivery_id": d["delivery_id"], "ad_id": d["ad_id"], "source": ad.get("ad_source"), "brand": ad.get("brand"),
            "copy": ad.get("ad_copy"), "cta": ad.get("cta"), "media": ad.get("media_path") or "text only",
            "date": d["delivery_date"], "region": sc.get("region") or sc.get("country"), "audience": sc.get("audience"),
            "placement": f"{sc.get('platform')}/{sc.get('channel')}", "spend_usd": d["spend_usd"],
            "impressions": imp, "clicks": d["clicks"], "interactions": d["interactions"],
            "ctr_pct": round(100 * d["clicks"] / imp, 2) if imp and d["clicks"] is not None else None,
            "engagement_rate_pct": round(100 * d["interactions"] / imp, 2) if imp and d["interactions"] is not None else None,
            "outcomes": [{"report_id": o["report_id"], "event": o["event"], "count": o["count"],
                          "definition": o["measurement_definition"]} for o in outs],
        })
    return out


def build_facts(ev: CaseEvidence, allocations, unallocated, analyzed_facts, segment, brief, peers=None) -> dict:
    req = ev.request
    pairs = []
    for p in W.eligible_pairs(ev):
        ok, why = is_fundable(ev, p)
        pairs.append({"ad_id": p.ad_id, "scope_id": p.scope_id, "region": W.scope_label(ev, p.scope_id),
                      "spend_usd": p.spend_usd, "outcomes": p.outcomes, "primary": p.primary_value,
                      "primary_status": p.outcome_status, "secondary": p.secondary_value,
                      "secondary_counts": None if p.secondary_num is None else f"{p.secondary_num}/{p.secondary_den}",
                      "secondary_status": p.secondary_status, "meets_limit": p.meets_limit,
                      "other_events": _other_events(ev, p.delivery_ids) or None,
                      "cap_usd": ev.caps.get((p.ad_id, p.scope_id)), "fundable": ok, "why_not": None if ok else why,
                      "source_ids": [r["source_id"] for r in p.refs]})
    scopes = [{"scope_id": s["scope_id"], "region": s.get("region") or s.get("country"),
               "placement": f"{s.get('platform')}/{s.get('channel')}", "eligible": s.get("eligible") == 1,
               "cap_usd": s.get("max_spend_usd"),
               "note": ("no remaining capacity (cap is 0)" if s.get("eligible") == 1 and s.get("max_spend_usd") == 0
                        else None if s.get("eligible") == 1 else "not eligible for this request")}
              for s in ev.scopes]
    ads = [{"ad_id": a["ad_id"], "source": a["ad_source"], "brand": a["brand"], "copy": a["ad_copy"],
            "cta": a["cta"], "media": a["media_path"] or "text only"} for a in ev.ads.values()]
    segs = [{"id": s["segment_report_id"], "delivery_id": s["delivery_id"],
             "window": f"{W._ms(s['segment_start_ms'])}–{W._ms(s['segment_end_ms'])}",
             "playbacks_start": s["playbacks_at_start"], "playbacks_end": s["playbacks_at_end"],
             "cta_clicks": s["cta_clicks"]} for s in ev.segments]
    return {
        "request": {k: req[k] for k in ("case_id", "question", "as_of", "decision_deadline", "budget_usd", "objective",
                                        "success_event", "outcome_value_usd", "incentive_cost_usd",
                                        "secondary_metric", "secondary_operator", "secondary_limit_pct")},
        "brief": brief,
        "plan": {"allocations": allocations, "unallocated_budget_usd": unallocated},
        "eligible_pairs": pairs,
        "scopes": scopes,
        "ad_limits": [{"id": l["limit_id"], "ad_id": l["ad_id"], "scope_id": l["scope_id"],
                       "max_spend_usd": l["max_spend_usd"], "reason": l["reason"]} for l in ev.limits],
        "completed_comparisons": analyzed_facts,
        "video_segments": segs,
        "best_segment": segment,
        "ads": ads,
        "peer_references": peers or [],
    }


def run_case(ds: Dataset, req: dict, llm=None) -> tuple[dict, dict]:
    ev = gather(ds, req)
    allocations, unallocated = allocate(ev)
    decision = W.decision_metrics(ev)
    analyzed, analyzed_facts = W.comparisons_analyzed(ev)
    segment = W.best_segment(ev)
    comparisons = list(analyzed)
    creative: list[dict] = []
    rationale = W.rationale(ev, allocations, unallocated)
    brief = ds.brief(req["campaign_id"])
    llm_record = None

    if llm is not None:
        peers = peer_references(ds, ev)
        if peers:
            ev.trace.append(f"peer references retrieved: {[p['delivery_id'] for p in peers]}")
        facts = build_facts(ev, allocations, unallocated, analyzed_facts, segment, brief, peers)
        known_ids = _known_ids(facts, ev)
        try:
            out, llm_record = llm.narrate(facts)
            rationale = out.get("rationale") or rationale
            findings = out.get("comparison_findings") or []
            if isinstance(findings, list):
                findings = {f.get("comparison_id"): f.get("finding") for f in findings if isinstance(f, dict)}
            for c in comparisons:
                if findings.get(c["comparison_id"]):
                    c["finding"] = findings[c["comparison_id"]]
            for t in out.get("proposed_tests") or []:
                t = {k: v for k, v in t.items() if v is not None or k == "comparison_id"}
                if not (t.get("decision_rule") or "").strip():
                    t["decision_rule"] = _default_rule(req, t)
                comparisons.append({"status": "proposed", "comparison_id": None, **t})
            for c in out.get("creative_recommendations") or []:
                if c.get("ad_variant_id") not in (None, *ev.ads.keys()):
                    continue
                if c.get("source_id") and c["source_id"] not in known_ids:
                    c.pop("source_id")
                creative.append({k: v for k, v in c.items() if v is not None or k == "ad_variant_id"})
            extra = [e for e in (out.get("extra_evidence") or []) if e.get("source_id") in known_ids]
        except Exception as e:  # fall back to deterministic text, record why
            ev.trace.append(f"LLM narrative failed, deterministic fallback used: {e!r}")
            llm.failures.append(f"{req['case_id']}: {e!r}"[:300])
            extra = []
    else:
        extra = []

    refs = W.evidence_refs(ev, allocations, comparisons, segment if (creative or llm is None and segment) else None)
    have = {r["source_id"] for r in refs}
    refs += [e for e in extra if e["source_id"] not in have]

    row = W.row(ev, allocations, unallocated, decision, creative, comparisons, refs, rationale)
    trace = {"case_id": req["case_id"], "steps": ev.trace, "llm": llm_record,
             "allocations": allocations, "unallocated_budget_usd": unallocated}
    return row, trace


def _known_ids(facts: dict, ev: CaseEvidence) -> set[str]:
    ids = {ev.request["case_id"]} | {s["scope_id"] for s in ev.scopes} | {d["delivery_id"] for d in ev.deliveries}
    ids |= set(ev.ads) | {l["limit_id"] for l in ev.limits} | {r["comparison_id"] for r in ev.ab_rows}
    ids |= {s["segment_report_id"] for s in ev.segments}
    ids |= {r["report_id"] for r in ev._outcomes} | {r["report_id"] for r in ev._secondary}
    for p in facts.get("peer_references") or []:
        ids |= {p["delivery_id"], p["ad_id"]} | {o["report_id"] for o in p["outcomes"]}
    return ids


def _default_rule(req: dict, test: dict) -> str:
    goal = {"cost_per_outcome": "a lower cost per " + req["success_event"].replace("_", " "),
            "net_value": "higher net value", "max_confirmed_outcomes": "more confirmed outcomes"}[req["objective"]]
    op = "at or below" if req["secondary_operator"] == "<=" else "at or above"
    varied = ", ".join(test.get("varied") or ["the changed element"])
    return (f"Switch to the arm with the new {varied} if it shows {goal} and {req['secondary_metric'].replace('_', ' ')} "
            f"stays {op} {float(req['secondary_limit_pct']):g}% after both arms settle.")
