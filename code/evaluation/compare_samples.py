"""Score the deterministic planner against the 37 worked sample plans.

Checks allocations (ad, scope, amount), unallocated budget, and the primary /
secondary metric values for every pair the worked plan reports.
Run from the repository root:  python3 code/evaluation/compare_samples.py [-v]
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from campaign_agent.data import Dataset  # noqa: E402
from campaign_agent.planner import allocate, gather  # noqa: E402


def key_alloc(a):
    return (a["ad_variant_id"], a["scope"]["scope_id"], round(float(a["allocation_usd"]), 2))


def main(verbose: bool) -> None:
    ds = Dataset()
    gold = {r["case_id"]: r for r in csv.DictReader(open(ds.root / "sample_output.csv", encoding="utf-8"))}
    n = alloc_ok = unalloc_ok = 0
    m_total = m_ok = 0
    for req in ds.requests(sample=True):
        n += 1
        g = gold[req["case_id"]]
        ev = gather(ds, req)
        allocs, rem = allocate(ev)
        a_match = sorted(map(key_alloc, allocs)) == sorted(map(key_alloc, json.loads(g["allocations_json"])))
        u_match = abs(float(rem) - float(g["unallocated_budget_usd"])) < 0.01
        alloc_ok += a_match
        unalloc_ok += u_match

        mine = {(p.ad_id, p.scope_id): p for p in ev.pairs}
        bad_metrics = []
        for gm in json.loads(g["decision_metrics_json"]):
            k = (gm["ad_variant_id"], gm["scope"]["scope_id"])
            m_total += 1
            p = mine.get(k)
            ok = p is not None and _close(p.primary_value, gm["primary"]["value"]) \
                and _close(p.secondary_value, gm["secondary"]["value"]) \
                and p.meets_limit == gm["secondary"]["meets_limit"]
            m_ok += ok
            if not ok:
                bad_metrics.append((k, gm["primary"]["value"], gm["secondary"]["value"], gm["secondary"]["status"],
                                    None if p is None else (p.primary_value, p.secondary_value, p.secondary_status)))

        if verbose and not (a_match and u_match and not bad_metrics):
            print(f"--- {req['case_id']} ({req['objective']}, budget {req['budget_usd']})")
            print("  gold :", sorted(map(key_alloc, json.loads(g["allocations_json"]))), "unalloc", g["unallocated_budget_usd"])
            print("  mine :", sorted(map(key_alloc, allocs)), "unalloc", rem)
            for b in bad_metrics:
                print("  metric mismatch", b)
            print("  Q:", req["question"][:300])

    print(f"allocations exact: {alloc_ok}/{n}   unallocated exact: {unalloc_ok}/{n}   metrics: {m_ok}/{m_total}")


def _close(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(float(a) - float(b)) < 0.011


if __name__ == "__main__":
    main("-v" in sys.argv)
