# Campaign budget agent — HackerRank Orchestrate December 2026

An AI agent that decides, for each request in `dataset/marketing_requests.csv`, which ads to fund, where,
and how much, and explains the plan with metrics, creative recommendations, A/B findings or proposed
tests, and cited evidence.

## Design: a tool-using agent with a critic and memory

```
                 ┌──────────────────────────── agent loop (Claude, one per request) ────────────────────────────┐
 request ──────► │  reads the request ─► chooses tools ─► reads results ─► investigates further ─► drafts plan  │
                 │        ▲                                                                       │             │
                 │        └──────────── check_plan (critic): rule breaks + better options ◄────────┘             │
                 │                                   submit_plan (rejected if a hard rule breaks)                │
                 └───────────────────────────────────────────────────────────────────────────────────────────────┘
                        │ tools (Python, read-only, bound to the request's as_of cutoff)
                        ▼
   get_case_overview · get_performance · get_report_history · get_ab_test · get_video_segments
   inspect_creative (sees ad images / video frames) · get_peer_evidence · check_plan · submit_plan

 lessons.md ◄── learning: sample runs are scored against the worked plans; the model distils its mistakes
                into general lessons that are loaded into its instructions on later runs
```

**The model decides.** It chooses what to investigate (which tools, in what order, in parallel when
independent), interprets the evidence, picks the ads, markets and amounts, writes the explanation, and
designs tests. A typical case takes 3–5 turns: overview and performance, then report history, A/B
results, video segments, the creative itself or competitor evidence as the question requires, then a
critic check and submission.

**Python provides tools and guardrails, not answers.**

| Module | Role |
|---|---|
| `campaign_agent/tools.py` | The agent's tools. Every query is bound to one request and filters out anything published after its `as_of` date, so future evidence is unreachable. `get_performance` is a calculator (spend ÷ qualifying outcomes, net value, secondary rate vs limit, pending vs confirmed) so the agent does not do error-prone arithmetic in its head. `inspect_creative` returns the ad image or video frames (via a bundled ffmpeg) so the agent can look at what viewers saw. |
| `check_plan` / `submit_plan` | The critic. Hard rules (eligible client scope, client ad, confirmed outcomes, confirmed pass on the secondary limit, ad and shared scope caps, budget, reservation rules) are enforced; a plan that breaks one is rejected with reasons and the agent must fix it. Soft hints point out a better passing ad or unused capacity; the agent decides what to do with them. |
| `campaign_agent/agent_loop.py` | The loop: Anthropic Messages API with tools, prompt caching of the growing conversation, up to 12 turns, a full transcript per case. If no plan is accepted (API failure or turn limit), the case falls back to the reference planner and the trace says so. |
| `campaign_agent/learning.py` | Learning from feedback (`--sample --learn`): scores the agent's sample plans against the worked plans, sends the differences plus the agent's own tool trail to the model, and stores at most 10 general lessons in `code/memory/lessons.md` (no case IDs or case numbers). `code/memory/learning_log.md` records each round's score. Only the public worked samples are used. |
| `campaign_agent/data.py`, `metrics.py`, `planner.py`, `writer.py` | Retrieval, the metric engine behind `get_performance`, a deterministic reference planner (a second opinion for the critic's hints and the evaluator; it matches all 37 worked plans), and the CSV writer. |
| `evaluation/main.py` | Evaluator: independent SQL re-derivation of every reported metric and every hard constraint, evidence-cutoff and citation checks, coverage of what the question asked, the agent's behaviour from its trace (tools used, critic checks, rejected submissions, fallbacks), and agreement with the reference planner. One verdict per case. |

### Metric rules used by the tools
Latest snapshot per delivery; a `null` count or `settles_on > as_of` is pending. Cost per outcome = spend ÷
qualifying outcomes (rows whose event is the request's `success_event`); net value = outcomes × (unit value −
incentive) − spend, with per-ad unit values parsed from signed ad-limit notes or the question; secondary rate =
numerator ÷ denominator checked with the request's operator. Reservation requests ("full-budget alternatives")
project outcomes as ⌊price × outcomes ÷ spend⌋ and book at most one, only with positive projected net value.

## Measured comparisons

All numbers come from runs recorded in `log.txt`, `code/memory/learning_log.md`, the usage reports and the traces.
Model: `claude-sonnet-5-5` unless noted. "Exact" means the allocation records and the unallocated budget match the
worked plan exactly.

### Design: reference planner vs one-call workflow vs tool-using agent

| Design | Who decides | Worked samples (37) | Full scored run (500) |
|---|---|---|---|
| Reference planner (`--no-llm`) | Python rules on structured fields | 37/37 exact allocations, 270/270 metrics | $0; cannot read constraints written in prose |
| Workflow (`--mode workflow`): fixed pipeline + one narrative call per case | Python decides, the LLM explains | 37/37 exact (decisions are the planner's) | 500 calls, $3.98 |
| **Agent (default, submitted)**: tool loop + critic + lessons | **The LLM decides** | 35/37 exact before lessons, **37/37 after** | 1,260 model turns (2.52 per case), 1,939 tool calls, 0 fallbacks, $8.56 |

On the scored requests the agent's allocation differs from the reference planner in 52 of 500 cases. A review of
each family of differences found the agent applying constraints stated only in prose that the planner cannot read:
one indivisible booking block ("no partial blocks"), a shared cap across two ads, placement approval that requires a
specific creative, a production rule for slot length, a signed reconciliation that replaces a dashboard count, and a
storefront image showing the wrong address. The last family led to a fix in the metric engine itself (dashboard and
operational snapshots no longer override the signed report).

### Reasoning effort (workflow design, 37 samples)

| Setting | Output tokens | of which thinking | Cost | Evaluator |
|---|---|---|---|---|
| Default (adaptive thinking) | 53,212 | most of it | $0.84 | PASS 37 |
| `--effort low` | 15,057 | 0 | $0.46 | PASS 37 |

The cached responses were about 160 tokens of JSON while about 1,240 output tokens were billed per call; low effort
kept the same verdicts and answered the hardest arithmetic asks correctly on manual review, so the submitted run uses
low effort.

### Output format (workflow design, 37 samples)

Free-form JSON with a 1,500-token cap: 19 of 37 responses were truncated or malformed and fell back, and retries
pushed the run to $2.09. Structured outputs (`output_config` JSON schema) with a 4,000-token cap: 0 fallbacks.

### Learning from feedback (agent, 37 samples)

| Round | Lessons loaded | Exact allocations | Avg turns | Cost |
|---|---|---|---|---|
| 1 | none | 35/37 | 2.35 | $1.00 |
| 2 | 9 (plus critic review at submission) | **37/37** | 2.22 | $0.96 |

Round 1's misses (splitting one market across two ads; leaving spendable budget unallocated) became general lessons;
the agent had also skipped the critic, so its review is now part of `submit_plan`. One over-general lesson was
narrowed by hand and the edit is logged.

### Vision and tool use (agent, 500 scored cases)

| Tool | Calls | Cases |
|---|---|---|
| get_case_overview, get_performance | 500 each | 500 |
| inspect_creative (images and video frames sent to the model) | 105 | 62 |
| get_ab_test | 94 | 94 |
| check_plan | 60 | 60 |
| get_peer_evidence | 60 | 58 |
| get_report_history | 35 | 29 |
| get_video_segments | 34 | 20 |

The agent chooses these itself; media is opened when the question depends on what viewers saw. Haiku 5.5 was used only
for an API smoke test and was not compared for quality.

## Setup

`code.zip` contains the contents of the repository's `code/` folder. Unzip it into `code/` of the starter
repository (next to `dataset/`), then run the commands below from the repository root.

```bash
python -m venv .venv
.venv/bin/pip install -r code/requirements.txt        # Windows: .venv\Scripts\python.exe -m pip install -r code\requirements.txt
cp code/.env.example .env                             # then set ANTHROPIC_API_KEY in .env
```

## Run (from the repository root)

```bash
python code/main.py                       # scored run with the agent -> output.csv
python code/evaluation/main.py            # -> code/evaluation/evaluation.md, usage_report.md
python code/main.py --sample --learn      # worked samples; score vs worked plans; update code/memory/lessons.md
python code/evaluation/compare_samples.py # reference planner vs worked plans (37/37)
python code/package_submission.py         # check output.csv and build code.zip
python code/main.py --mode workflow       # earlier design: fixed pipeline + one narrative call per case
python code/main.py --no-llm              # reference planner only, no API calls
```

Options: `--model` (default `claude-sonnet-5-5`), `--effort low|medium|high` (default `low`), `--max-turns`,
`--workers`, `--limit N`. Environment variables in `code/.env.example`.

Traces: `code/traces/<run>/<case_id>.json` holds every turn of the agent (what it said, each tool call and a
preview of the result, critic verdicts, token usage) plus the final plan.

## Cost and reproducibility
- `code/evaluation/usage_report.md` lists model, calls (turns), input/output/thinking/cache tokens and cost.
- Each case's full agent transcript is cached in `code/.llm_cache/` keyed by model, effort, instructions,
  lessons, tool definitions and request, so rerunning replays the same plans at zero cost. Without the cache,
  wording and occasionally choices can vary between runs; every plan is still checked by the critic and the
  evaluator.
