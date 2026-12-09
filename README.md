# TokenBlame (`v2.3.0`)

**What's the estimated cost of your AI coding, and how much of that AI-assisted code is still there 30, 60, and 90 days after it's committed?**\
*TokenBlame estimates cost at API rates and samples commits to show how many added lines remain at each interval. It also shows how many commits it measured out of those eligible.*

![TokenBlame Overview — Shareable Redacted Edition](docs/assets/tokenblame-overview.png)

**TokenBlame** is a single-user local observability CLI that joins transcripts across **Claude Code**, **Codex CLI**, **Gemini CLI**, and **Antigravity** with your local **Git repositories** (strictly read-only via `git --no-optional-locks`) — without mutating Git commit history, trailers, or `.git/refs`.

### How TokenBlame Fits Alongside Existing Tools

*Zero-config, 100% offline multi-agent token ledger with out-of-repo Git commit provenance, sampled fixed-horizon (`t+30/60/90d`) line retention with disclosed coverage, and exit-code-aware burn forensics.*

Token accounting, commit attribution, and code survival each have strong existing tools (`ccusage`, `Tokscale`, `Git AI`, `Entire`, `survived`). TokenBlame's design choice is combining **zero repo mutation**, **zero third-party runtime dependencies (Python 3.11+ stdlib)**, **local SQLite retention archiving**, and **strict fidelity separation** in one offline personal workflow:

| Tool | Primary Focus | Token Bucket Breakdown | Git / Outcome Linkage | Repo Mutation | Runtime |
| :--- | :--- | :--- | :--- | :---: | :--- |
| **`ccusage` / `Tokscale`** | Multi-agent token & cost accounting (+ Tokscale recovery ledger & task reports) | Yes (`input` / `cache` / `output` / `reasoning`) | Cost/task-focused (no `git blame` retention) | None | Node / Rust |
| **`Git AI` (OSS / Teams)** | Line-level AI authorship + Teams PR cost, rework & churn analytics | Yes (spec covers buckets & 90d DB; team analytics in Teams tier) | Line-level authorship + PR cost/churn | Git notes / metadata | Rust / Cloud |
| **`Entire`** | Session checkpoints & token hotspot diagnostics | Yes (`fresh` / `cache` / `output` / `subagent`) | Session checkpoints linked to commits | Checkpoint metadata | Go |
| **`survived`** | Fixed-horizon `t+30/60/90d` code survival (with `notYet` cohort separation) | No | Fixed-horizon commit survival | None | TypeScript |
| **`TokenBlame` (`v2.3.0`)** | **Local offline multi-agent cost + commit provenance + `t+30/60/90d` cohorts & HEAD retention + exit-code burn loops** | **Yes** (4-bucket + strict unbucketed separation) | **Out-of-repo `record-hook` spool + revert, sampled HEAD retention & sampled matured cohorts (`notYet` separated, measured/eligible commits shown)** | **None** | **Python 3.11+ stdlib only** |

> **Honest measurement scope:**
> - **HEAD Line Retention vs. Fixed-Horizon Cohorts (`t+30/60/90d`):** `line_survival_30d_pct` tracks HEAD retention of lines from the recent 30-day window (with Squash-Merge / Rebase fallback and `unobserved_lines` kept separate on `git blame` errors). Alongside it, `durability.cohorts` (`t30d`, `t60d`, `t90d`) measures **matured** fixed-horizon cohorts explicitly separated from immature `notYet` commits.
> - **Sampled, with disclosed coverage:** retention is computed on a sample, not on every matured commit. At most 30 repositories, 30 commits per repository per horizon and 18 paths per historical snapshot are measured; binary/no-added-line files, some extensions and files over 262,144 bytes are excluded. Each cohort carries `eligible_commits`, `selected_commits`, `measured_commits`, `changed_paths` / `eligible_paths` / `selected_paths` / `measured_paths`, exclusions by reason, `unobserved_lines` / `unobserved_paths` and `fallback_used` (squash text-match fallback). The card prints measured/eligible commits and the line numerator/denominator; a rate with no observed lines is shown as unavailable, never as a percentage.
> - **Diagnostic Signals ≠ Causal Proof:** `FAILURE_LOOP` (nonzero exit/error streaks), `ITERATION_LOOP` (zero-error verification repeats), uncommitted high-burn sessions, and line retention are investigative signals — not automatic proofs of wasted effort, code correctness, or causal ROI.

---

## High-Burn Root-Cause Forensics & Multi-Grain Heatmap

![TokenBlame Heatmap and High-Burn Forensics Radar](docs/assets/tokenblame-radar.png)

- **Allowlisted Tool Forensics (Zero Leakage):** Extracts peak turn spikes (`Peak #T: Out / Fresh`) and exit-code-aware loop classifications (`FAILURE_LOOP(Bash:pytest x6, err=4)` vs normal `ITERATION_LOOP(Bash:pytest x4)`) using an allowlist of tool/command basenames — **never** storing command arguments, stdout/stderr, file paths, or prompts.
- **Privacy-Sealed `--shareable` Mode:** `tokenblame build --shareable` produces a standalone offline HTML dashboard (`shareable-observatory.html`) with salted SHA-256 aliases (`repo-01`, `c-9a4f1b2c`) and **zero** local paths, usernames, or commit subjects.

---

## Quickstart (Zero-Config, Python 3.11+ Stdlib Only)

```bash
# Instant zero-install run via uvx:
uvx tokenblame

# Or install globally:
uv tool install tokenblame
# or: pip install tokenblame

# Harvest logs + build offline HTML + print 30-day summary in one command:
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

# Check environment, detected agent logs, timezone, and hook status:
tokenblame doctor

# One-click provenance hook setup for Claude Code and Gemini CLI only (Codex and Antigravity are not auto-installed;
# automatic backup & --uninstall):
tokenblame init
tokenblame init --dry-run
tokenblame init --uninstall

# Override local OS timezone when needed:
tokenblame summary --days 7 --tz America/New_York
```

By default, TokenBlame discovers local Git repos under `~/projects`, `~/code`, `~/dev`, `~/src`, `~/work`, `~/repos`, and `~/GitHub` (plus repeatable `--scan-root /custom/dir`) and writes all local artifacts with `0600` permissions to:
- **macOS:** `~/Library/Application Support/tokenblame/`
- **Linux:** `${XDG_DATA_HOME:-~/.local/share}/tokenblame/`
- **Override:** `TOKENBLAME_DIR=/path/to/dir`

## Environment variables

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_DIR` | Sets the data directory for the dashboard, ledger and cache. | Uses the platform data directory listed above. |
| `TOKENBLAME_TZ` | Sets the IANA timezone used for reporting. `--tz` takes precedence. | Uses the system timezone, with UTC as a fallback if it is unavailable. |
| `TOKENBLAME_OPEN_COMMAND` | Sets the command and arguments used to open the dashboard. TokenBlame appends the dashboard URL. | Uses the system browser. |
| `TOKENBLAME_SCAN_ROOTS` | Adds Git discovery roots, separated by the platform's path-list separator. | Scans the default roots listed above. |
| `TOKENBLAME_LANE_LABELS` | Adds or overrides discovery labels using a JSON object that maps scan-root directory names to labels. | Labels `projects` as `Projects` and uses the directory name for other scan roots. |
| `TOKENBLAME_GWL_DIR` | Imports commit records and repository mappings from a Git worklog export directory. | Skips the worklog import. |
| `TOKENBLAME_WL_ROOT` | Reads optional outcome episode records from a configured directory. | Skips episode loading. |
| `TOKENBLAME_WB_ROOT` | Reads optional task handoff records from a configured directory. | Skips handoff loading. |
| `TOKENBLAME_WORKSPACE_DIR` | Sets the directory used for optional worktree history and task metadata. Configure the corresponding filenames below to enable either input. | Skips workspace metadata loading. |
| `TOKENBLAME_WORKTREE_HISTORY_FILE` | Reads worktree history from a JSON file named by its basename within the configured workspace directory. | Skips worktree history loading. |
| `TOKENBLAME_TASK_DB_FILE` | Reads task IDs from a SQLite database named by its basename within the configured workspace directory. | Skips task database loading. |
| `TOKENBLAME_PANE_ENV_KEYS` | Sets the comma-separated names of environment variables that can supply a pane ID to `record-hook`. The first nonempty value wins. | Records no pane ID. |
| `TOKENBLAME_TERMINAL_ENV_KEYS` | Sets the comma-separated names of environment variables that can supply a terminal ID to `record-hook`. The first nonempty value wins. | Records no terminal ID. |
| `TOKENBLAME_WORKTREE_ENV_KEYS` | Sets the comma-separated names of environment variables that can supply a worktree ID to `record-hook`. The first nonempty value wins. | Records no worktree ID. |
| `TOKENBLAME_NOCHEAT` | Enables the read-only NoCheat verdict summary when set to `1`, `true`, `yes` or `on`. | Leaves the summary off and skips reading verdict receipts. |
| `TOKENBLAME_RESULT_ROOTS` | Turns on the `RESULT_FILE` linkage tier. Lists results directories as shell-style patterns (for example `~/work/deliverables-*`), separated by the platform's path-list separator. A session with no commit or episode link that wrote `REPORT.md`, `*_REPORT.md`, `READOUT*.json`, `AUTOPSY.md` or `REVIEW_*.md` strictly below one of them is `RESULT_FILE_OUTCOME`. | No session is linked through a result file. |
| `TOKENBLAME_REPORT_COMMAND` | Sets the command (for example `mytool send --type done`) whose `--report-path <file>` names a session's own report. A claim counts when its leading words and every listed `--flag value` match, and the file lies under `TOKENBLAME_RESULT_ROOTS`. | Only written files count as result files. |
| `TOKENBLAME_PROTECTIVE_PATHS` | Lists path patterns. A high-burn session with no commit link whose working directory or repository is under one of them is `PROTECTIVE_VERDICT` (basis `CONFIGURED_PATH`) instead of `HIGH_BURN_NO_COMMIT`. | No session is protective. |
| `TOKENBLAME_PROTECTIVE_TOKENS` | Sets comma-separated words (for example `audit,review`). A high-burn session whose working-directory path component contains one of them, split on `-`, `_` and `.`, is `PROTECTIVE_VERDICT` (basis `AUDIT_PATH`). | No path word makes a session protective. |
| `TOKENBLAME_CONTROL_PLANE_PATHS` | Lists path patterns whose sessions count as control-plane spend in the `control_plane` summary column. | The column reports which setting is missing instead of a share. |

### Summary telemetry and extra columns

`tokenblame summary --json` also reports, over the same window:

- **Tier-1 prefix health:** cache hit rate on turns 1–2 of each session segment and on short sessions (≤ 5 turns), per model.
- **Tier-2 loop inflation:** cache reads per `VERIFIED_OUTCOME` session, and `RETRY_LOOP` flags when one tool repeats in more than 19 consecutive turns or more than 30 times in a session. Both thresholds are unvalidated defaults.
- **Blind-spot columns:**
  - `ttl_cliff`: Claude cache writes after gaps longer than 5 minutes.
  - `claude_reasoning`: includes `CHAR_FALLBACK`, which estimates thinking tokens as characters ÷ 4 when a request has thinking text but reports no `thinking_tokens`.
  - `output_per_diff_byte`, `compaction`, `rounds_to_merge` and `flagship_tier2`.
  - `control_plane` and `gate_dwell`: available only when their settings are set.

A value with no denominator is `null`, and the column names the input it is missing.

Survival keeps AI commits that are not reachable from the measured snapshot, and have no squash-merge line match, out of the line denominator as `PENDING_UNMERGED`. It counts them separately.

---

## Optional 1:1 Commit Provenance Hook (`record-hook`)

To upgrade concurrent same-repo agent sessions from time-window heuristics (`[-2h, +12h]`) to **`EXACT_HOOK_OID`** attribution without adding files, trailers, or git notes to your repositories. A receipt counts as exact only when its original full commit OID is present among the scanned commits and its session ID matches a harvested session; a commit that was rewritten after the receipt (rebase, amend) is **not** matched by author time or subject and falls back to the lower tiers. Exactness is per session (one cost row per session), not per commit:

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
- **Honest API-Equivalent Pricing:** Uses a pinned rate table (`input`, `cache_write`, `cache_read`, `output`), labels alias/fast-mode tiers explicitly, and leaves unpriced preview models as `unpriced` rather than fabricating USD totals. A total, day, category or model row with no priced session behind it is `null` in JSON and `UNMEASURED` in text and HTML, never `$0.00`. Rates are a static per-model snapshot with no per-request date, service-tier or modality. `gemini-2.5-flash` uses the Standard *text* rates from the 2026-12-01 Google AI Studio capture and is tagged `standard_text_assumed`, not `official`; audio, Batch and Free-tier usage, and Google's 2026-12-01 automatic routing to another model, are not modelled.
- **Transparent Causality Tiers:** Separately badges `1:1 HOOK` (receipt OID matched an existing commit and session ID), `SHA_META`, `WINDOW_HEURISTIC`, and `DAY_EPISODE` links. `DAY_EPISODE` has no commit evidence and still maps to the `VERIFIED_OUTCOME` attribution label for compatibility.

---

## Closing the Loop: Pre-Merge Verification

TokenBlame measures **post-hoc** token burn, retry loops, and 30-day patch survival. To **prevent** AI test shortcuts, tautological assertions, and surviving mutants *before* code merges on GitHub PRs, check out **[NoCheat Merge Gate](https://github.com/espressolee/nocheat-action)** — a deterministic, zero-LLM CI verification gate (`Apache-2.0`).

---

### Optional plugin: NoCheat verdict summary (off by default)

If you also run the NoCheat gate and it appends receipts to `nocheat_verdicts.jsonl` in the TokenBlame data directory, set `TOKENBLAME_NOCHEAT=1` before `tokenblame build` to add a read-only PASS/BLOCK/ABSTAIN summary to the report. Without that variable the file is never read and no NoCheat section is shown.

---

## License

Apache-2.0 — see [LICENSE](LICENSE).
