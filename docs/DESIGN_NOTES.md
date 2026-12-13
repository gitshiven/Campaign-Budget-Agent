# Campaign Budget Agent — design notes

HackerRank Orchestrate, December 2026 edition ("Are the Campaigns Working?"). Built by Shiven on 12–13 December 2026
with Claude (Opus 5.5) as the coding assistant. The submitted agent runs on Claude Sonnet 5.5 through the Anthropic API.

These notes cover the challenge, the design, every file and function, the domain rules, how the agent reasons, how it
is checked, how it learns, what went wrong while building it and how it was fixed, the measured results and the known
limits.

---

## 1. The challenge

**Scenario.** A marketing agency runs ad campaigns for 30 client brands (Starbucks, Samsung, Amul, Nike, Stripe…).
For each of **500 client requests** the system must decide **which ads to fund, in which placements ("scopes"), and
how to split a budget**, and explain why. Some requests also ask for a creative edit (e.g. "move the strongest moment
of the video to the opening"), an analysis of a completed A/B test, or a proposed new test with its cost and timing.

**Inputs (in `dataset/`).**
- `marketing_requests.csv` — the 500 scored requests. Each row: `case_id`, `campaign_id`, a free-text `question`,
  `as_of` (the decision cutoff date), `decision_deadline`, `budget_usd`, `objective` (`cost_per_outcome`,
  `net_value` or `max_confirmed_outcomes`), `success_event`, optional `outcome_value_usd` / `incentive_cost_usd`,
  and the **secondary limit** (`secondary_metric`, `secondary_operator` `<=` or `>=`, `secondary_limit_pct`).
- `sample_marketing_requests.csv` + `sample_output.csv` — 37 worked examples with the expected answer.
- 8 SQLite databases: `case_scopes` (which placements a case may use, eligibility, spend cap), `delivery_report`
  (spend, impressions, clicks per ad per scope per date), `outcome_reports` (counts of events like orders, with
  `reported_on`, `settles_on`, `measurement_definition`), `secondary_reports` (numerator/denominator for the limited
  metric), `ad_limits` (ad-specific caps with free-text notes), `ab_tests` (completed comparisons), `ads` (copy, CTA,
  media path, client vs peer), `video_segment_metrics` (per-second engagement and CTA clicks).
- `campaign_briefs/*.md` — one brief per brand.
- `media/` — the actual ad images (.jpg) and videos (.mp4).

**Output.** `output.csv` with exactly 8 columns: `case_id, allocations_json, unallocated_budget_usd,
decision_metrics_json, creative_recommendations_json, comparisons_json, evidence_refs_json, rationale`. Every
`_json` cell is a compact JSON array of objects (`dataset/output_json.md` defines the objects).

**Deliverables.** `output.csv`; `code.zip` (code, README, evaluator, `evaluation/evaluation.md` with one verdict per
case, `evaluation/usage_report.md` with tokens and cost, and the scored agent traces); `chat_transcript.zip`
(`log.txt` + `agent-trace.zip` of the coding-assistant session); then a **30-minute voice interview with an AI
judge**.

**Scoring signals.** Code quality, output quality, the AI chat transcript (did the participant lead the build?), and
the interview (can they defend the architecture?). The grading notes also said: read the CSV files and local media,
exact schema, include an evaluation workflow, no hardcoded answers, and prefer LLMs/VLMs, structured prompting,
evaluation pipelines and model comparison over purely deterministic or regex code.

---

## 2. Summary

"It's a tool-using AI agent. For each request, Claude Sonnet investigates the case through nine read-only tools that
are locked to the request's cutoff date — case overview, a performance calculator, report history, A/B results,
video segments, the actual ad images and video frames, and competitor evidence. It decides the allocation itself,
submits it, and a critic in code rejects anything that breaks a hard rule and challenges the first submission once
with improvement hints, which the agent can act on or justify. It learns between runs: its mistakes on the 37 worked
samples are distilled into general lessons that are loaded into its instructions. It scored 35/37 before learning
and 37/37 after, ran all 500 cases with zero fallbacks for $8.56, and in 52 cases it correctly overruled the
rule-based reference because the request contained constraints written in prose that rules can't read."

---

## 3. Architecture

```
                 ┌──────────────────────────── agent loop (Claude Sonnet, one per request) ──────────────────────────┐
 request ──────► │  reads the request ─► chooses tools ─► reads results ─► investigates further ─► drafts plan       │
                 │        ▲                                                                       │                  │
                 │        └──────────── check_plan (critic): rule breaks + better options ◄────────┘                  │
                 │                    submit_plan: rejected if a hard rule breaks; first submission reviewed once     │
                 └────────────────────────────────────────────────────────────────────────────────────────────────────┘
                        │ tools (Python, read-only, bound to the request's as_of cutoff)
                        ▼
   get_case_overview · get_performance · get_report_history · get_ab_test · get_video_segments
   inspect_creative (ad images / video frames to the model) · get_peer_evidence · check_plan · submit_plan

 memory/lessons.md ◄── learning: sample runs scored against worked plans → model distils general lessons
 evaluation/main.py ── independent review of every case → evaluation.md (+ usage_report.md)
```

**Division of labour (the core design decision).**
- **The LLM decides**: what to investigate, which ads/scopes/amounts, the explanation, creative ideas, tests.
- **Python provides tools and guardrails**: data access with the date cutoff enforced, an arithmetic calculator, a
  critic that enforces hard business rules, format validation, a fallback, and an independent evaluator.
- Why: the scoring checks hard constraints exactly (cutoff, caps, budget, limits), and code gets those right every
  time; the requests also contain judgement calls written in prose (booking blocks, approvals, image content) that
  only a language/vision model can handle.

### Life of one request (real trace: case_639, Amul, $150)
Question (abridged): "The Panchvati, Nashik parlour needs a rollout decision. Both arms use the same storefront image.
Check the address visible in the asset and the production rule… a rollout ad can use Panchvati copy with a creative
that shows the correct location or no other store address. Production is locked… What can go live, and what did the
historical test isolate?"

1. Turn 1 — the agent calls `get_case_overview` and `get_performance` in parallel.
2. Turn 2 — it decides it needs to **look at the image** (`inspect_creative ad_188`) and read the A/B test
   (`get_ab_test ab-test_639`: Marathi vs English copy).
3. It sees the storefront in the image shows a **Waluj, Sambhajinagar address**, not Panchvati.
4. Turn 3 — submits **no allocation** ($150 unallocated). The critic's first-submission review says "$150 is
   unallocated while ad_188 passes every rule and has spare capacity."
5. Turn 4 — the agent resubmits unchanged and justifies it: "The locked storefront image shows a Waluj,
   Sambhajinagar address… production rules allow only a correct-location or no-address creative… Marathi copy performs
   better ($4.28 vs $7.23) but can't run with this image." Plus a creative recommendation to fix the footer address
   after the deadline. Accepted.
6. The rule-based reference planner would have funded the ad. This is why the LLM decides.

### Second real trace: case_54 (Samsung, $160, "book at most one complete block, no partial blocks")
The agent computed the projection itself (150/1453.08×108 = 11 retained orders vs 71/1453.08×156 = 7), submitted the
$150 block, the critic suggested the other ad ranks better on raw outcomes and $10 is unused, and the agent
resubmitted unchanged: "Only one complete block is allowed, so $10 stays unallocated. The critic's raw-outcome ranking
ignores block price." Accepted. The critic advises; the agent decides.

---

## 4. Every file and what it does

Everything lives in `code/` (the contents of `code.zip`). Run commands from the repository root.

### `main.py` — entry point
- `python code/main.py` runs the scored requests with the agent and writes `output.csv` at the repo root.
- Flags: `--sample` (37 worked samples → `code/runs/sample_output_pred.csv`), `--learn` (with `--sample`: score and
  update lessons), `--limit N`, `--model`, `--effort low|medium|high`, `--max-turns`, `--workers` (default 6
  parallel cases), `--mode workflow` (earlier design), `--no-llm` (reference planner only).
- `load_env()` reads `.env` at the repo root (API key, model, effort).
- `work()` / `_work()`: per request, build `CaseTools`, run `CampaignAgent.run`, convert with `plan_to_row`. Any
  exception falls back to the reference row and is recorded — one case can never stop the run.
- `ds_local()`: one SQLite connection per worker thread (SQLite connections are not thread-safe).
- Writes per-case traces to `code/traces/<run>/<case_id>.json` and `code/runs/usage_<run>.json`; prints turns,
  fallbacks, tokens and estimated cost.

### `campaign_agent/agent_loop.py` — the agent
- `AGENT_PROMPT`: the system prompt — role, how to work (start with overview + performance, investigate what the
  question needs, call independent tools together, check then submit), the client's hard rules, the objective
  rules, the reservation rule, and what to submit with length limits.
- `CampaignAgent.__init__`: Anthropic client, model (default `claude-sonnet-5-5`), effort (default `low`), max 12
  turns, 6,000 output tokens per turn; loads `memory/lessons.md` and appends it to the system prompt.
- `CampaignAgent.run(tools)`: the loop. Sends the request (only the request — no data); each turn, reads the model's
  `tool_use` blocks, executes every tool, returns `tool_result` blocks (text JSON or images), stops when
  `submit_plan` is accepted; nudges up to twice if the model stops without submitting. Records a transcript (what the
  model said, each tool call and a result preview, usage per turn). Caches accepted transcripts in
  `code/.llm_cache/agent_<case>_<hash>.json`; the hash covers model, effort, system prompt + lessons, tool
  definitions and the request, so a rerun replays identical plans for free.
- `_call`: one Messages API call with `tools`, the system prompt marked for caching, **top-level
  `cache_control`** (caches the growing conversation), and `output_config={"effort": ...}`; retries transient
  errors with backoff, fails fast on 400/401/403/404 and on programming errors.
- `plan_to_row` / `_plan_to_row`: turns the accepted plan into the 8 CSV columns. Allocations and rationale come from
  the agent; `decision_metrics_json` is computed by the metric engine for every eligible pair; completed comparisons
  are measured in code and the agent's findings replace the default text; proposed tests get a default decision rule
  if empty; creative recommendations and extra evidence are kept only if their IDs exist. Any failure → reference plan.
- Helpers: `_request_view` (what the model sees of the request), `_usage` (tokens incl. thinking), `_block_to_dict`
  (passes text/tool_use/thinking blocks back correctly).

### `campaign_agent/tools.py` — the tools, the critic, the format check
- `TOOL_SPECS`: JSON schemas and descriptions for the 9 tools (this is what the model sees).
- `CaseTools(ds, req)`: bound to one request. On creation it gathers all evidence visible by `as_of`, computes the
  reference plan (used only for critic hints), measures completed comparisons, and builds `known_ids` (every source
  ID the case may cite).
- `run(name, args)`: dispatches a tool; errors are returned to the model as messages instead of crashing.
- Tools:
  - `t_get_case_overview` — brief, scopes (market, audience, placement, eligible, cap), ads (copy, CTA, media type,
    client/peer), deliveries, ad limits with their notes, completed comparison IDs, reservation flag, per-ad unit values.
  - `t_get_performance` — the calculator: per ad×scope spend, qualifying outcomes, primary metric, secondary
    counts/rate vs limit, confirmed/pending, effective cap, fundable-by-rules + blocker, other funnel events,
    source IDs; reservation projections when relevant.
  - `t_get_report_history` — raw outcome and secondary snapshots for a delivery (only this case's deliveries or
    peer deliveries already retrieved — closes a cross-case leak found in testing).
  - `t_get_ab_test` — one completed comparison with each arm measured.
  - `t_get_video_segments` — per-segment playbacks and CTA clicks with CTA rate.
  - `t_inspect_creative` — returns the ad image (base64 JPEG/PNG) or video frames extracted with ffmpeg
    (`imageio-ffmpeg`, default start/middle/end or requested seconds, scaled to 480 px).
  - `t_get_peer_evidence` — competitor deliveries by delivery ID or brand.
  - `t_check_plan` — the critic on a draft.
  - `t_submit_plan` — final answer: format check → hard rules → one-time review of hints → accept.
- `_validate(allocations)` — the critic. **Hard violations**: unknown scope, no evidence for the pair, ineligible
  scope, peer or non-client ad, pending/unavailable outcomes, secondary pending or failing the limit, above the
  pair's effective cap, scope total above the shared scope cap, total above budget, reservation rules (full price,
  positive projected net, at most one). **Hints**: a better-ranked passing ad in a funded scope is unfunded; money on
  a weaker ad while a better one has room under its own cap; budget left while a passing pair has spare capacity.
  Verified: the critic raises zero violations and zero hints on the correct reference plan for all 537 cases.
- `normalize_plan(plan)` — parses JSON-encoded fields and checks every list item is an object with its required
  keys; returns exact format errors to the model.
- `_explain` — turns rule failures into readable sentences ("uninstall_rate 12% fails the <= 10% limit").
- Media helpers: `_ffmpeg`, `_duration`, `_video_frames`.

### `campaign_agent/data.py` — data access
- `Dataset`: attaches all 8 SQLite files to one in-memory connection. Every time-stamped query filters
  `reported_on <= as_of` (deliveries by `delivery_date`; ad limits also by `effective_on`). This is the single place
  the cutoff is enforced.
- `requests()`, `brief(campaign_id)`, `scopes`, `deliveries`, `outcomes`, `secondary`, `ad_limits`, `ab_tests`,
  `segments`, `ads`.

### `campaign_agent/metrics.py` — the metric engine
- `compute_pair(req, ad, scope, deliveries, outcomes, secondary, unit_value)` → `PairMetrics`.
- Rules: latest snapshot per delivery; **a null count or `settles_on` after `as_of` = pending**; snapshots whose
  `measurement_definition` says *dashboard* or *operational* are ignored (the signed report controls); deliveries
  of the same ad×scope are pooled only if all are confirmed.
- Primary: cost per outcome = spend ÷ qualifying outcomes; net value = outcomes × (unit value − incentive) − spend
  (ranked per dollar); max confirmed outcomes = count. Secondary rate = numerator ÷ denominator × 100, checked with
  the request's operator.

### `campaign_agent/planner.py` — evidence gathering and the reference planner
- `gather(ds, req)` → `CaseEvidence` (scopes, deliveries, ads, pairs with metrics, limits, A/B rows, segments,
  caps, trace).
- `extract_unit_values` — per-ad contribution parsed from signed ad-limit notes ("Contribution is $9.20 per
  qualifying order") or the question ("$22 per qualifying unit for ad_09").
- `is_reservation_case` / `_allocate_reservation` — "full-budget alternative" requests: projected outcomes =
  ⌊price × outcomes ÷ spend⌋, projected net = projected × (contribution − incentive) − price, book at most one,
  only if positive.
- `_caps`, `is_fundable`, `allocate` — the deterministic reference: fund the best passing pairs first up to
  min(scope cap, ad limit) and the shared scope cap; leftover unallocated. Matches all 37 worked plans. Used as the
  critic's second opinion, the fallback, and the evaluator's comparison — **not** to make the submitted decisions.

### `campaign_agent/writer.py` — output columns
- `decision_metrics` (every eligible client pair), `comparisons_analyzed` (arms measured, `varied` / `held_fixed`
  parsed from the test design text, default finding), `best_segment` (highest CTA rate), `evidence_refs` (case,
  eligible scopes, every outcome/secondary report used, ad limits, comparisons, the cited video segment),
  `rationale` (fallback text), `row` (compact JSON, one line).

### `campaign_agent/learning.py` — learning from feedback
- `score(rows, reqs)` — compares the agent's sample plans with the worked plans (allocations, unallocated, whether a
  test or creative recommendation was expected).
- `learn_from_samples` — sends the mistakes with the agent's own tool trail and critic feedback to the model and asks
  for at most 10 **general** lessons (no case IDs, ad IDs or case numbers), merged with existing ones, via a JSON
  schema. Writes `memory/lessons.md` and appends the score to `memory/learning_log.md`. Only public samples are used.

### `campaign_agent/llm.py` and `campaign_agent/agent.py` — the earlier workflow design (still runnable)
- `--mode workflow`: deterministic plan + one narrative call per case (`NarrativeLLM`) with structured output. Kept
  for comparison. `llm.py` also holds `PRICES` and the `UsageMeter` used by both designs.
- `agent.py` has shared helpers used by the agent: `peer_references` (competitor retrieval), `_other_events`
  (funnel counts), `_default_rule` (fallback decision rule for a proposed test).

### `memory/lessons.md` and `memory/learning_log.md`
- 10 general lessons, e.g. "Fill the best eligible ad to its cap before adding a second ad", "When an earlier test
  changed more than one thing, say it cannot credit the claimed cause", "Use the exact counting rule in the
  question".
- The log: round 1 35/37 (5 differences), round 2 37/37, and a human review that narrowed one over-general lesson.

### `evaluation/main.py` — the evaluator
- Independent of the agent's planner: re-derives metrics with its own SQL.
- Per case, three stages + agent behaviour:
  - **Evidence**: cited IDs exist, belong to the case, published by `as_of`.
  - **Reasoning**: every reported primary/secondary value recomputed; completed comparisons analyzed; explicit asks
    for creative/tests answered; priced tests carry a cost estimate.
  - **Decision**: eligible scope, client ad, caps, budget reconciliation, funded pairs confirmed and passing.
  - **Agent behaviour** (from the trace): tools used, critic checks, rejected submissions, fallbacks.
  - Agreement with the reference planner → WARN (review), never FAIL.
- Writes `evaluation/evaluation.md` (one verdict per case) and `evaluation/usage_report.md`.
- `evaluation/compare_samples.py` — the reference planner vs the 37 worked plans (37/37, 270/270 metrics).

### Other files
- `README.md` — setup, run commands, design, measured comparisons, cost and reproducibility.
- `requirements.txt` — `anthropic>=0.40`, `imageio-ffmpeg>=0.5` (bundled ffmpeg for video frames on Windows).
- `.env.example` — `ANTHROPIC_API_KEY`, `ORCH_MODEL=claude-sonnet-5-5`, `ORCH_MAX_OUTPUT_TOKENS`, `ORCH_EFFORT=low`.
- `check_api.py` — connectivity diagnostic (found the Anaconda base-environment SDK clash).
- `package_submission.py` — checks `output.csv` against the contract, stages and zips `code.zip`, refuses if it finds
  an API key, builds `chat_transcript.zip`.
- `traces/scored/*.json` (500) and `traces/sample/*.json` (37) — every turn of every case.

---

## 5. Domain rules (what "correct" means)

1. **Cutoff.** Evidence published after `as_of` does not exist. Enforced in `data.py` for every query.
2. **Pending.** A null count or a `settles_on` date after `as_of` means the result is not settled; pending evidence
   cannot justify spend.
3. **Authoritative counts.** Dashboard placeholders and operational exports never decide a count; the signed or
   reconciled report does.
4. **Eligibility.** Only scopes marked eligible for this case, and only the client's own campaign ads. Peer
   (competitor) ads are benchmarks and idea sources, never funded.
5. **Primary metric** by objective (cost per outcome, net value, confirmed outcomes); only rows whose event equals
   the request's `success_event` count.
6. **Secondary limit** with the request's operator (`<=` for things like uninstall rate, `>=` for things like
   retention). A fundable ad needs a confirmed pass.
7. **Caps.** An ad limit caps one ad in one scope; a scope cap is shared by all ads in that scope. When the best ad
   hits its own limit, the rest of the scope cap can go to the next-best passing ad.
8. **Budget.** Never exceed it; what the evidence can't support stays unallocated (`unallocated_budget_usd`).
9. **Comparisons.** Credit an element only when the test isolates it (same audience, placement, offer).
10. **Prose constraints** in the question or signed notes (indivisible blocks, shared caps, required creative,
    production rules) override the generic greedy rule — this is the agent's job.

---

## 6. Prompting and API techniques

- **Tool use** with JSON-schema tool definitions; the model can call several tools in one turn.
- **Structured submission**: `submit_plan` has a schema; `normalize_plan` enforces it and returns exact errors.
- **Effort control**: `output_config={"effort": "low"}`. Measured: default adaptive thinking used ~1,240 output
  tokens per call for ~160 tokens of answer; low effort kept the same quality at a fraction of the cost.
- **Prompt caching**: the system prompt is a cache breakpoint and top-level `cache_control` caches the growing
  conversation, so each turn re-reads earlier turns at the cache-read price. In the full run: 6.5M cache-read tokens
  vs 3.5k uncached input tokens.
- **Vision**: images and frames are sent as base64 image blocks in tool results.
- **Memory**: lessons appended to the system prompt.
- **Determinism/reproducibility**: SDK 2.20 has no `temperature` parameter; reproducibility comes from the transcript
  cache (identical plans on rerun) and the code checks.

---

## 7. Measured results

| Item | Result |
|---|---|
| Reference planner vs worked samples | 37/37 allocations, 37/37 unallocated, 270/270 metrics |
| Agent, learning round 1 (no lessons) | 35/37 exact, 2.35 turns/case, $1.00 for 37 |
| Agent, learning round 2 (9 lessons + critic review at submit) | **37/37 exact**, 2.22 turns/case, $0.96 |
| Full scored run (agent, Sonnet 5.5, low effort) | 500 cases, **0 fallbacks**, 1,260 model turns (2.52/case), 1,939 tool calls, **$8.56** (~$0.017/case) |
| Evaluator on the submitted output | **PASS 445, WARN 55, FAIL 0** (52 WARN = agent differs from reference; reviewed) |
| Vision use | `inspect_creative` 105 calls in 62 cases |
| Other tool use | A/B test 94 cases, peer evidence 58, critic `check_plan` 60, report history 29, video segments 20 |
| Earlier workflow design, full run | 500 calls, $3.98 |
| Effort comparison (37 samples) | default: 53,212 output tokens, $0.84; low: 15,057 tokens, 0 thinking, $0.46; same verdicts |
| Free-form JSON vs structured output | 19/37 truncated or malformed ($2.09 with retries) vs 0 failures |

**The 52 disagreements with the reference planner.** Reviewed by family; the agent was applying constraints only
stated in prose: one indivisible block ("no partial blocks", case_54/197), a shared cap across two ads (case_82),
placement approval requiring a specific creative (case_61/516), a production rule on slot length (case_249), a
signed reconciliation replacing a dashboard count (case_323 — led to a metric-engine fix), clearance excluding an
animated cut (case_614), and a storefront image with the wrong address (case_639).

---

## 8. Build history: what went wrong and how it was fixed

| Time (Sat) | Problem | Fix / decision |
|---|---|---|
| 12:12 | Problem email link unreadable | Cloned the public starter repo, read the spec |
| 12:40 | First allocator 35/37 | Shared scope capacity passes to the next-best ad → 37/37 |
| ~13:00 | Net-value requests with blank unit value; "full-budget alternative" requests | Parse per-ad contribution from signed notes / question; reservation projection rule |
| 13:20 | All LLM calls silently failing | SDK 2.20 removed `temperature`; removed it, fail fast on non-retryable errors, visible fallback warning |
| 13:28 | "Connection error" | Diagnostic script → Anaconda base env clash (`process() takes no keyword arguments`) → project venv |
| 13:47 | 19/37 malformed JSON, $2.09 | Output hit max_tokens → structured outputs (JSON schema), higher cap, length limits |
| 15:25 | Rationale too long, filler creative recs, evaluator false alarms | Prompt limits, default decision rule, tighter ask-detector |
| 16:05 | Hidden thinking = ~80% of output cost | Effort setting (`low`), thinking tokens reported |
| 16:38 | Funnel ratios and $0-cap markets missing from context | Other events + scope capacity notes |
| 16:58 | Competitor ("peer") questions unanswerable | Peer retrieval by delivery ID or brand |
| 17:08 | **"Is it really an agent?"** — it was a fixed workflow | **Participant's decision: rebuild as a tool-using agent that decides and learns** |
| 17:10 | Agent build | tools.py, agent_loop.py, learning.py; caught a cross-case data leak in testing; fake-model end-to-end test |
| 17:35 | Agent skipped the critic, 2 misses | Critic review built into `submit_plan` (once), misallocation hint; 0 hints on 537 correct plans |
| 17:39 | One lesson over-learned from a single case | Human review narrowed it; logged |
| 17:42 | Full run crashed on a malformed field | Format validation at submission + tolerant row builder + per-case isolation |
| 17:51 | Dashboard snapshots counted in metrics | Ignore dashboard/operational snapshots (agent had it right) |
| 18:13 | Usage report described the cached replay | Report now states turns, tool calls, replays and generation time from traces |
| Sun 10:28 | Model comparison only in the log | "Measured comparisons" section in the README |

---

## 9. Limits and honest weak spots

- **No ground truth for the 500 scored cases.** Correctness evidence = 37/37 on samples, 0 hard-rule failures,
  independent recomputation, manual review of disagreement families.
- **Numbers in the rationale are not automatically re-checked** (citations are; allocations are; metric values come
  from code).
- **Critic hints come from a planner that can't read prose.** The agent must sometimes override them (it did,
  correctly, in the cases reviewed); a weaker model might follow a wrong hint.
- **Prompt injection** in data fields was not red-teamed; mitigation is structural (read-only tools, hard rules in
  code, no actions outside the plan).
- **Nondeterminism**: no temperature control in this SDK; reruns use the cache.
- **Haiku was only smoke-tested**, not compared for quality; Opus was not run on the full set (budget).
- **`log.txt` was reconstructed after the build**, not appended live; it says so at the top.
- In 2 cases the model called a non-existent tool ("x"); it got an error and continued.
- Cost: the agent costs ~2× the one-call workflow ($8.56 vs $3.98) — justified by the 52 judgement cases.

**With more time:** automatic numeric check of the rationale against tool results; a prompt-injection test set; a
model comparison (Haiku/Sonnet/Opus) on the samples; teach the reference planner the common prose constraints so the
critic's hints are rarely wrong; Batch API for cost.

---

## 10. Glossary

- **Scope**: a placement (market + audience + platform/channel) a case may spend in; may be eligible or not, with a cap.
- **Delivery**: one ad running in one scope on a date, with spend.
- **Success event / qualifying outcome**: the event that counts for the primary metric (e.g. a paid, fulfilled order).
- **Primary metric**: cost per outcome, net value, or confirmed outcomes.
- **Secondary limit**: a quality guardrail (uninstall rate ≤ 10%, return rate ≤ 10%, …).
- **as_of**: the decision cutoff; nothing published later can be used.
- **Pending**: not settled by the cutoff (null count or later `settles_on`).
- **Ad limit**: a cap for one ad in one scope, often with a free-text note.
- **Peer ad**: a competitor's ad; benchmark and idea source only.
- **Reference planner**: the deterministic allocator; second opinion and fallback.
- **Critic**: `_validate` behind `check_plan` and `submit_plan`.
- **Lessons**: general rules the agent learned from sample feedback.
- **Trace**: per-case JSON of every turn, tool call and the final plan.
