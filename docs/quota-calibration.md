# Subscription Quota & Runway Calibration (`tokenblame quota`)

Subscription coding plans (such as Claude Max/Pro, ChatGPT Pro/Plus, and Gemini Ultra/Pro) report usage as a weekly percentage rather than a dollar cap. `tokenblame quota` calibrates what 100% of your weekly quota represents in API-equivalent USD and generated output tokens using your local 4-bucket telemetry, then projects when you will exhaust the remaining budget at your trailing 24-hour burn rate.

## 4-Bucket API-Equivalent Calibration Formula

For all `MEASURED` `4_bucket` sessions in the active reset window `[window_start, as_of]` (optionally filtered by `--provider` or `--model`):

1. **Window API-equivalent spend (`window_api_equiv_usd`):**
   Sum `api_equiv_cost_usd` across priced sessions in the window, computed from the 4 normalized token buckets (`uncached_input`, `cache_write`, `cache_read`, `generated_output`):

   ```text
   session_usd = (uncached_input * r_in + cache_write * r_cw + cache_read * r_cr + generated_output * r_out) / 1,000,000
   window_api_equiv_usd = sum(session_usd for priced sessions in window)
   ```

   For example, using public API list rates for `claude-opus-4-6`, `claude-sonnet-4-6`, `gpt-5`, or `gemini-2.5-pro` (or custom rates via `tokenblame build --pricing-file`), each session's 4-bucket total maps to an API-equivalent dollar figure.

2. **100% capacity calibration (from `--used-pct`):**
   Given a reported `used_pct` in `(0, 100]`:

   ```text
   estimated_100pct_usd = window_api_equiv_usd / (used_pct / 100.0)
   usd_per_1pct = estimated_100pct_usd / 100.0
   remaining_pct = 100.0 - used_pct
   remaining_api_equiv_usd = estimated_100pct_usd - window_api_equiv_usd
   ```

   If `used_pct == 0` and no `--usd-per-pct` constant is supplied or stored, `tokenblame quota` reports `status: "UNCALIBRATED"` cleanly rather than dividing by zero. Values outside `[0, 100]` exit with code `2`.

3. **Using a known or saved `--usd-per-pct` constant:**
   Once calibrated (for example with `--save`), subsequent runs can pass `--usd-per-pct <float>` (or read `<out-dir>/quota_calibration.json`) to track remaining budget from local telemetry alone even at the start of a new week:

   ```text
   estimated_100pct_usd = usd_per_1pct * 100.0
   used_pct = window_api_equiv_usd / usd_per_1pct   # when --used-pct is omitted
   remaining_api_equiv_usd = max(0.0, estimated_100pct_usd - window_api_equiv_usd)
   ```

4. **24-hour burn rate & runway projection:**

   ```text
   burn_rate_24h_usd_per_hour = spend_last_24h_usd / 24.0
   runway_hours = remaining_api_equiv_usd / burn_rate_24h_usd_per_hour
   projected_exhaustion_at = as_of + runway_hours
   ```

   When `projected_exhaustion_at >= next_reset` (or `burn_rate_24h_usd_per_hour == 0` with positive remaining budget), `projected_exhaustion_at` is reported as `CLEARS_RESET`.

## Anchors read from local logs (no flags needed)

With `--provider codex` or `--provider claude` and no `--reset-anchor`, `tokenblame quota` reads the provider's own local record. Explicit flags win over these, and a saved `quota_calibration.json` is used only when its `filters.provider` matches the requested provider.

- **Codex:** the newest `rate_limits` snapshot in `~/.codex/sessions/**/rollout-*.jsonl` that carries a 10,080-minute (weekly) window (primary or secondary member, whichever has not reset), was observed at or before `as_of`, and whose window has not reset by `as_of` (`observed_at <= as_of < resets_at`) gives the weekly window (`resets_at - window_minutes`) and the used `used_percent`. A shorter window is never used as the weekly anchor. `$ per 1%` is calibrated only from a reading in the same window taken at the stored spend's end, to the millisecond (`codex_rate_limits_at_data_end`); without one, used / remaining stay the provider reading and no `$` capacity, budget or runway is derived (`UNCALIBRATED`, with the reason). Spend at or after `next_reset` is never counted in the window.
- **Claude Code:** it logs no used %. It writes `quotaLimits` / `rate_limit_info` (`rateLimitType: seven_day`, `resetsAt`) when a request is refused (HTTP 429); records without a refusal (for example `status: allowed`) are ignored. The newest `resetsAt` that has a refusal is rolled forward in 7-day steps to the current window (an assumption, stated in the output). The first refusal before that `resetsAt` is taken as the 100% point (an inference): `$ per 1%` = local API-equivalent spend from `resetsAt - 7 days` to the first refusal, divided by 100. The used % that follows is an **estimate** (`anchor_source.used_pct_basis: estimate`): spend on other hosts or in web chat counts toward the same quota but is not seen locally, in either window, so the true value can be higher or lower.
- An explicit `--next-reset` that does not match the provider window's reset (to within 1 second) suppresses the automatic reading (`anchor_source.auto_reading_suppressed`); without another anchor the command exits 2. An accepted override is replaced by the provider's own reset (the original is kept in `anchor_source.next_reset_override`), so `observed_at <= as_of < next_reset` always holds for the reading used.
- `$ per 1%` pairs the window spend with a provider reading taken at that spend's own end (`window_spend_end`: the latest row the window spend counts, after the same provider, `--model`, fidelity, window and `as_of` filters, with ISO or epoch times). With `--model`, no automatic `$` calibration is made (the provider's used % and refusals cover all models): pass `--usd-per-pct`. The same holds for a saved `quota_calibration.json`: its `$ per 1%` (and used %) apply to a `--model` run only when the file was saved with that same `--model` and an explicit `--usd-per-pct`; otherwise the result is `UNCALIBRATED` with the reason, in `tokenblame quota` and on the dashboard. A saved file is never used for another provider: `tokenblame quota` ignores it and the dashboard (`build --quota-file … --quota-provider`) inherits none of its anchor, used % or rate (without an explicit `build --reset-anchor` the build stops with exit 2 and the reason). A blank `--model` / `--provider` (or `--quota-model` / `--quota-provider`) is rejected, because blank means "all" and would widen a scoped calibration; omit the flag to keep the saved filter.
- A used % derived from spend and `$ per 1%` (saved file or Claude refusal) is labelled an estimate in the JSON (`used_pct_basis`, `used_pct_estimated`), the table and the dashboard panel, which also says when the 100% point was inferred from the first refusal. A rate loaded from a saved file names its original source in `anchor_source.saved_rate_source` (CLI) or `rate_origin.saved_rate_source` (dashboard), and keeps it when the file is saved again.
- The table suggests `--reset-anchor` / `--used-pct` only for the rate-limit window the calculation selected (`anchor_source.window_member` and `window_resets_at`); other windows print `(not used)`.
- Every result carries `anchor_source` (where each value came from, `used_pct_basis`, and `data_as_of`, the window spend's last counted request, i.e. `window_spend_end`). Requests after `data_as_of` are not counted until the next `tokenblame build`.

## CLI Usage

```bash
# Window and used % from local rate-limit records:
tokenblame quota --provider codex
tokenblame quota --provider claude --json

# Calibrate from a weekday reset anchor and current used percentage, and save to quota_calibration.json:
tokenblame quota --reset-anchor "Sat 18:00 +08:00" --used-pct 42 --provider claude --plan "Claude Max" --save

# Re-check runway later using the saved calibration constant (JSON output):
tokenblame quota --json

# Use an explicit ISO-8601 reset anchor and known USD/1% constant:
tokenblame quota --reset-anchor "2026-12-05T18:00:00+08:00" --next-reset "2026-12-12T18:00:00+08:00" --usd-per-pct 2.40

# Portable timezone handling without tzdata (Windows-safe):
# Weekday anchors accept explicit fixed offsets (+08:00, -05:00, Z, UTC) or fall back to OS local offset.
```

## Opt-In Dashboard Fuel & Runway Gauge

By default, `tokenblame build` omits the quota panel so existing dashboards and shareable demos remain unchanged. To include the **Subscription Quota & Runway** card in `observatory.html`:

```bash
# Using a saved calibration file:
tokenblame build --quota-file ~/.local/share/tokenblame/quota_calibration.json

# Or supplying calibration flags directly:
tokenblame build --reset-anchor "Sat 18:00 +08:00" --used-pct 42 --quota-provider claude --quota-plan "Claude Max"
```

## Honest Limitations

- **Local transcripts are incomplete:** `tokenblame quota` sees only 4-bucket sessions harvested on this machine. Usage on unindexed remote hosts, secondary machines, or web/mobile chat sessions is outside local logs. Calibrating `--used-pct` during a window with substantial off-machine or web-chat usage will underestimate `usd_per_1pct`.
- **Static API list rates vs. subscription metering:** Subscription providers may weight input, cache writes, cache reads, thinking tokens, or peak-hour demand differently from static API list prices. Treat `estimated_100pct_usd` as an empirical local calibration constant, not an official provider dollar allowance.
- **Unpriced models:** Sessions whose model has no rate entry are excluded from `window_api_equiv_usd` (or leave it `UNMEASURED` when all window sessions are unpriced) unless priced via `tokenblame build --pricing-file`.

## Rates saved before 3.1.0

A saved dollar amount per percent was fitted to the costs of its day. Since 3.1.0 a one-hour Claude cache write costs 2 times the input price instead of 1.25 times, and advisor calls are counted, so the same work costs more dollars and an old rate shows too much of the quota as used. `tokenblame quota` and the quota panel then say that the saved rate must be fitted again. Do that with `tokenblame quota --reset-anchor ... --used-pct ... --save`. Rates for Codex alone are not affected.
