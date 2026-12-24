# GPT-6.3 Astra API-equivalent pricing

TokenBlame estimates the cost of the exact model ID `gpt-6.3-astra` from individual Codex requests. These are USD list prices per million tokens, pinned on 2026-12-12 from the [model page](https://developers.openai.com/api/docs/models/gpt-6.3-astra) and [API pricing](https://developers.openai.com/api/docs/pricing). A subscription bill or quota may differ.

| Standard input per request | Ordinary input | Cached read | Generated output | 30-minute write | 12-hour write |
| --- | ---: | ---: | ---: | ---: | ---: |
| Up to 272,000 inclusive | $8 | $0.40 | $40 | $10 | $20 |
| 272,001 or more | $16 | $0.80 | $60 | $20 | $40 |

The whole request uses one row. Input includes cache reads and writes. Subtract both before charging ordinary input. Output includes reasoning. Fast or priority doubles every rate in the selected row. For example, 272,000 input tokens with 271,000 cached, no writes and 500 output cost $0.1364 at Standard. One more cached token brings the cost to $0.2628008. Together the two requests cost $0.3992008.

## What the estimate needs

- The Codex parser uses `last_token_usage` on token-count events with a cumulative input/output pair or total-token counter. Replayed cumulative snapshots count once. Each request needs integer `input_tokens`, `cached_input_tokens` and `output_tokens`. Optional `reasoning_output_tokens` splits the output.
- The parser accepts `service_tier`, `speed_tier` or `speed` on the turn context, token-count payload, info or last usage. Omission uses Standard as the API comparison. Explicit `standard`, `fast` and `priority` are supported. Conflicts and unknown tiers leave the segment unpriced. The current Codex schema has no Batch route.
- Omitted writes count as zero. For explicit writes, the reader accepts `cache_write_input_tokens` together with `cache_write_ttl` of `30m` or `12h`, or separate `cache_write_30m_input_tokens` and `cache_write_12h_input_tokens` in last usage. If a total accompanies split counts it must equal their sum. These are accepted input shapes. A client may omit duration information.
- If any request lacks sufficient evidence, the entire model/day segment remains unpriced. This includes aggregate-only records and positive writes of unknown duration. The four-rate `--pricing-file` override still takes precedence for the build and charges its own flat rates on measured buckets, including a single write rate.

Run `tokenblame build` after upgrading. It reparses live Codex files whose cached Astra rows lack request evidence. Archived aggregate rows retain their token totals. Later builds reuse the request counts and apply the current prices. Summary and quota read the build results. Quota uses the segment timestamp, so a segment crossing a window boundary counts at its last recorded usage time. Standard and Fast requests within one segment keep their respective prices and appear together under the official subtotal. Display totals round to cents. Filtered SQLite summaries store each segment cost to four decimal places, which can affect the last displayed cent across many segments.
