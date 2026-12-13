"""Deterministic evidence gathering + allocation for one request.

Returns a `CaseEvidence` bundle (everything retrieved, with source IDs) and the
rollout allocation. The LLM layer only writes prose on top of this; it never
changes numbers.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field

from .data import Dataset
from .metrics import PairMetrics, compute_pair


@dataclass
class CaseEvidence:
    request: dict
    scopes: list[dict]
    deliveries: list[dict]
    ads: dict[str, dict]
    pairs: list[PairMetrics]
    limits: list[dict]
    ab_rows: list[dict]
    segments: list[dict]
    caps: dict[tuple[str, str], float | None] = field(default_factory=dict)
    unit_values: dict[str, float] = field(default_factory=dict)
    reservations: list[dict] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)


def gather(ds: Dataset, req: dict) -> CaseEvidence:
    as_of = req["as_of"]
    trace = [f"request {req['case_id']} campaign={req['campaign_id']} as_of={as_of} budget={req['budget_usd']}"]
    scopes = ds.scopes(req["case_id"])
    sids = [s["scope_id"] for s in scopes]
    deliveries = ds.deliveries(sids, as_of)
    dids = [d["delivery_id"] for d in deliveries]
    outcomes = ds.outcomes(dids, as_of)
    secondary = ds.secondary(dids, as_of)
    limits = ds.ad_limits(sids, as_of)
    ab_rows = ds.ab_tests(dids, as_of)
    segments = ds.segments(dids, as_of)
    ads = {a["ad_id"]: a for a in ds.ads(sorted({d["ad_id"] for d in deliveries}))}
    trace.append(f"retrieved scopes={len(scopes)} deliveries={len(deliveries)} outcome_rows={len(outcomes)} "
                 f"secondary_rows={len(secondary)} ad_limits={len(limits)} ab_rows={len(ab_rows)} segments={len(segments)}")

    unit_values = extract_unit_values(req, limits)
    if unit_values:
        trace.append(f"per-ad unit values: {unit_values}")
    by_pair: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for d in deliveries:
        by_pair[(d["ad_id"], d["scope_id"])].append(d)
    pairs = [compute_pair(req, ad, sc, ds_, outcomes, secondary, unit_values.get(ad))
             for (ad, sc), ds_ in sorted(by_pair.items())]

    ev = CaseEvidence(req, scopes, deliveries, ads, pairs, limits, ab_rows, segments, trace=trace)
    ev.unit_values = unit_values
    ev._outcomes, ev._secondary = outcomes, secondary
    ev.caps = _caps(ev)
    return ev


_Q_VALUE = re.compile(r"\$(\d+(?:\.\d+)?)\s+(?:per qualifying \w+\s+)?for (ad_\d+)")
_LIMIT_VALUE = re.compile(r"[Cc]ontribution is \$(\d+(?:\.\d+)?) per qualifying")


def extract_unit_values(req: dict, limits: list[dict]) -> dict[str, float]:
    """Per-ad value per qualifying outcome when the request or a signed limit note gives one.

    Sources, in priority order: signed terms in an ad-limit note (visible by as_of),
    then per-ad terms quoted in the question. The request-level outcome_value_usd is
    the default inside compute_pair.
    """
    vals: dict[str, float] = {}
    for m in _Q_VALUE.finditer(req.get("question", "")):
        vals[m.group(2)] = float(m.group(1))
    for l in sorted(limits, key=lambda l: (l["reported_on"], l["limit_id"])):
        m = _LIMIT_VALUE.search(l.get("reason") or "")
        if m:
            vals[l["ad_id"]] = float(m.group(1))
    return vals


def is_reservation_case(req: dict) -> bool:
    return "full-budget alternatives" in req.get("question", "")


def _caps(ev: CaseEvidence) -> dict[tuple[str, str], float | None]:
    scope_cap = {s["scope_id"]: s["max_spend_usd"] for s in ev.scopes}
    latest_limit: dict[tuple[str, str], dict] = {}
    for l in sorted(ev.limits, key=lambda l: (l["reported_on"], l["effective_on"] or "", l["limit_id"])):
        latest_limit[(l["ad_id"], l["scope_id"])] = l
    caps = {}
    for p in ev.pairs:
        cands = [c for c in (scope_cap.get(p.scope_id),) if c is not None]
        lim = latest_limit.get((p.ad_id, p.scope_id))
        if lim is not None:
            cands.append(float(lim["max_spend_usd"]))
        caps[(p.ad_id, p.scope_id)] = min(cands) if cands else None
    return caps


def is_fundable(ev: CaseEvidence, p: PairMetrics) -> tuple[bool, str]:
    scope = next((s for s in ev.scopes if s["scope_id"] == p.scope_id), None)
    ad = ev.ads.get(p.ad_id, {})
    if scope is None or scope.get("eligible") != 1:
        return False, "scope not eligible"
    if ad.get("ad_source") != "campaign" or ad.get("campaign_id") != ev.request["campaign_id"]:
        return False, "not a client campaign ad"
    if p.outcome_status != "confirmed" or p.rank_value is None:
        return False, f"primary {p.outcome_status}"
    if p.meets_limit is not True:
        return False, f"secondary {p.secondary_status}, meets_limit={p.meets_limit}"
    cap = ev.caps.get((p.ad_id, p.scope_id))
    if cap is not None and cap <= 0:
        return False, "no remaining capacity"
    return True, "ok"


def allocate(ev: CaseEvidence) -> tuple[list[dict], float]:
    """Greedy by rank across all fundable pairs.

    Each pair is limited by its own cap (min of scope cap and ad limit) and by
    what is left of the shared scope cap, so a scope whose best ad has a small
    ad-specific limit can pass its remaining capacity to the next-best ad.
    """
    if is_reservation_case(ev.request):
        return _allocate_reservation(ev)
    budget = float(ev.request["budget_usd"])
    fundable = []
    for p in ev.pairs:
        ok, why = is_fundable(ev, p)
        ev.trace.append(f"pair {p.ad_id}@{p.scope_id}: primary={p.primary_value} ({p.outcome_status}) "
                        f"secondary={p.secondary_value} ({p.secondary_status}) cap={ev.caps.get((p.ad_id, p.scope_id))} -> {why}")
        if ok:
            fundable.append(p)

    scope_left = {s["scope_id"]: s["max_spend_usd"] for s in ev.scopes}
    remaining = budget
    allocations = []
    for p in sorted(fundable, key=lambda p: (-p.rank_value, p.scope_id, p.ad_id)):
        if remaining <= 0:
            break
        limits = [remaining]
        pair_cap = ev.caps.get((p.ad_id, p.scope_id))
        if pair_cap is not None:
            limits.append(pair_cap)
        if scope_left.get(p.scope_id) is not None:
            limits.append(scope_left[p.scope_id])
        amount = _clean(min(limits))
        if amount <= 0:
            continue
        allocations.append({"ad_variant_id": p.ad_id, "scope": {"scope_id": p.scope_id}, "allocation_usd": amount})
        remaining = _clean(remaining - amount)
        if scope_left.get(p.scope_id) is not None:
            scope_left[p.scope_id] = _clean(scope_left[p.scope_id] - amount)
        ev.trace.append(f"allocate {amount} to {p.ad_id}@{p.scope_id} (remaining {remaining})")
    return allocations, remaining


def _clean(x: float) -> float | int:
    x = round(float(x), 2)
    return int(x) if x == int(x) else x


def _allocate_reservation(ev: CaseEvidence) -> tuple[list[dict], float]:
    """Full-budget alternatives: book at most one, only if projected net value > 0.

    projected outcomes = floor(price * historical outcomes / historical spend)
    projected net      = projected outcomes * (unit contribution - incentive) - price
    """
    req = ev.request
    budget = float(req["budget_usd"])
    incentive = float(req.get("incentive_cost_usd") or 0)
    best = None
    for l in ev.limits:
        p = next((p for p in ev.pairs if p.ad_id == l["ad_id"] and p.scope_id == l["scope_id"]), None)
        price = float(l["max_spend_usd"])
        value = ev.unit_values.get(l["ad_id"])
        rec = {"limit_id": l["limit_id"], "ad_id": l["ad_id"], "scope_id": l["scope_id"], "price_usd": price,
               "unit_contribution_usd": value, "incentive_usd": incentive}
        ok, why = (False, "no historical pair") if p is None else is_fundable(ev, p)
        if p is not None and p.outcomes and p.spend_usd > 0 and value is not None:
            proj = math.floor(price * p.outcomes / p.spend_usd + 1e-9)
            net = round(proj * (value - incentive) - price, 2)
            rec.update(historical_outcomes=p.outcomes, historical_spend_usd=p.spend_usd,
                       projected_outcomes=proj, projected_net_usd=net)
            if ok and net > 0 and price <= budget + 1e-9 and (best is None or net > best["projected_net_usd"]):
                best = rec
        rec["eligible"] = ok
        rec["why_not"] = None if ok else why
        ev.reservations.append(rec)
        ev.trace.append(f"reservation {rec}")
    if best is None:
        ev.trace.append("no reservation has positive projected net value; budget unallocated")
        return [], _clean(budget)
    amt = _clean(best["price_usd"])
    ev.trace.append(f"book reservation {best['limit_id']} {best['ad_id']}@{best['scope_id']} for {amt}")
    return ([{"ad_variant_id": best["ad_id"], "scope": {"scope_id": best["scope_id"]}, "allocation_usd": amt}],
            _clean(budget - amt))
