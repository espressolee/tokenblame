# TokenBlame (`v2.1`)

**Don't just count AI coding tokens — blame them.**  
*Zero-config, 100% offline multi-agent token ledger with 1:1 Git commit provenance, Squash-Merge-resilient 30-day `git blame` patch survival rates, and root-cause burn forensics.*

![TokenBlame Overview — Shareable Redacted Edition](docs/assets/tokenblame-overview.png)

Most local AI usage counters (`ccusage`, `tokscale`) stop at summing raw tokens — often mixing `95%+` cached prompt reads with generated output and telling you nothing about whether an `$85` agent session shipped durable code or spun in an `Edit` / `pytest` retry loop.

**TokenBlame** joins your local multi-agent transcripts (**Claude Code**, **Codex CLI**, **Gemini CLI**, **Antigravity**) with your local **Git repositories** (100% read-only via `git --no-optional-locks`) to measure real engineering durability:

| Capability | Token Counters (`ccusage`, `tokscale`) | Git Trailers (`git-ai`, `Entire`) | **TokenBlame (`v2.0`)** |
| :--- | :---: | :---: | :---: |
| **4-Bucket Accounting** (`Fresh` / `Cache Read` / `Visible` / `Reasoning`) | Partial | No | **Yes** |
| **Retention-Safe SQLite Archive** (survives 30-day CLI log purges) | Partial | Yes | **Yes** |
| **Zero Repo Mutation** (no commit trailers, no `.git/refs` notes) | Yes | No | **Yes** (`record-hook` spool) |
| **Post-Commit Revert & 30-Day `git blame` Line Survival Rate** | No | Partial | **Yes** |
| **High-Burn Turn Spike & `RETRY_LOOP` Forensics** (zero prompt/arg leaks) | No | No | **Yes** |
| **Sub-10ms Indexed SQLite CLI & `--shareable` Redacted HTML** | No | No | **Yes** (`3.5ms`, `CSP default-src 'none'`) |
| **Runtime Dependencies** | Node / Rust | Go / Rust | **Zero** (Python 3.11+ stdlib) |

---

## High-Burn Root-Cause Forensics & Multi-Grain Heatmap

![TokenBlame Heatmap and High-Burn Forensics Radar](docs/assets/tokenblame-radar.png)

- **Allowlisted Tool Forensics (Zero Leakage):** Extracts peak turn spikes (`Peak #T: Out / Fresh`) and automatic loop warnings (`RETRY_LOOP(Edit x132)`, `RETRY_LOOP(Bash:pytest x9)`) using an allowlist of tool/command basenames — **never** storing command arguments, file paths, or prompts.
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

# Open dashboard in your browser (or Orca tab when running inside Orca):
tokenblame open
tokenblame open --shareable

# Sub-10ms filtered queries powered by indexed observatory.sqlite:
tokenblame summary --days 7
tokenblame summary --days 30 --lane my-repo --json

# Check environment, detected agent logs, timezone, and hook status:
tokenblame doctor

# One-click 1:1 provenance hook setup (with automatic backup & --uninstall):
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

---

## Optional 1:1 Commit Provenance Hook (`record-hook`)

To upgrade concurrent same-repo agent sessions from time-window heuristics (`[-2h, +12h]`) to deterministic **1:1 `EXACT_HOOK_OID`** attribution without adding files, trailers, or git notes to your repositories:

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
- **Honest API-Equivalent Pricing:** Uses pinned official token rates (`input`, `cache_write`, `cache_read`, `output`), labels alias/fast-mode tiers explicitly, and leaves unpriced preview models as `unpriced` rather than fabricating USD totals.
- **Transparent Causality Tiers:** Separately badges `1:1 HOOK`, `SHA_META`, `WINDOW_HEURISTIC`, and `DAY_EPISODE` links so attribution strength is never overstated.

---

## Closing the Loop: Pre-Merge Verification

TokenBlame measures **post-hoc** token burn, retry loops, and 30-day patch survival. To **prevent** AI test shortcuts, tautological assertions, and surviving mutants *before* code merges on GitHub PRs, check out **[NoCheat Merge Gate](https://github.com/espressolee/nocheat-action)** — a deterministic, zero-LLM CI verification gate (`Apache-2.0`).

---

## License

Apache-2.0 — see [LICENSE](LICENSE).
