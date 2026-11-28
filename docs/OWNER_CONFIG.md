# Optional integrations and how the original author keeps them

STATUS: implemented (`tokenblame/config.py`, `cli.py`, `joiner.py`, `provenance.py`).
The package defaults name no one's directories or tools; every integration below is OFF unless its variable is exported.
Guard: `tests/owner_scan.py` (case-insensitive scan of every tracked file except this one), run by `tests/test_review_r2.py::TestNoOwnerLeak` and by a step in `.github/workflows/ci.yml`.

## Settings (environment variables, all optional)
| Variable | Meaning | Default |
|---|---|---|
| `TOKENBLAME_GWL_DIR` | git-worklog `site/current` directory (commit/repo-map import) | unset = off |
| `TOKENBLAME_WL_ROOT` | root holding `records/episodes/*.json` (outcome episodes) | unset = off |
| `TOKENBLAME_WB_ROOT` | root holding `board/handoff/*.jsonl` (handoff records) | unset = off |
| `TOKENBLAME_WORKSPACE_DIR` | workspace-manager data dir (worktree history, task db) | unset = off |
| `TOKENBLAME_WORKTREE_HISTORY_FILE`, `TOKENBLAME_TASK_DB_FILE` | bare file names inside `TOKENBLAME_WORKSPACE_DIR` to read (worktree-history JSON, sqlite with a `bot_work(task_id)` table) | unset = nothing read |
| `TOKENBLAME_DIR` | data/output directory | platform default (`.../tokenblame`); a `git-worklog` folder is never auto-selected |
| `TOKENBLAME_NOCHEAT` | `1`/`true`/`yes`/`on`: read `nocheat_verdicts.jsonl` from the data directory and add the NoCheat summary to the report | unset = file never read |
| `TOKENBLAME_SCAN_ROOTS` | extra repo-scan roots, `os.pathsep`-separated | none (README list only) |
| `TOKENBLAME_LANE_LABELS` | JSON object, directory name → lane label | `{"projects":"Projects"}` |
| `TOKENBLAME_PANE_ENV_KEYS`, `TOKENBLAME_TERMINAL_ENV_KEYS`, `TOKENBLAME_WORKTREE_ENV_KEYS` | comma lists of env var names recorded as `pane_key` / `terminal_id` / `worktree_id` in hook receipts | none |
| `TOKENBLAME_OPEN_COMMAND` | command that receives the dashboard URL as its last argument (`open` falls back to the system browser) | unset |

The hidden flags `--gwl-dir --wl-root --wb-root --workspace-dir` still exist and override the variables (`--workspace-dir` was `--orca-dir`). The IR key `orca_bot_work_count` is now `workspace_task_count`.
Old receipts that carry `orca_pane_key` are still read (as `pane_key`).

## Example for the author's own Observatory (keeps the previous behaviour)
Put these in the shell profile or in the wrapper that runs the build:

```sh
export TOKENBLAME_GWL_DIR="$HOME/Library/Application Support/git-worklog/site/current"
export TOKENBLAME_WL_ROOT="$HOME/projects/warmlogic-experience"
export TOKENBLAME_WB_ROOT="$HOME/projects/research-workbench"
export TOKENBLAME_DIR="$HOME/Library/Application Support/git-worklog/observatory"
export TOKENBLAME_WORKSPACE_DIR="$HOME/Library/Application Support/Orca"
export TOKENBLAME_WORKTREE_HISTORY_FILE="orca-usage-worktree-history.json"
export TOKENBLAME_TASK_DB_FILE="bot-work.sqlite"
export TOKENBLAME_NOCHEAT=1
export TOKENBLAME_SCAN_ROOTS="$HOME/Resonance:$HOME/lanes"
export TOKENBLAME_LANE_LABELS='{"Resonance":"Programme","lanes":"Lanes"}'
export TOKENBLAME_PANE_ENV_KEYS="ORCA_PANE_KEY,ORCA_AGENT_PANE"
export TOKENBLAME_TERMINAL_ENV_KEYS="ORCA_TERMINAL_ID,ORCA_TAB_ID"
export TOKENBLAME_WORKTREE_ENV_KEYS="ORCA_WORKTREE_ID"
export TOKENBLAME_OPEN_COMMAND="/Applications/Orca.app/Contents/Resources/bin/orca tab create --url"
```

This document is the only place in the repository that names these paths; the owner-term scan exempts this file and covers every other tracked file.

## Behaviour differences the author will see
- Shareable output no longer treats `Programme` / `Lanes` / `Orca` as generic lane labels (they are hashed like any other lane name); the generic labels are `Projects`, `Non-Git`, `Workspace`, `Unmapped`, `Unknown`.
- Directories added from workspace-manager worktree paths are labelled `Workspace` (was the tool's name).
- `open` no longer probes the tool's `status`; if the configured opener is missing or fails it opens the system browser.
- The harvest cache file is now `harvest_cache.<parser-revision>.sqlite` (one file per parser revision); the old `harvest_cache.sqlite` is left in place and can be deleted.

- The default data directory no longer switches to a `git-worklog` folder when one exists; set `TOKENBLAME_DIR` (example above) to keep using it.
- The workspace worktree-history and task-db files are read only when their file-name variables are set.

## NoCheat summary (optional plugin, decision 2026-11-29)
The `NoCheat` verdict summary (`render.py`, `nocheat_verdicts.jsonl`) stays in the package as an opt-in reader: it is off unless `TOKENBLAME_NOCHEAT` is truthy. It is not an owner path.
