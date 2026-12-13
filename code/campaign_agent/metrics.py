"""Deterministic metric reconstruction for one (ad, scope) pair.

Rules (all evidence is already cut off at as_of by data.Dataset):
- For each delivery, use the latest snapshot of each event / metric, ignoring snapshots whose measurement
  definition marks them as a dashboard placeholder or operational export (the signed report controls).
- A null count/numerator, or settles_on after as_of, means the value is pending.
- Pairs with several deliveries are pooled (sum spend, sum counts) only when all
  of their snapshots are confirmed; otherwise the pooled value is pending.
"""
from __future__ import annotations

from dataclasses import dataclass, field


def _latest(rows: list[dict], key: str) -> dict[str, dict]:
    """Latest row per delivery for rows already filtered to one event/metric."""
    out: dict[str, dict] = {}
    for r in sorted(rows, key=lambda r: (r["reported_on"], r[key])):
        out[r["delivery_id"]] = r
    return out


NON_AUTHORITATIVE = ("dashboard", "operational")


def authoritative(row: dict) -> bool:
    """Dashboard placeholders and operational exports never decide a count; the signed/reconciled report does."""
    d = (row.get("measurement_definition") or "").lower()
    return not any(w in d for w in NON_AUTHORITATIVE)


def _pending(row: dict | None, value_field: str, as_of: str) -> bool:
    if row is None:
        return True
    if row.get(value_field) is None:
        return True
    return bool(row.get("settles_on")) and row["settles_on"] > as_of


@dataclass
class PairMetrics:
    ad_id: str
    scope_id: str
    delivery_ids: list[str]
    spend_usd: float
    outcomes: int | None
    outcome_status: str            # confirmed | pending | unavailable
    primary_name: str
    primary_value: float | None
    primary_unit: str
    secondary_name: str
    secondary_num: int | None
    secondary_den: int | None
    secondary_value: float | None
    secondary_status: str
    operator: str
    limit: float
    meets_limit: bool | None
    rank_value: float | None       # higher is better; None = not rankable
    refs: list[dict] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "ad_variant_id": self.ad_id,
            "scope": {"scope_id": self.scope_id},
            "spend_usd": round(self.spend_usd, 2),
            "qualifying_outcomes": self.outcomes,
            "primary": {"name": self.primary_name, "unit": self.primary_unit,
                        "value": self.primary_value, "status": self.outcome_status},
            "secondary": {"name": self.secondary_name, "unit": "percent",
                          "value": self.secondary_value, "status": self.secondary_status,
                          "limit": self.limit, "operator": self.operator,
                          "meets_limit": self.meets_limit},
        }


def _num(x):
    try:
        return float(x) if x not in (None, "") else None
    except ValueError:
        return None


def compute_pair(req: dict, ad_id: str, scope_id: str, deliveries: list[dict],
                 outcomes: list[dict], secondary: list[dict], unit_value: float | None = None) -> PairMetrics:
    as_of = req["as_of"]
    dids = [d["delivery_id"] for d in deliveries]
    spend = sum(float(d["spend_usd"] or 0) for d in deliveries)
    refs: list[dict] = []

    # ---- primary: qualifying outcomes ----
    ev = [o for o in outcomes if o["delivery_id"] in dids and o["event"] == req["success_event"]
          and authoritative(o)]
    latest_o = _latest(ev, "report_id")
    o_pending = any(_pending(latest_o.get(d), "count", as_of) for d in dids)
    if not latest_o:
        o_status, n_out = "unavailable", None
    elif o_pending:
        o_status, n_out = "pending", None
    else:
        o_status, n_out = "confirmed", sum(int(latest_o[d]["count"]) for d in dids)
    for d in dids:
        if d in latest_o:
            refs.append({"source_id": latest_o[d]["report_id"], "kind": "outcome"})

    objective = req["objective"]
    value = unit_value if unit_value is not None else (_num(req.get("outcome_value_usd")) or 0.0)
    incentive = _num(req.get("incentive_cost_usd")) or 0.0
    if objective == "net_value":
        p_name, p_unit = "net_value", "USD"
        p_val = None if n_out is None else round(n_out * (value - incentive) - spend, 2)
        rank = None if p_val is None or spend <= 0 else p_val / spend      # net per dollar
    elif objective == "max_confirmed_outcomes":
        p_name, p_unit = "max_confirmed_outcomes", "count"
        p_val = n_out
        rank = None if n_out is None else float(n_out)
    else:
        p_name, p_unit = "cost_per_outcome", "USD"
        p_val = None if not n_out else round(spend / n_out, 2)
        rank = None if p_val is None else -p_val                          # cheaper is better
        if n_out == 0 and o_status == "confirmed":
            o_status = "unavailable"

    # ---- secondary: limited metric ----
    sec = [s for s in secondary if s["delivery_id"] in dids and s["metric"] == req["secondary_metric"]]
    latest_s = _latest(sec, "report_id")
    s_pending = any(_pending(latest_s.get(d), "numerator", as_of) for d in dids)
    num = den = s_val = None
    if not latest_s:
        s_status = "unavailable"
    elif s_pending:
        s_status = "pending"
    else:
        num = sum(int(latest_s[d]["numerator"]) for d in dids)
        den = sum(int(latest_s[d]["denominator"] or 0) for d in dids)
        if den > 0:
            s_val, s_status = round(100.0 * num / den, 2), "confirmed"
        else:
            s_status = "unavailable"
    for d in dids:
        if d in latest_s:
            refs.append({"source_id": latest_s[d]["report_id"], "kind": "secondary"})

    op, limit = req["secondary_operator"], float(req["secondary_limit_pct"])
    if s_val is None:
        meets = None
    else:
        meets = s_val <= limit + 1e-9 if op == "<=" else s_val >= limit - 1e-9

    return PairMetrics(ad_id, scope_id, dids, spend, n_out, o_status, p_name, p_val, p_unit,
                       req["secondary_metric"], num, den, s_val, s_status, op, limit, meets,
                       rank, refs)
