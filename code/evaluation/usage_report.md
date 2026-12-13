# Token usage and cost

Run: `scored` (500 requests), mode: agent, reasoning effort: low.

`calls` counts model turns of the tool-using agent. Each turn is one Messages API call in which the model reads tool results and decides its next tool calls or submits the plan.
- Average model turns per request: 2.52; tool calls executed: 1939; fallbacks to the reference planner: 0.
- Token counts and cost are those recorded when each agent transcript was generated. 500 of 500 cases were replayed from `code/.llm_cache` in this invocation (replays make no API calls); the cost below is the cost of generating the plans in this CSV.
- Model time summed over cases at generation: 3032.9 s (cases ran 6 in parallel). Wall time of this invocation: 1.6 s.

Prices per million tokens (input / output / cache write / cache read) are list prices in `campaign_agent/llm.py`. Development runs on the worked samples (testing and the two learning rounds) are not part of this report.

| Provider | Model | Calls | Input tokens | Output tokens (of which thinking) | Cache write | Cache read | Est. cost (USD) |
|---|---|---|---|---|---|---|---|
| Anthropic | claude-sonnet-5-5 | 1260 | 3,520 | 412,046 (19,598) | 1,512,555 | 6,543,285 | 8.5632 |

## Totals

- Model calls: 1260
- Total tokens: 8,471,406 (input incl. cache 8,059,360, output 412,046)
- Average tokens per request: 16,943
- Estimated total cost: $8.5632
- Estimated cost per request: $0.01713

Retrieval, metrics, allocation and verification are deterministic Python and use no tokens.
