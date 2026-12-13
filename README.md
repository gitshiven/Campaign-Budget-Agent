# Campaign Budget Agent

A tool-using LLM agent that decides how to split marketing budgets across ads and placements, explains every
decision with cited evidence, inspects the ad creative itself (images and video frames), and learns from feedback.
Built in 24 hours for the **HackerRank Orchestrate December 2026** hackathon ("Are the Campaigns Working?").

| | |
|---|---|
| **Requests solved** | 500 client budget decisions, 0 fallbacks |
| **Accuracy on worked examples** | 35/37 exact before learning → **37/37 after** |
| **Judgement over rules** | overruled a rule-based planner in 52 cases where the request had constraints written only in prose |
| **Vision** | inspected ad images or video frames in 62 cases |
| **Cost** | $8.56 for 500 requests (~$0.017 each), 2.5 model turns per request |
| **Evaluation** | independent evaluator: 0 hard-rule failures across 500 decisions |

## The problem

An agency runs campaigns for 30 brands. Each request asks which ads to fund, in which placements, and how much,
under a budget, a cutoff date and a quality limit (for example "uninstall rate ≤ 10%"). The evidence is spread across
SQLite tables (deliveries, outcome snapshots that may still be pending, secondary metrics, ad-specific limits, A/B
tests, per-second video engagement), campaign briefs, and the ad media. Many requests add constraints in plain text:
"book at most one complete block", "the shared cap covers both ads", "the storefront image must show the correct
address". The output is a plan per request with allocations, metrics, creative recommendations, test analysis or
proposals, cited evidence and a rationale.

## How it works

```
                 ┌──────────────────────────── agent loop (Claude Sonnet, one per request) ──────────────────────────┐
 request ──────► │  reads the request ─► chooses tools ─► reads results ─► investigates further ─► drafts plan       │
                 │        ▲                                                                       │                  │
                 │        └──────────── check_plan (critic): rule breaks + better options ◄────────┘                  │
                 │                    submit_plan: rejected if a hard rule breaks; first submission reviewed once     │
                 └────────────────────────────────────────────────────────────────────────────────────────────────────┘
                        │ tools (Python, read-only, locked to the request's cutoff date)
                        ▼
   get_case_overview · get_performance · get_report_history · get_ab_test · get_video_segments
   inspect_creative (images / video frames to the model) · get_peer_evidence · check_plan · submit_plan

 memory/lessons.md ◄── learning: sample runs scored against worked plans → model distils general lessons
 evaluation/main.py ── independent review of every decision → evaluation.md + usage_report.md
```

- **The LLM decides**: what to investigate, which ads, placements and amounts, the explanation, creative edits and
  test designs.
- **Code provides tools and guardrails**: data access with the cutoff enforced in one place, an arithmetic
  calculator, a critic that rejects plans breaking hard rules (eligibility, pending evidence, caps, budget) and
  challenges the first submission once, format validation, per-case fallback, and an independent evaluator.
- **It learns**: mistakes on the worked samples, with the agent's own tool trail, are distilled by the model into at
  most 10 general lessons that are loaded into later runs (reviewed by a human; scored requests never feed back).

### Example: the agent looks at the image
*case_639* — "Check the address visible in the asset before authorizing spend." The agent pulled performance and the
A/B test, then called `inspect_creative`, saw the storefront photo showed another town's address, and held the
whole budget. The critic pointed out that a passing ad had spare capacity; the agent resubmitted unchanged with its
reason, and recommended fixing the footer address after the production lock. A rule-based planner would have funded
the ad. Full trace: [`examples/traces/case_639.json`](examples/traces/case_639.json).

### Example: the agent overrules the critic
*case_54* — "Book at most one complete block. No partial blocks." The agent projected 11 vs 7 retained orders for the
two blocks, booked the $150 block, and when the critic suggested the other ad ranked better on raw outcomes, it
replied that the ranking ignores block price. Trace: [`examples/traces/case_54.json`](examples/traces/case_54.json).

## Measured comparisons

| Design | Who decides | Worked samples | Full run (500) |
|---|---|---|---|
| Reference planner | Python rules | 37/37 | can't read prose constraints |
| One-call workflow | Python decides, LLM explains | 37/37 | $3.98 |
| **Tool-using agent** | **LLM decides** | 35/37 → **37/37** after lessons | $8.56, 0 fallbacks |

- Reasoning effort: default adaptive thinking used 53k output tokens on 37 samples ($0.84); low effort used 15k
  ($0.46) with the same verdicts.
- Free-form JSON: 19/37 truncated or malformed; structured outputs: 0.

More in [`docs/TECHNICAL_README.md`](docs/TECHNICAL_README.md) and [`docs/DESIGN_NOTES.md`](docs/DESIGN_NOTES.md)
(every file and function, domain rules, build history with the bugs found and fixed, and known limits).

## Run it

The challenge data belongs to HackerRank and isn't included. Clone their starter repository and put this `code/`
folder inside it:

```bash
git clone https://github.com/interviewstreet/hackerrank-orchestrate-december26.git
cd hackerrank-orchestrate-december26
cp -r /path/to/campaign-budget-agent/code/* code/
python -m venv .venv && .venv/bin/pip install -r code/requirements.txt   # Windows: .venv\Scripts\python.exe -m pip install -r code\requirements.txt
cp code/.env.example .env                                               # add your ANTHROPIC_API_KEY

python code/evaluation/compare_samples.py   # reference planner vs the 37 worked samples (no API calls)
python code/main.py --sample --learn        # agent on the samples, then update lessons
python code/main.py                         # full run -> output.csv
python code/evaluation/main.py              # evaluation.md + usage_report.md
```

## Repository layout

```
code/
  main.py                    entry point (agent by default; --mode workflow, --no-llm, --sample, --learn)
  campaign_agent/
    agent_loop.py            the agent loop, prompt, caching, fallback, row building
    tools.py                 the 9 tools, the critic, format validation, image/video-frame extraction
    data.py                  SQLite access with the cutoff enforced
    metrics.py               metric engine (pending, authoritative snapshots, primary/secondary)
    planner.py               evidence gathering + deterministic reference planner
    writer.py                output columns and evidence references
    learning.py              learning from feedback on worked samples
    llm.py, agent.py         earlier one-call workflow design (kept for comparison) and shared helpers
  evaluation/                independent evaluator, sample comparison, usage report
  memory/                    learned lessons and the learning log
examples/                    real agent traces and example answers
docs/                        technical README and design notes
```

## Tech

Python 3.13 · Anthropic Messages API (Claude Sonnet 5.5: tool use, vision, structured outputs, prompt caching,
effort control) · SQLite · ffmpeg (via imageio-ffmpeg) · pydantic.

## Notes

- Built with Claude as an AI coding assistant; the design decisions — including rebuilding a fixed pipeline into a
  tool-using agent — and the review of every result were mine.
- The campaign data in the challenge is synthetic.
- Known limits: no ground truth for the 500 scored requests (evidence is the worked samples, the evaluator and
  manual review); numbers inside the free-text rationale are not automatically re-checked; prompt injection in data
  fields was not red-teamed. See [`docs/DESIGN_NOTES.md`](docs/DESIGN_NOTES.md#9-limits-and-honest-weak-spots).

## License

MIT for the code in this repository. The challenge dataset and problem statement are HackerRank's.
