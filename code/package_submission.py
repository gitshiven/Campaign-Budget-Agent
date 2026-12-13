"""Build the submission archives from the repository root.

  python code/package_submission.py            # checks output.csv, builds code.zip
  python code/package_submission.py --transcript  # also builds chat_transcript.zip (needs log.txt + agent-trace.zip)

code.zip holds the contents of code/ at its root (unzip it into the starter repository's code/ folder to run).
Excluded: the dataset, .env files, virtual environments, caches (__pycache__, .llm_cache), run scratch (code/runs).
Included: agent, tools, evaluator, prompts (in the code), lessons memory, README, requirements, .env.example,
both evaluation reports and the scored (and sample) agent traces.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import zipfile
from pathlib import Path

CODE = Path(__file__).resolve().parent
REPO = CODE.parent
STAGE = REPO / "submission-stage"
EXCLUDE_DIRS = {"__pycache__", ".llm_cache", "runs", ".venv", "venv", ".git", "node_modules", ".pytest_cache"}
EXCLUDE_FILES = {".env"}
SECRET = re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")
HEADER = ("case_id,allocations_json,unallocated_budget_usd,decision_metrics_json,creative_recommendations_json,"
          "comparisons_json,evidence_refs_json,rationale")


def check_output() -> bool:
    f = REPO / "output.csv"
    raw = f.read_bytes()
    text = raw.decode("utf-8")
    rows = list(csv.DictReader(text.splitlines()))
    req = {r["case_id"] for r in csv.DictReader(open(REPO / "dataset" / "marketing_requests.csv", encoding="utf-8"))}
    ok = True
    def chk(cond, msg):
        nonlocal ok
        print(("  ok   " if cond else "  FAIL ") + msg)
        ok &= bool(cond)
    print("output.csv")
    chk(text.split("\n", 1)[0] == HEADER, "header matches the output contract")
    chk(len(rows) == len(req), f"{len(rows)} records for {len(req)} scored requests")
    chk({r["case_id"] for r in rows} == req, "every case_id matches the scored request file")
    chk(b"\r\n" not in raw, "LF line endings")
    bad = 0
    for r in rows:
        for c in r:
            if c.endswith("_json"):
                try:
                    v = json.loads(r[c])
                    bad += not (isinstance(v, list) and all(isinstance(x, dict) for x in v)) or "\n" in r[c]
                except ValueError:
                    bad += 1
    chk(bad == 0, "every _json cell is a compact single-line array of objects")
    return ok


def build_code_zip() -> Path:
    if STAGE.exists():
        shutil.rmtree(STAGE)
    STAGE.mkdir()
    files = []
    for p in CODE.rglob("*"):
        rel = p.relative_to(CODE)
        if any(part in EXCLUDE_DIRS for part in rel.parts) or p.name in EXCLUDE_FILES or p.is_dir():
            continue
        dest = STAGE / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, dest)
        files.append(rel)
    leaks = [str(f) for f in files if f.suffix in (".py", ".md", ".json", ".txt", ".example", "")
             and SECRET.search((STAGE / f).read_text(encoding="utf-8", errors="ignore"))]
    if leaks:
        sys.exit(f"Refusing to build: possible API key in {leaks}")
    need = ["README.md", "main.py", "requirements.txt", ".env.example", "evaluation/main.py",
            "evaluation/evaluation.md", "evaluation/usage_report.md"]
    missing = [n for n in need if not (STAGE / n).exists()]
    if missing:
        sys.exit(f"Refusing to build: missing {missing}")
    traces = len(list((STAGE / "traces" / "scored").glob("case_*.json")))
    out = REPO / "code.zip"
    if out.exists():
        out.replace(REPO / "code.previous.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(files):
            z.write(STAGE / f, f.as_posix())
    with zipfile.ZipFile(out) as z:
        assert z.testzip() is None
        names = z.namelist()
    print(f"code.zip: {len(names)} files, {out.stat().st_size / 1e6:.1f} MB, {traces} scored agent traces")
    for n in sorted({n.split('/')[0] for n in names}):
        print("  ", n)
    return out


def build_transcript_zip() -> None:
    log, traces = REPO / "log.txt", REPO / "agent-trace.zip"
    if not log.exists() or not traces.exists():
        sys.exit("chat_transcript.zip needs log.txt and agent-trace.zip at the repository root")
    if SECRET.search(log.read_text(encoding="utf-8")):
        sys.exit("Refusing: log.txt appears to contain an API key")
    out = REPO / "chat_transcript.zip"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(log, "log.txt")
        z.write(traces, "agent-trace.zip")
    with zipfile.ZipFile(out) as z:
        print("chat_transcript.zip:", z.namelist())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--transcript", action="store_true")
    a = ap.parse_args()
    if not check_output():
        sys.exit("output.csv failed a check: fix the solution and rerun it (never edit the CSV by hand)")
    build_code_zip()
    if a.transcript:
        build_transcript_zip()
