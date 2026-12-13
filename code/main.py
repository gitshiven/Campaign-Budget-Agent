"""Generate campaign plans.

Usage (from the repository root):
  python code/main.py                     # full scored run with the tool-using agent -> output.csv
  python code/main.py --sample            # 37 worked samples -> code/runs/sample_output_pred.csv
  python code/main.py --sample --learn    # ...then compare with the worked plans and update code/memory/lessons.md
  python code/main.py --limit 10          # first N requests (smoke test)
  python code/main.py --mode workflow     # earlier design: fixed pipeline + one narrative call per case
  python code/main.py --no-llm            # deterministic reference planner only, no API calls
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR))

from campaign_agent.agent import run_case  # noqa: E402
from campaign_agent.agent_loop import CampaignAgent, plan_to_row  # noqa: E402
from campaign_agent.tools import CaseTools  # noqa: E402
from campaign_agent.data import Dataset  # noqa: E402
from campaign_agent.writer import COLUMNS  # noqa: E402


def load_env():
    env = REPO / ".env"
    if env.exists():
        import os
        for line in env.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true", help="run the 37 sample requests")
    ap.add_argument("--no-llm", action="store_true", help="deterministic text only")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--model", default=None)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--effort", default=None, help="low | medium | high (default low, or ORCH_EFFORT)")
    ap.add_argument("--mode", choices=["agent", "workflow"], default="agent")
    ap.add_argument("--max-turns", type=int, default=12)
    ap.add_argument("--learn", action="store_true", help="with --sample: distil lessons from mistakes")
    args = ap.parse_args()
    load_env()

    ds = Dataset()
    reqs = ds.requests(sample=args.sample)
    if args.limit:
        reqs = reqs[: args.limit]

    llm = agent = None
    if not args.no_llm and args.mode == "workflow":
        from campaign_agent.llm import NarrativeLLM
        llm = NarrativeLLM(model=args.model, effort=args.effort)
    if not args.no_llm and args.mode == "agent":
        agent = CampaignAgent(model=args.model, effort=args.effort, max_turns=args.max_turns)
        if agent.lessons:
            print(f"loaded {len(agent.lessons.splitlines())} lesson lines from code/memory/lessons.md")
    meter_owner = agent or llm

    run_name = "sample" if args.sample else "scored"
    trace_dir = CODE_DIR / "traces" / run_name
    trace_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    results: dict[str, tuple[dict, dict]] = {}
    done = 0

    def work(req):
        try:
            return _work(req)
        except Exception as e:  # never let one case stop the run: reference planner row, error in the trace
            if meter_owner is not None:
                meter_owner.failures.append(f"{req['case_id']}: {e!r}"[:300])
            row, trace = run_case(ds_local(), req, None)
            trace["error"] = repr(e)
            trace["fallback_to_reference_planner"] = True
            return req["case_id"], (row, trace)

    def _work(req):
        if agent is None:
            return req["case_id"], run_case(ds_local(), req, llm)
        tools = CaseTools(ds_local(), req)
        try:
            rec = agent.run(tools)
            if rec.get("plan") is None:
                agent.failures.append(f"{req['case_id']}: no accepted plan after {rec.get('turns')} turns")
        except Exception as e:  # model/API failure: reference planner fallback, recorded in the trace
            rec = {"error": repr(e)}
            agent.failures.append(f"{req['case_id']}: {e!r}"[:300])
        return req["case_id"], plan_to_row(tools, rec)

    with ThreadPoolExecutor(max_workers=max(1, args.workers if meter_owner else 1)) as pool:
        for cid, (row, trace) in pool.map(work, reqs):
            results[cid] = (row, trace)
            (trace_dir / f"{cid}.json").write_text(json.dumps(trace, ensure_ascii=False, indent=1), encoding="utf-8")
            done += 1
            if done % 25 == 0 or done == len(reqs):
                print(f"  {done}/{len(reqs)} cases", flush=True)

    out_path = (CODE_DIR / "runs" / "sample_output_pred.csv") if args.sample else (REPO / "output.csv")
    if args.limit and not args.sample:
        out_path = CODE_DIR / "runs" / f"output_first{args.limit}.csv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        for req in reqs:
            w.writerow(results[req["case_id"]][0])

    usage = {"run": run_name, "requests": len(reqs), "llm": meter_owner is not None,
             "mode": "deterministic" if meter_owner is None else args.mode,
             "effort": getattr(meter_owner, "effort", None),
             "seconds": round(time.time() - t0, 1), "models": {}}
    if meter_owner is not None:
        for model, m in meter_owner.meter.by_model.items():
            usage["models"][model] = {**m, "estimated_cost_usd": round(meter_owner.meter.cost(model), 4)}
    if meter_owner is not None:
        usage["llm_failures"] = len(meter_owner.failures)
        if agent is not None:
            ag = [t.get("agent") or {} for _, t in results.values()]
            turns = [a.get("turns") or 0 for a in ag]
            usage["agent"] = {"avg_turns": round(sum(turns) / max(len(turns), 1), 2),
                              "fallbacks": sum(1 for _, t in results.values() if t.get("fallback_to_reference_planner")),
                              "cases_replayed_from_cache": sum(1 for a in ag if a.get("from_local_cache")),
                              "generation_seconds_sum": round(sum(a.get("seconds") or 0 for a in ag), 1),
                              "tool_calls": sum(len(c.get("tool_calls", [])) for a in ag for c in a.get("transcript", []))}
    (CODE_DIR / "runs").mkdir(exist_ok=True)
    (CODE_DIR / "runs" / f"usage_{run_name}.json").write_text(json.dumps(usage, indent=1), encoding="utf-8")
    print(f"wrote {out_path} ({len(reqs)} rows) in {usage['seconds']}s")
    if meter_owner is not None:
        usage["llm_failures"] = len(meter_owner.failures)
        if meter_owner.failures:
            print(f"WARNING: {len(meter_owner.failures)} case(s) fell back to the reference planner. "
                  f"First:\n  {meter_owner.failures[0]}")
        if usage.get("agent"):
            print(f"  agent: avg {usage['agent']['avg_turns']} model turns per case, "
                  f"{usage['agent']['fallbacks']} fallbacks")
        for model, m in usage["models"].items():
            print(f"  {model}: {m['calls']} calls ({m['cache_hits_local']} from local cache), "
                  f"in={m['input_tokens']} out={m['output_tokens']} (thinking {m['thinking_tokens']}) "
                  f"cache_read={m['cache_read_input_tokens']} "
                  f"est ${m['estimated_cost_usd']}")
    if args.learn and args.sample and agent is not None:
        from campaign_agent.learning import learn_from_samples
        learn_from_samples(agent, {cid: r for cid, (r, _) in results.items()},
                           {cid: t for cid, (_, t) in results.items()}, reqs)


_tls = __import__("threading").local()


def ds_local() -> Dataset:
    """One sqlite connection per worker thread."""
    if not hasattr(_tls, "ds"):
        _tls.ds = Dataset()
    return _tls.ds


if __name__ == "__main__":
    main()
