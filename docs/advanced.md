# TokenBlame advanced settings

The [README](../README.md#environment-variables) lists the core settings: `TOKENBLAME_DIR`, `TOKENBLAME_TZ`, `TOKENBLAME_OPEN_COMMAND` and `TOKENBLAME_SCAN_ROOTS`. Most people need nothing else.

The settings below are optional. Each one is off until you set it, and the table says what happens when it is unset. None of them has a built-in default directory; TokenBlame reads only the paths you set. For `TOKENBLAME_WB_ROOT`, `TOKENBLAME_RESULT_ROOTS` and `TOKENBLAME_CONTROL_PLANE_PATHS`, the value `none` (any case) means off, the same as unset; it is never read as a path. Each value is read when a command runs, so a change applies to the next build.

For example (the paths are placeholders; use your own):

```sh
export TOKENBLAME_WB_ROOT=~/work/task-board            # or ~/work/task-board/board/handoff
export TOKENBLAME_RESULT_ROOTS='~/work/results-*'
export TOKENBLAME_CONTROL_PLANE_PATHS='~/agents/*:~/work/agent-config'
```

## Discovery labels and imported records

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_LANE_LABELS` | Adds or overrides discovery labels using a JSON object that maps scan-root directory names to labels. | Labels `projects` as `Projects` and uses the directory name for other scan roots. |
| `TOKENBLAME_GWL_DIR` | Imports commit records and repository mappings from a Git worklog export directory. | Skips the worklog import. |
| `TOKENBLAME_WL_ROOT` | Reads optional outcome episode records from a configured directory. | Skips episode loading. |
| `TOKENBLAME_WB_ROOT` | Reads optional task handoff records (`board/handoff/*.jsonl`) from a configured directory, for example `~/work/task-board`; naming its `board/handoff` directory works too. The records feed the build's outcome links and the `gate_dwell` summary column. | Skips handoff loading; `gate_dwell` reports the missing setting instead of a share. |
| `TOKENBLAME_WORKSPACE_DIR` | Sets the directory used for optional worktree history and task metadata. Configure the corresponding filenames below to enable either input. | Skips workspace metadata loading. |
| `TOKENBLAME_WORKTREE_HISTORY_FILE` | Reads worktree history from a JSON file named by its basename within the configured workspace directory. | Skips worktree history loading. |
| `TOKENBLAME_TASK_DB_FILE` | Reads task IDs from a SQLite database named by its basename within the configured workspace directory. | Skips task database loading. |

## `record-hook` context keys

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_PANE_ENV_KEYS` | Sets the comma-separated names of environment variables that can supply a pane ID to `record-hook`. The first nonempty value wins. | Records no pane ID. |
| `TOKENBLAME_TERMINAL_ENV_KEYS` | Sets the comma-separated names of environment variables that can supply a terminal ID to `record-hook`. The first nonempty value wins. | Records no terminal ID. |
| `TOKENBLAME_WORKTREE_ENV_KEYS` | Sets the comma-separated names of environment variables that can supply a worktree ID to `record-hook`. The first nonempty value wins. | Records no worktree ID. |

## Optional linkage tiers and columns

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_RESULT_ROOTS` | Turns on the `RESULT_FILE` linkage tier. Lists results directories as shell-style patterns (for example `~/work/deliverables-*`), separated by the platform's path-list separator. A session with no commit or episode link that wrote `REPORT.md`, `*_REPORT.md`, `READOUT*.json`, `AUTOPSY.md` or `REVIEW_*.md` strictly below one of them is `RESULT_FILE_OUTCOME`. | No session is linked through a result file. |
| `TOKENBLAME_REPORT_COMMAND` | Sets the command (for example `mytool send --type done`) whose `--report-path <file>` names a session's own report. A claim counts when its leading words and every listed `--flag value` match, and the file lies under `TOKENBLAME_RESULT_ROOTS`. | Only written files count as result files. |
| `TOKENBLAME_PROTECTIVE_PATHS` | Lists path patterns. A high-burn session with no commit link whose working directory or repository is under one of them is `PROTECTIVE_VERDICT` (basis `CONFIGURED_PATH`) instead of `HIGH_BURN_NO_COMMIT`. | No session is protective. |
| `TOKENBLAME_PROTECTIVE_TOKENS` | Sets comma-separated words (for example `audit,review`). A high-burn session whose working-directory path component contains one of them, split on `-`, `_` and `.`, is `PROTECTIVE_VERDICT` (basis `AUDIT_PATH`). | No path word makes a session protective. |
| `TOKENBLAME_CONTROL_PLANE_PATHS` | Lists path patterns of orchestrator or agent-config directories (for example `~/agents/*`), separated by the platform's path-list separator. A session under one of them with no commit, episode or result-file link is `CONTROL_PLANE` (the Control-Plane / Orchestration bucket) instead of `HIGH_BURN_NO_COMMIT`, exploration or non-Git, and its spend feeds the `control_plane` summary column. | No session is control plane; the column reports which setting is missing. |

## Plugins

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_NOCHEAT` | Enables the read-only NoCheat verdict summary when set to `1`, `true`, `yes` or `on`. | Leaves the summary off and skips reading verdict receipts. |
