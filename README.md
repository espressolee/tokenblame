# TokenBlame (`v3.2.0`)

Your AI coding agents burnt more tokens than you expected, and you want to know which sessions did it and led to no commit.

```bash
uvx tokenblame
```

It prints the last 7 days. This is the output for made-up data:

```text
TokenBlame (last 7 days): 10 sessions, 9 commits, $0.93 estimated at API rates
Tokens: 186,973 output | 250,627 fresh input | 3,370,429 cache read
4 of 10 sessions have no price, or only in part, and are not fully in the cost

Largest sessions without a linked commit (research and review also look like this):
1. 2026-11-28 | demo-service | demo-ide-model | 75,365 output | no price | FAILURE_LOOP(Bash:pytest x11, err=5)

Details: tokenblame open
```

| What you see | Command |
| --- | --- |
| The sessions with the highest use and no linked commit. Research and review look like this too. | `tokenblame` |
| Sessions of Claude Code, Codex CLI, Gemini CLI and Antigravity that were read once stay in the totals after their logs are deleted, as long as the log folder itself (for example `~/.claude/projects`) still exists. OpenCode, Copilot CLI, Kilo CLI, Qwen Code, Goose and Cline are counted only while their logs exist. | `tokenblame build`, then `tokenblame summary --days 90` |
| A warning when a log format changed and a number may be too low. | `tokenblame build` |
| The tokens that Claude Code counts itself but that are not in the logs, on their own line. Claude Code only. | `tokenblame build` |

TokenBlame finds where AI coding agents burnt tokens, above all in long sessions that led to no commit, and lets you check its count against the one the vendor shows. It reads the logs that the agents leave on your computer. `tokenblame open` shows the full page.

**Beside [`ccusage`](https://github.com/ccusage/ccusage):** use `ccusage` for daily, weekly and monthly totals; it reads many more agents. Use TokenBlame when you ask why a total is high, or why two totals differ.

**How large the gap is:** measured on 2026-12-25 against Claude Code's own sum in its local logs (Anthropic; an estimate at API rates, not an invoice). In the newest 400 sessions of one machine that have such a sum (logs under 60 MB), our cost was 32 % lower before 3.1.0 and is 2.7 % lower since; the tokens are 4.5 % lower. The rest are mostly background requests that are not in the logs. Other machines will differ, and other vendors were not measured. [Details](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#claude-cost-is-a-lower-bound)

- It works offline and changes neither your logs nor your repositories.
- It needs Python 3.11 or later and Git, no other package. macOS and Linux are supported; Windows is experimental and runs [in Docker](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#windows-docker).
- Costs are estimates; a model without a known price has no cost. No Qwen model has a price yet: add your own with `--pricing-file`.
- A build of 100 made-up sessions (60 MB of logs) takes 3.8 s the first time and 0.1 s when nothing has changed (median of 5; Apple M4 Pro, macOS 27.3, Python 3.12). Repeat it from a checkout: `python bench/build_time.py`.

![TokenBlame Overview — Shareable Redacted Edition](https://raw.githubusercontent.com/espressolee/tokenblame/main/docs/assets/tokenblame-overview.png)

**TokenBlame** is a single-user local observability CLI that joins transcripts across **Claude Code**, **Codex CLI**, **OpenCode**, **Gemini CLI**, **Antigravity**, **GitHub Copilot CLI**, **Kilo CLI**, **Qwen Code**, **Goose**, and **Cline** (all stores opened strictly read-only) with your local **Git repositories** (strictly read-only via `git --no-optional-locks`) — without mutating Git commit history, trailers, or `.git/refs`.

### Supported agents

| Agent | What is counted, and from where (read-only) | What is not counted |
| :--- | :--- | :--- |
| **Claude Code** | `~/.claude/projects/**/*.jsonl` | Background requests not written to transcripts (shown separately from Claude Code's own sum); unbucketed `stats-cache.json`. |
| **Codex CLI** | `~/.codex/sessions/**/*.jsonl[.zst]` and `state_5.sqlite` | SQLite-only threads without rollouts are kept out of 4-bucket totals; `.jsonl.zst` skipped if no zstd reader is available. |
| **OpenCode** | Every step of every answer that has token counts, from `~/.local/share/opencode/opencode.db`. | Failed or unfinished answers without token counts; the steps of them that were finished do count. Messages that a forked session copied count once, where the copy can be recognised. [Rare cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#kilo-cli-and-opencode). |
| **Gemini CLI** | `~/.gemini/tmp/*/chats/*.json` | Messages without a `tokens` object or model id. |
| **Antigravity** | `~/.gemini/antigravity{,-cli}/brain/*/…/transcript.jsonl` | Unexposed IDE transcripts stay in a separate `ESTIMATED_TRANSCRIPT` side ledger, never added to 4-bucket totals. |
| **GitHub Copilot CLI** | Model calls from the event files `~/.copilot/session-state/*/events.jsonl` and from the database `~/.copilot/session-store.db`; a call that is in both counts once. For older sessions, whose event files hold at most a sum at the end of each run, that sum counts where the database has no calls. `COPILOT_HOME` moves the folder. | Calls that are in neither place, for example those of an old session that was killed, or of a version before 0.0.422 (it wrote no counts to the event files) without database rows. Copilot's own OpenTelemetry files are not read. Forked sessions, and old sessions whose folder was renamed or deleted, can count twice in [rare cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#github-copilot-cli). The rules rest on public sources and on the real logs of one person (35 sessions). |
| **Kilo CLI** | Every step of every answer that has token counts, from `~/.local/share/kilo/kilo.db`. `XDG_DATA_HOME` moves the folder. For the database of another release channel (for example `kilo-dev.db`) set `KILO_DB` to that file; only one database is read. | Messages that Kilo has deleted, also after a revert; a reverted message counts as long as it is still in the database. Sessions moved over from the old VS Code extension show 0 tokens, because their counts are not in the database. Kilo's own cost is not used: the cost comes from TokenBlame's price table. A copied session can count twice in [rare cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#kilo-cli-and-opencode). The rules rest on public sources only. |
| **Qwen Code** | Model calls from the monthly usage files `~/.qwen/usage/token-usage-YYYY-MM.jsonl`. Calls from before a session's first line there, and sessions without a line, come from the chat and sub-agent files below `~/.qwen/projects`. `QWEN_HOME` moves the folder; `QWEN_RUNTIME_DIR` is read as well. | Answers without token counts. Qwen does not record cache writes on their own: with an Anthropic model they are part of the fresh input, which is then too high. The build output, the page and the JSON say that they are not recorded; an exported ledger file holds 0 for them. Files that TokenBlame may not read are skipped without a warning. Some calls can be missing or count twice in [rare cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#qwen-code). The rules rest on public sources only. |
| **Goose** | Every model call in the table `usage_ledger` of `~/.local/share/goose/sessions/sessions.db`, and from the totals of a session what is older than that table. `XDG_DATA_HOME` and `GOOSE_PATH_ROOT` move the folder; only one database is read. | Left out of the totals with a warning that says how many tokens: imported sessions (only the imported part), sessions whose provider starts Claude Code, Codex or Gemini CLI, because the same tokens may be in the log of that agent, and older usage without a record of the cache. If a provider reports no usage, Goose estimates the counts; the table does not mark them, so they are counted like real ones. Reasoning is not recorded on its own; it is meant to be part of the output. Deleted sessions, and `.jsonl` session files from before Goose 1.10, are not read. Goose's own cost is not used. Imports are recognised by their dates, which can fail in [rare cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#goose). The rules rest on public sources only. |
| **Cline** | Both stores. The newer one: every answer with token counts, also of sub-agents, in `~/.cline/data/sessions/*/*.messages.json`. The older one: requests, deleted requests and sub-agents in `tasks/*/ui_messages.json`, below `~/.cline/data` and in the extension's folder in VS Code, VS Code Insiders, Cursor, Windsurf and VSCodium. `CLINE_DIR`, `CLINE_DATA_DIR` and `CLINE_SESSION_DATA_DIR` are followed. | **In the older store only these providers count:** `openai`, `openai-codex`, `openai-native`, `openrouter`, `cline`, `gemini`, `deepseek`, `groq`, `litellm`, `xai`, `requesty`, `anthropic`, `vertex`, `bedrock`, `minimax`, `vercel-ai-gateway`, `moonshot`, `ollama`, `mistral`, `qwen`, `zai`, `lmstudio`. For any other, and for old tasks that name no provider, it is not known whether the input contains the cached part: they are left out of the totals with a warning. Reasoning is not recorded; Cline versions from CLI 3.0.66 on also take it off the output, which is then too low. In imported sessions only what came after the import counts. Sessions that run Claude Code are left out with a warning. Folders given with `--data-dir`, Cline's cloud sessions and its own cost are not read. [Rare cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#cline). The rules rest on public sources only; which providers count in the older store is from public source, Cline 3.38.0 and 4.0.12. |

### How TokenBlame Fits Alongside Existing Tools

*Zero-config, 100% offline multi-agent token ledger with out-of-repo Git commit provenance, sampled fixed-horizon (`t+30/60/90d`) line retention with disclosed coverage, and exit-code-aware burn forensics.*

Token accounting, commit attribution, and code survival each have strong existing tools (`ccusage`, `Tokscale`, `Git AI`, `Entire`, `survived`). TokenBlame's design choice is combining **zero repo mutation**, **zero third-party runtime dependencies (Python 3.11+ stdlib)**, **local SQLite retention archiving**, and **strict fidelity separation** in one offline personal workflow:

| Tool | Primary Focus | Token Bucket Breakdown | Git / Outcome Linkage | Repo Mutation | Runtime |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **`ccusage` / `Tokscale`** | Multi-agent token & cost accounting (+ Tokscale recovery ledger & task reports) | Yes (`input` / `cache` / `output` / `reasoning`) | Cost/task-focused (no `git blame` retention) | None | Node / Rust |
| **`Git AI` (OSS / Teams)** | Line-level AI authorship + Teams PR cost, rework & churn analytics | Yes (spec covers buckets & 90d DB; team analytics in Teams tier) | Line-level authorship + PR cost/churn | Git notes / metadata | Rust / Cloud |
| **`Entire`** | Session checkpoints & token hotspot diagnostics | Yes (`fresh` / `cache` / `output` / `subagent`) | Session checkpoints linked to commits | Checkpoint metadata | Go |
| **`survived`** | Fixed-horizon `t+30/60/90d` code survival (with `notYet` cohort separation) | No | Fixed-horizon commit survival | None | TypeScript |
| **`TokenBlame` (`v3.2.0`)** | **Local offline multi-agent cost + commit provenance + `t+30/60/90d` cohorts & HEAD retention + exit-code burn loops + context-bloat break-even + multi-host 4-bucket merge** | **Yes** (4-bucket + strict unbucketed separation) | **Out-of-repo `record-hook` spool + revert, sampled HEAD retention & sampled matured cohorts (`notYet` separated, measured/eligible commits shown)** | **None** | **Python 3.11+ stdlib only** |

> **Honest measurement scope:**
> - **HEAD Line Retention vs. Fixed-Horizon Cohorts (`t+30/60/90d`):** `line_survival_30d_pct` tracks HEAD retention of lines from the recent 30-day window (with Squash-Merge / Rebase fallback and `unobserved_lines` kept separate on `git blame` errors). Alongside it, `durability.cohorts` (`t30d`, `t60d`, `t90d`) measures **matured** fixed-horizon cohorts explicitly separated from immature `notYet` commits.
> - **Sampled, with disclosed coverage:** retention is computed on a sample, not on every matured commit. At most 30 repositories, 30 commits per repository per horizon and 18 paths per historical snapshot are measured; binary/no-added-line files, some extensions and files over 262,144 bytes are excluded. Each cohort carries `eligible_commits`, `selected_commits`, `measured_commits`, `changed_paths` / `eligible_paths` / `selected_paths` / `measured_paths`, exclusions by reason, `unobserved_lines` / `unobserved_paths` and `fallback_used` (squash text-match fallback). The card prints measured/eligible commits and the line numerator/denominator; a rate with no observed lines is shown as unavailable, never as a percentage.
> - **Diagnostic Signals ≠ Causal Proof:** `FAILURE_LOOP` (nonzero exit/error streaks), `ITERATION_LOOP` (zero-error verification repeats), uncommitted high-burn sessions, and line retention are investigative signals — not automatic proofs of wasted effort, code correctness, or causal ROI.

---

## High-Burn Root-Cause Forensics & Multi-Grain Heatmap

![TokenBlame Heatmap and High-Burn Forensics Radar](https://raw.githubusercontent.com/espressolee/tokenblame/main/docs/assets/tokenblame-radar.png)

- **Allowlisted Tool Forensics (Zero Leakage):** Extracts peak turn spikes (`Peak #T: Out / Fresh`) and exit-code-aware loop classifications (`FAILURE_LOOP(Bash:pytest x6, err=4)` vs normal `ITERATION_LOOP(Bash:pytest x4)`) using an allowlist of tool/command basenames — **never** storing command arguments, stdout/stderr, file paths, or prompts.
- **Privacy-Sealed `--shareable` Mode:** `tokenblame build --shareable` produces a standalone offline HTML dashboard (`shareable-observatory.html`) with salted SHA-256 aliases (`repo-01`, `c-9a4f1b2c`) and **zero** local paths, usernames, or commit subjects. It still shows when you worked and how much: session times, your time zone, exact tokens, the number of repositories and public model names ([what a stranger learns](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#what-a-shared-file-still-tells)). A demo built only from synthetic repositories and made-up model names is at [`docs/demo/shareable-observatory.html`](https://github.com/espressolee/tokenblame/blob/main/docs/demo/shareable-observatory.html); `python docs/demo/make_demo.py` rebuilds it byte-for-byte.

---

## Quickstart (Zero-Config, Python 3.11+ Stdlib Only)

```bash
# Instant zero-install run via uvx:
uvx tokenblame

# Or install globally:
uv tool install tokenblame
# or: pip install tokenblame

# Harvest logs + build offline HTML + print the last 7 days in one command:
tokenblame

# Also emit privacy-redacted shareable HTML + IR:
tokenblame build --shareable

# The HTML day feed lists the last 30 days (top 25 sessions and 25 latest commits per day);
# the IR, SQLite store and `summary --days N` keep every day. List every day and item in the HTML:
tokenblame build --full-feed

# Price models the built-in rate card lacks (USD per 1M tokens, this build only; no default file):
#   {"models": {"my-model": {"input": 1.0, "cache_write": 1.25, "cache_read": 0.1, "output": 4.0}}}
tokenblame build --pricing-file my-prices.json

# Open dashboard in your browser (or via TOKENBLAME_OPEN_COMMAND if you set one):
tokenblame open
tokenblame open --shareable

# Filtered queries read the indexed observatory.sqlite (no re-harvest):
tokenblame summary --days 7
tokenblame summary --days 30 --lane my-repo --json

# Calibrate weekly subscription capacity & project runway (see docs/quota-calibration.md).
# The window and used % come from the provider's own local rate-limit records when present:
tokenblame quota --provider codex
tokenblame quota --provider claude
tokenblame quota --reset-anchor "Sat 18:00 +08:00" --used-pct 42 --save

# Tokens and API-equivalent USD per work item, split at each dispatched worker's preamble; Claude Code and Codex CLI only
# (item-list JSON from a file, or from TOKENBLAME_ITEMS_COMMAND; see docs/advanced.md):
tokenblame items --days 7 --items-json items.json

# Read the saved quota calibration from a named file (this is the path on macOS; Linux: ~/.local/share/tokenblame/):
tokenblame build --quota-file ~/"Library/Application Support/tokenblame/quota_calibration.json"

# Export prompt-free, path-free 4-bucket ledger from a remote host & merge across machines (CI job: docs/ci-ledger.md):
tokenblame export-ledger --host-tag linux-gpu --since 30 --output remote.jsonl
tokenblame build --import-ledger remote.jsonl --shareable
tokenblame quota --import-ledger remote.jsonl

# Compute context-bloat tax & optimal new-chat break-even turn:
tokenblame bloat --top 10 --min-turns 5 --json

# Check environment, timezone, hook status, and the log folders of Claude Code, Codex CLI, Gemini CLI and Antigravity:
tokenblame doctor

# Check a session or rank providers without building a store:
tokenblame guard --session turns.jsonl --json
tokenblame route --task impl < provider-windows.json

# Read the local store, or supply a JSON snapshot:
tokenblame prescribe
tokenblame roi --input snapshot.json --json

# Auto-detect Claude Code and Gemini CLI. Preview all four before opting in:
tokenblame init --all --guard --dry-run
tokenblame init --all --guard
tokenblame init --all --uninstall
tokenblame init
tokenblame init --dry-run
tokenblame init --uninstall

# Override local OS timezone when needed:
tokenblame summary --days 7 --tz America/New_York
```

For weekly subscription capacity calibration and runway projection (`tokenblame quota`), see [docs/quota-calibration.md](https://github.com/espressolee/tokenblame/blob/main/docs/quota-calibration.md).

**Platform support:** macOS and Linux are the primary supported platforms. Windows support is currently experimental (`continue-on-error` in CI while remaining Windows path edge cases are tracked separately).

By default, TokenBlame discovers local Git repos under `~/projects`, `~/code`, `~/dev`, `~/src`, `~/work`, `~/repos`, and `~/GitHub` (plus repeatable `--scan-root /custom/dir`) and writes all local artifacts with `0600` permissions to:
- **macOS:** `~/Library/Application Support/tokenblame/`
- **Linux:** `${XDG_DATA_HOME:-~/.local/share}/tokenblame/`
- **Windows:** `%XDG_DATA_HOME%\tokenblame\` if set, else `%USERPROFILE%\.local\share\tokenblame\`. Windows has no POSIX mode bits, so these files take the access list of your user profile directory instead of `0600`.
- **Override:** `TOKENBLAME_DIR=/path/to/dir`

## Environment variables

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_DIR` | Sets the data directory for the dashboard, ledger and cache. | Uses the platform data directory listed above. |
| `TOKENBLAME_TZ` | Sets the IANA timezone used for reporting. `--tz` takes precedence. On Windows, names other than `UTC` need the `tzdata` package (`uvx --with tzdata tokenblame`). Without it, TokenBlame prints one line that says so and uses the computer's own UTC offset, even if the name does not exist. | Uses the system timezone, with UTC as a fallback if it is unavailable. |
| `TOKENBLAME_OPEN_COMMAND` | Sets the command and arguments used to open the dashboard. TokenBlame appends the dashboard URL. | Uses the system browser. |
| `TOKENBLAME_SCAN_ROOTS` | Adds Git discovery roots, separated by the platform's path-list separator. | Scans the default roots listed above. |

Optional settings are described in [docs/advanced.md](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md). They cover discovery labels, imported worklog, episode and handoff records, `record-hook` context keys, the result-file and protective tiers, the control-plane column and the NoCheat plugin. Each one is off until you set it.

### Summary telemetry and extra columns

`tokenblame summary --json` also reports, over the same window:

- **Tier-1 prefix health:** cache hit rate on turns 1–2 of each session segment and on short sessions (≤ 5 turns), per model.
- **Tier-2 loop inflation:** cache reads per `VERIFIED_OUTCOME` session, and `RETRY_LOOP` flags. A flag needs one of two things inside a window of 16 consecutive turns: 5 observed failures of one tool in a row, with no success of it and no file edit between them, or the same call (same arguments) in 8 turns, with no success, file edit or changed result since it began. The three numbers are unvalidated defaults.
- **Blind-spot columns:**
  - `ttl_cliff`: Claude cache writes after gaps longer than 5 minutes.
  - `claude_reasoning`: includes `CHAR_FALLBACK`, which estimates thinking tokens as characters ÷ 4 when a request has thinking text but reports no `thinking_tokens`.
  - `output_per_diff_byte`, `compaction`, `rounds_to_merge` and `flagship_tier2`.
  - `control_plane` and `gate_dwell`: available only when their settings are set.

A value with no denominator is `null`, and the column names the input it is missing.

Survival keeps AI commits that are not reachable from the measured snapshot, and have no squash-merge line match, out of the line denominator as `PENDING_UNMERGED`. It counts them separately.

---

## Optional 1:1 Commit Provenance Hook (`record-hook`)

The hook records receipts outside the repository. Transcript evidence supplies exact links by default. The optional legacy fallback reserves `EXACT_HOOK_OID` for qualifying pre-cutover receipts with the original commit ID. After a rebase, a unique stable patch match can yield `PATCH_ID_HOOK` and `PATCH_ID_OUTCOME`. Equivalent diffs alone cannot establish authorship. See [inputs and limits](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#offline-commands).

### Claude Code (`~/.claude/settings.json`)
```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "tokenblame record-hook --provider claude"
          }
        ]
      }
    ]
  }
}
```

### Gemini CLI (`~/.gemini/settings.json`)
```json
{
  "hooks": {
    "AfterTool": [
      {
        "matcher": "run_shell_command",
        "hooks": [
          {
            "type": "command",
            "command": "tokenblame record-hook --provider gemini_cli --emit-empty-json"
          }
        ]
      }
    ]
  }
}
```

---

## Epistemic Integrity Guarantees

- **Strict Fidelity Separation:** Unexposed IDE transcripts or legacy unbucketed SQLite threads are never blended into exact 4-bucket totals; estimated byte-volume side ledgers (`ESTIMATED_TRANSCRIPT`) are reported separately.
- **Honest API-Equivalent Pricing:** Uses a pinned rate table (`input`, `cache_write`, `cache_read`, `output`), labels alias/fast-mode tiers explicitly, and leaves unpriced preview models as `unpriced` rather than fabricating USD totals. A total, day, category or model row with no priced session behind it is `null` in JSON and `UNMEASURED` in text and HTML (`Unpriced` in the model table), never `$0.00`. Rates are a static per-model snapshot with no per-request date, service-tier or modality. `gemini-2.5-flash` uses the Standard *text* rates from the 2026-12-01 Google AI Studio capture and is tagged `standard_text_assumed`, not `official`; audio, Batch and Free-tier usage, and Google's 2026-12-01 automatic routing to another model, are not modelled.
- **Transparent Causality Tiers:** Separately badges `1:1 TRANSCRIPT` (the session's own log shows that it made the commit), `LEGACY 1:1 HOOK (opt-in)` (receipt OID matched an existing commit and session ID; only with `--legacy-receipt-fallback`), `SHA_META`, `WINDOW_HEURISTIC`, `RESULT_FILE`, and `DAY_EPISODE` links. `DAY_EPISODE` has no commit evidence and still maps to the `VERIFIED_OUTCOME` attribution label for compatibility.
- **Survival Does Not Depend on Your Git Config:** Every read-only `git` child that feeds survival, blame or numstat runs with `diff.algorithm=myers` (git's default), `diff.indentHeuristic=true`, `diff.renames=false` and an empty blame ignore-revs list, so the same repository gives the same line counts under any user-level `.gitconfig`. The pinned algorithm is recorded in the IR as `durability.diff_algorithm`. Survival numbers cached under an earlier build are recomputed (the cache key includes the algorithm).

---

## Closing the Loop: Pre-Merge Verification

TokenBlame measures **post-hoc** token burn, retry loops, and 30-day patch survival. To **prevent** AI test shortcuts, tautological assertions, and surviving mutants *before* code merges on GitHub PRs, check out **[NoCheat Merge Gate](https://github.com/espressolee/nocheat-action)** — a deterministic, zero-LLM CI verification gate (`Apache-2.0`).

---

### Optional plugin: NoCheat verdict summary (off by default)

If you also run the NoCheat gate and it appends receipts to `nocheat_verdicts.jsonl` in the TokenBlame data directory, set `TOKENBLAME_NOCHEAT=1` before `tokenblame build` to add a read-only PASS/BLOCK/ABSTAIN summary to the report. Without that variable the file is never read and no NoCheat section is shown.

---

## License

Apache-2.0 — see [LICENSE](https://github.com/espressolee/tokenblame/blob/main/LICENSE).
