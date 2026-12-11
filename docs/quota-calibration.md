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

## CLI Usage

```bash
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

## Honest Lower-Bound Limitations

- **Local transcripts are a lower bound:** `tokenblame quota` sees only 4-bucket sessions harvested on this machine. Usage on unindexed remote hosts, secondary machines, or web/mobile chat sessions is outside local logs. Calibrating `--used-pct` during a window with substantial off-machine or web-chat usage will underestimate `usd_per_1pct`.
- **Static API list rates vs. subscription metering:** Subscription providers may weight input, cache writes, cache reads, thinking tokens, or peak-hour demand differently from static API list prices. Treat `estimated_100pct_usd` as an empirical local calibration constant, not an official provider dollar allowance.
- **Unpriced models:** Sessions whose model has no rate entry are excluded from `window_api_equiv_usd` (or leave it `UNMEASURED` when all window sessions are unpriced) unless priced via `tokenblame build --pricing-file`.
