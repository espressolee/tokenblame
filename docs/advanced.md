# TokenBlame advanced settings

The [README](../README.md#environment-variables) lists the core settings: `TOKENBLAME_DIR`, `TOKENBLAME_TZ`, `TOKENBLAME_OPEN_COMMAND` and `TOKENBLAME_SCAN_ROOTS`. Most people need nothing else.

The settings below are optional. Each one is off until you set it, and the table says what happens when it is unset. None of them has a built-in default directory; TokenBlame reads only the paths you set. For `TOKENBLAME_WB_ROOT`, `TOKENBLAME_RESULT_ROOTS` and `TOKENBLAME_CONTROL_PLANE_PATHS`, the value `none` (any case) means off, the same as unset; it is never read as a path. Each value is read when a command runs, so a change applies to the next build.

For example (the paths are placeholders; use your own):

```sh
export TOKENBLAME_WB_ROOT=~/work/task-board            # or ~/work/task-board/board/handoff
export TOKENBLAME_RESULT_ROOTS='~/work/results-*'
export TOKENBLAME_CONTROL_PLANE_PATHS='~/agents/*:~/work/agent-config'
```

## Offline commands

- `guard` reads one session as JSONL on stdin or via `--session FILE`. With `--current` it also checks the working directory's Git index. Exit 0 is silent, 1 reports warnings and 2 indicates an input or index error.
- `route --task impl` (also `review` or `test`) reads a provider map on stdin. Supply Codex `rate_limits` with `used_percent` and a future `resets_at` in epoch seconds. Other providers use estimated windows with `window_hours`, `token_cap` and timestamped token `samples`. The recommendation never dispatches work. Exit 2 covers unavailable headroom.
- `prescribe` and `roi` read the existing observatory database. Select `--store FILE` or `--input FILE` (`-` reads stdin) for a JSON object with `sessions` and `commits` arrays. Only `roi` needs commits. All four commands support `--json`.
- `prescribe` ranks overlapping estimates from measured four-bucket sessions with turn or idle data. Summing estimates can double count savings. `roi` divides attributed spend by merged commits and signed surviving lines. Its main view combines exact hook and patch links, excludes transcript-only links and defaults to software. Use `--stratum all` or `--include-heuristics` for a wider scope or a separate heuristic view. Missing prices or outcomes can leave ratios unmeasured.
- Select agents with `init --claude`, `--gemini`, `--codex`, `--antigravity` or `--all`. The last two individual targets use `~/.codex/hooks.json` and `~/.gemini/config/hooks.json`. Preview with `--dry-run`. Adding `--guard` registers `guard --current` on Stop or AfterAgent. Check support in your client. Repeat the selection with `--uninstall` to undo owned entries. Keep the private backup and state together.
- A receipt for a nonempty single-parent or root commit can carry a stable patch ID. A missing original and one matching diff in the same repository window can earn `PATCH_ID_HOOK` after exact matching. Competing claims or duplicate live diffs block recovery. `CROSS_CWD_TOOL_PATH` identifies a repository inferred from strong tool-path votes only when cwd and nested matching failed. It supplies no commit proof.

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_SESSION` | Supplies the JSONL path for `guard --current` when no explicit session is given. | Reads piped input or checks only the index. |

## Windows (Docker)

On Windows, run TokenBlame in a Linux container. This is experimental: no run on a Windows machine has been checked yet. Under WSL you need none of this if the agents and the repositories are inside WSL too; install and run it there as on Linux.

Build the image once (this step needs the network). Then run this in PowerShell, with your own code folder in the first line:

```powershell
docker build -t tokenblame https://github.com/espressolee/tokenblame.git

$code = "C:\Users\me\code"; mkdir -Force "$HOME\tokenblame" | Out-Null
docker run --rm --network none `
  --mount "type=bind,src=$HOME\.claude\projects,dst=/home/tokenblame/.claude/projects,readonly" `
  --mount "type=bind,src=$HOME\.codex\sessions,dst=/home/tokenblame/.codex/sessions,readonly" `
  --mount "type=bind,src=$code,dst=/repos,readonly" `
  --mount "type=bind,src=$HOME\tokenblame,dst=/out" `
  --mount "type=volume,src=tokenblame,dst=/data" `
  -e "TOKENBLAME_PATH_MAP=$code=/repos" `
  -e "TOKENBLAME_AUTHOR_ALLOW=$(git config --global user.email)" `
  -e "TOKENBLAME_TZ=Europe/Berlin" `
  tokenblame
```

Put your own time zone in the `TOKENBLAME_TZ` line (an IANA name, for example `America/New_York`). A container runs in UTC, so without that line a session late in the evening can land on the wrong day. You can change the zone later: the next run reads the logs again and moves every day. Only a deleted log that crossed midnight stays whole, on the day of its last request.

Then open `observatory.html` in the `tokenblame` folder of your profile (`tokenblame open` cannot start a browser from the container). Leave out the line of an agent that you do not use, and of a folder that you do not have: Docker stops if a folder is missing. For other agents add a line for each folder, to the same place below `/home/tokenblame`: `.gemini\tmp`, `.gemini\antigravity`, `.gemini\antigravity-cli`, `.local\share\opencode`, `.local\share\kilo`, `.copilot`, and for Qwen Code `.qwen\usage` and `.qwen\projects`. For Goose, mount the folder that holds its `sessions` folder to `/home/tokenblame/.local/share/goose`; where Goose keeps it on Windows was not checked. For Cline, mount `.cline\data\sessions` and, for the older store, the folders `tasks` and `state` of `AppData\Roaming\Code\User\globalStorage\saoudrizwan.claude-dev` to `/home/tokenblame/.config/Code/User/globalStorage/saoudrizwan.claude-dev`; this was not tried on Windows. An agent whose folder is not mounted is missing from the totals without a warning. Logs and repositories are mounted read-only. The folders of OpenCode, Kilo CLI, Copilot CLI and Goose are mounted whole, because the newest rows of a database can stand in a file beside it; they can also hold settings or a login, and the container has no network. The container writes the page to `/out` and its own database to the Docker volume `tokenblame`; the database makes the next run fast and keeps Claude Code, Codex CLI, Gemini CLI and Antigravity sessions whose logs were deleted, as long as you still mount the log folder of that agent; without its line they are missing from the totals until you mount it again. OpenCode, Copilot CLI, Kilo CLI, Qwen Code, Goose and Cline are counted only while their logs exist.

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_PATH_MAP` | Says where a Windows folder named in the logs is mounted: `C:\Users\me\code=/repos;D:\work=/work`. Case and the kind of slash do not matter, `/c/...` and `/mnt/c/...` are understood too, and the longest folder wins. A session in a Windows folder that no pair covers is counted but not linked to a commit through its folder, its repository name or a commit id in its text. | Paths are used as the logs name them. |

Compressed Codex logs (`.jsonl.zst`) are read too: the image contains the `zstd` program. Where no zstd reader is found, for example in an installation without Docker, the output says how many of these logs were not read.

Limits: Codex sessions that are only in `state_5.sqlite` are missing, because the command mounts the `sessions` folder alone (the folder above it holds your login). Below the mapped folder, names must have the same upper and lower case as on disk. A linked Git worktree cannot be read, because its `.git` file holds a Windows path. `tokenblame init` does not run on Windows.

## Known limits

- **A link from the time is a guess.** Without better evidence, a session is linked to at most 10 commits in its repository, from 2 hours before to 12 hours after its last request of that day. A commit that a person made by hand in that time is linked too. Such links are counted as `TIME_WINDOW_HEURISTIC` with the outcome `WINDOW_OUTCOME`, never as `VERIFIED_OUTCOME`.
- **Survival is a sample.** At most 30 repositories, 30 commits per repository and horizon, and 18 files per snapshot are measured, and the page shows how much that was. Renames are not followed, so lines in a renamed file can count as gone. The numbers have not been checked yet against repositories with a known answer.
- **Prices are a fixed table in the program.** Old requests are priced at the rates of the installed version, not at those of their day. Rates for batch or free use and for audio are not known to it.
- **Imported outcome records count as verified.** If you set `TOKENBLAME_WL_ROOT`, a record with the same day and repository name marks a session without a commit as `VERIFIED_OUTCOME` (`EPISODE_DAY_MATCH`).

## Known limits of the newer readers

The readers for GitHub Copilot CLI, Kilo CLI, Qwen Code, Goose and Cline are new, and the one for OpenCode was changed at the same time. In ordinary use no total is known to be too high. The tables list the rare cases in which a total is wrong: find what you did in the first column. "Warning" means a line in the output of `tokenblame build` and on the page.

What the rules rest on: for Copilot, public sources and the real logs of one person (35 sessions); how forked and resumed sessions look is known from public sources only. For Kilo, Qwen, Goose and Cline, public sources only. Each case below was checked with made-up logs.

### GitHub Copilot CLI

An *old session* is one that began with a Copilot version that did not yet write every model call into the event file. Such files hold at most a sum at the end of each run (`session.shutdown`), and before version 0.0.422 no counts at all; newer ones have a `session.usage_record` line for every call (known from version 1.0.105 on). "If Copilot repeats the rows" means: if its database lists the calls of the original again under the fork. We do not know whether Copilot does that; if it does not, these cases are counted right.

| What you did | Total | Warning |
| --- | --- | --- |
| **Forked** an old session | Too high if Copilot repeats the rows: the old calls count once more for every fork | Yes |
| Forked a session, and the start of the fork's event file is gone (rotated away, cut or damaged) | Too high if Copilot repeats the rows | Usually, but it does not name the reason |
| Forked a session, then **deleted or renamed** the folder of the fork | Too high if Copilot repeats the rows | No |
| Renamed the folder of an old session, or deleted an old session that had been forked | Can be too high: its calls can count from the sum and from the database | No |
| Forked a session that used sub-agents, then deleted the original | Can be too high; how Copilot names sub-agents there is not known | No |
| Forked an old session, and there are no database rows | Can be too low if Copilot starts the sums of a fork at zero again; we assume that they go on | No |
| **Resumed** an old session, and a later call did not reach the database (a crash, or a build during a call) | Too low: where the event file and the database each lack a call of the other, only the larger one counts | Yes; no if the session's folder is gone |
| Resumed an old session whose database rows have no time (`created_at`) | Too high; today Copilot fills it | Yes |
| Resumed an old session, and an old and a new call have exactly the same token counts | Can be too high by one call | Yes |
| Nothing special, but two different calls have exactly the same token counts, and each is in only one of the two places | Too low by one call | No |
| Have a **database** that lacks calls of an old session (deleted and rebuilt, or never complete) | Too low: its rows are used although the sum is larger | Yes |
| Killed a run of an old session, or used a version before 0.0.422, and the database has no rows for it | Too low: those calls are nowhere | No |
| Edited or damaged the start of an event file, and the database lacks those calls too | Too low | Not always |
| Updated to a Copilot that names a token field differently, in a resumed old session, and the database lacks the call | Too low by the changed calls | No |

The warning that two sources "do not agree" also appears when the total is right, for example because an old session was resumed after an update and the database holds its older calls as well, or because the two sources spell a model name differently. So it does not say that a number is wrong, only that you should look at this table.

Calls that a fork copied from an old session without database rows count once, but can be shown under the fork, with its folder and branch; the original can then be missing from the list. With hundreds of old sessions and thousands of database rows of deleted sessions a build can take several seconds longer.

### Kilo CLI and OpenCode

| What you did | Total | Warning |
| --- | --- | --- |
| Imported a Kilo cloud session that is also in the local database | Too high: it counts twice, unless both copies carry the same generation id. The same holds for any copy that keeps the time of the original session | No |
| Forked a session while an answer was still running | Too high by the steps of that answer finished so far, unless they carry a generation id | No |
| Used another release channel of Kilo (`kilo-<channel>.db`) | Too low: only `kilo.db` is read. Set `KILO_DB` to the other file | No |
| Have a database with both the older tables (`session`, `message`, `part`) and the newer ones (`session_v2`, `session_message`, `session_part`) | Too low if they hold different sessions: for OpenCode only the newer tables are read, for Kilo only the older ones | No |
| Have a step without readable token counts (damaged, or an unknown version) | Too low: all requests of that session with the same model on the same day are left out | Yes |
| Have a damaged row | Too low by that row, or by the whole session if it is the row of the session | Yes |

### Qwen Code

The *usage file* is the monthly file `usage/token-usage-YYYY-MM.jsonl`.

| What you did | Total | Warning |
| --- | --- | --- |
| Branched a branch, then deleted both older chats | Too high: the calls of the first session count twice | No |
| Nothing special, but the first call of a session is older in the chat file than in the usage file, and the two do not hold the same token counts (how often that happens in real files is not measured) | Too high by that call | No |
| Used an OpenAI or Qwen sign-in in a session without lines in the usage file, and the provider reported reasoning tokens but no total | Too high by the reasoning tokens | No |
| Switched usage statistics off, used a Qwen Code before 0.19 in a session that already had lines in the usage file, or deleted the newest usage file | Too low: from a session's first line on only the usage file counts, so the later calls are missing | No |
| Updated from a Qwen Code without usage files while the clock was set back, or an older call has exactly the counts of a later one in the usage file | Too low by those older calls | No |
| Keep the logs where TokenBlame may not read them (written by root or a container) | Too low; one closed folder can hide other projects too | Yes for a file, no for a folder |

Qwen does not record cache writes on their own. With an Anthropic model they are part of the fresh input: the total is right, but the fresh input is too high and the cache writes stand at 0.

### Goose

The *ledger* is the table `usage_ledger`, which Goose has since its database version 15. *Older usage* is what the totals of a session hold beyond the ledger. It counts on the day on which the session began.

| What you did | Total | Warning |
| --- | --- | --- |
| **Imported** a session of Claude Code, Codex or Pi | The imported part is left out, also where TokenBlame does not read the original (Pi, or a deleted log) | Yes |
| Imported a session before Goose had the ledger, or one that kept the dates of the original (Goose marks an import nowhere that we know of) | Too high if no message is older than the session and the original log is still there | No |
| Used an older Goose (up to database version 14) with the database of a newer one | Its calls are only in the totals of the session: they count on the day on which the session began. If the session has no message, they look like an import and are left out | Only if left out |
| **Copied** a session before Goose had the ledger, and went on in the copy | Too low: its older usage looks like an import and is left out | Yes |
| Used a provider that starts Claude Code, Codex or Gemini CLI | These sessions are left out; too low if that agent wrote no log, or if you changed to such a provider only later in the session | Yes |
| Changed from such a provider to another one in the same session | Too high: only the last provider is recorded | No |
| Have sessions from before Goose recorded the cache (database version 14) | Their older usage is left out, because the split into fresh and cached input is not known | Yes |
| Began a session before Goose recorded the cache and went on after it | The total is right, but the older cached input stands as fresh input, and the cost is too high | No |
| Changed the model in a session with older usage | The total is right; the older part has no price if the ledger shows several models, else it has the price of the last model | No |
| Used a provider whose `total_tokens` is larger than input plus output | Too low by the difference, probably reasoning | Yes |
| Have two databases, for example one under `Library/Application Support/Block/goose` | Too low: only the first one found is read. Set `GOOSE_PATH_ROOT` if yours has the folder `data/sessions` | No |

### Cline

The *newer store* holds sessions (`*.messages.json`), the *older store* tasks (`ui_messages.json`). A task that went on in the newer store counts with both parts. Cline copies the sum of the old requests onto one answer there; TokenBlame finds that sum by its four counts in `state/taskHistory.json`, or by Cline's note that an old conversation goes on, and leaves it out if the old requests are counted.

| What you did | Total | Warning |
| --- | --- | --- |
| Used the older store with a provider that is not in the [list](https://github.com/espressolee/tokenblame#supported-agents), or have tasks from before Cline noted the provider | Too low: these requests are left out | Yes |
| Went on with an older task in the newer store, and Cline's history no longer has its sums and the answer with the sum does not name the provider `unknown` | Too high by the old part | No |
| Let Cline summarise a long conversation (compaction) | Too low by the call that writes the summary: Cline puts it nowhere on disk | No |
| Restored a checkpoint after you changed the provider | The deleted requests stand in one sum, which is read by the rule of the one provider noted there: the total can be too high or too low by their cached input | No |
| Used the provider `openai` or `litellm` in the older store | The total is right, but part of the cache writes can be ordinary fresh input | No |
| Used `vercel-ai-gateway` in the older store with an older Cline (seen in 3.38.0) | Perhaps too high by the cache writes: they may stand in the input too | No |
| Used `moonshot` in the older store with an older Cline (seen in 3.38.0) | The total is right, but cached input stands as fresh input, and the cost can be too high | No |
| **Imported** a session of Claude Code, Codex or OpenCode | The imported part is left out, also where the original log is gone | No |
| Imported a session, forked it and deleted the import | Too high by the imported part, if the original log is still there: the fork does not say that it was imported. Answers whose cached input is larger than their input are left out; Claude Code counts input without the cache, so its answers can look like that | Only for the answers left out |
| Have a session whose manifest (`<session>.json`) is damaged, or an import without a readable time | Too low: it is left out, because it may be counted from another log | Yes |
| Have a file that is cut, or that Cline was writing during the build | Too low until the next build that can read it | Yes |
| Used Claude Code as the provider inside Cline | Left out; too low if Claude Code wrote no log | Yes |

As long as a file of Cline cannot be read, every build reads all of its files again.

### All agents

- A folder of Claude Code, Codex CLI, Gemini CLI or Antigravity that may not be read is skipped without a warning too. A single log file that may not be read is named.
- `tokenblame items` covers only Claude Code and Codex CLI. `tokenblame doctor` looks only for the log folders of Claude Code, Codex CLI, Gemini CLI and Antigravity.
- If a build ends with `Could not determine home directory` or `Symlink loop`, check `QWEN_HOME`, `QWEN_RUNTIME_DIR`, `KILO_DB`, `COPILOT_HOME`, `GOOSE_PATH_ROOT`, `XDG_DATA_HOME`, `XDG_CONFIG_HOME` and the variables that begin with `CLINE_`: one of them names a user or a link that does not work.
- If one of TokenBlame's own databases is damaged, the build renames it to `<name>.damaged-1`, starts a new one and says so in every build until you move that file away. Sessions whose logs are deleted may be only in the damaged file.
- The shareable files and `export-ledger` show a model name only if it is made of words from public model names, single letters, dates like `20250514` and numbers of up to four digits. Any other name, also a new public one or one with a longer number, appears as `local-model-` with six characters, and a fine-tuned model as, for example, `fine-tuned-gpt-4o-` with six characters. The page for yourself shows the full name.

## Claude cost is a lower bound

TokenBlame adds up the requests in the Claude Code transcripts. Claude Code also writes its own sum there, and that sum is higher. Measured on the newest 400 sessions of one machine:

| Less than Claude Code's own sum | Before 3.1.0 | 3.1.0 |
| --- | --- | --- |
| Tokens | 5.8 % | 4.5 % |
| Output tokens | 17.3 % | 3.0 % |
| Cost | 32 % | 2.7 % |

The cost was further off than the tokens, because the calls that were missing are mostly input at the full price, because two models had no price yet, and because every cache write was priced as a five-minute one.

- **Advisor calls are now counted.** A request can ask a second model for advice. Its tokens stand in a separate list of the request (`usage.iterations`) and not in the main numbers. They are counted under the advisor's own model and price.
- **Some requests are not in the logs at all.** After a finished turn Claude Code sends one more small request that reads the whole context from the cache again, probably for its prompt suggestions. A compaction and a few small helper calls leave no usage in the log either.
- **Cache writes now cost what their duration costs:** 1.25 times the input price for five minutes, 2 times for one hour. Claude Code mostly writes for one hour. Where the log does not say how long, or its parts do not add up, the five-minute rate is used, and `build` and the page say for how many tokens (`cache_write_unsplit`). Rates from your own pricing file are used as they are, one rate for all cache writes.
- **Sessions from another machine keep the cost that machine calculated.** A ledger exported by a version before 3.1.0 still has the old, lower cost: export it again there with 3.1.0.
- **Logs deleted before 3.1.0 read them** get the right rate for their cache writes from the kept counters, but their advisor calls were never stored and stay missing.
- **Long prompts of Haiku 5.5** (over 100,000 tokens) cost five times as much; that is not in the table yet.

So read the Claude tokens and their cost as a lower bound. `build` and the full page show the requests that are not in the logs on their own line, as Claude Code's own sum minus the requests we read (`totals.claude_background`). They are never part of the totals. For sessions without such a sum, and after its last entry, that number is unknown, and the line says for how many.

## Sessions without a price

Antigravity logs often name a worker or a profile and not a model. TokenBlame then looks in the conversation database beside the log (read-only) for the model that answered that request, and counts in the record's `model_basis` how each request was resolved: `session_database` (found there), `no_public_model_name` (only a private display name is stored, or the names of several models) or `not_recorded`. In the last two cases the log's own name stays, the tokens are counted and the session is unpriced. TokenBlame never guesses a price.

You can give such a name your own rates with `build --pricing-file`. Use the name exactly as the report shows it:

```json
{"models": {"my-worker-profile": {"input": 1.0, "cache_write": 1.25, "cache_read": 0.1, "output": 4.0}}}
```

A session whose log has not changed is not looked up again; `build --full` does that.

## When a log format changes

If a token field that TokenBlame reads is missing or is not a whole number, the record it belongs to (session, model and day; for Goose and Cline only the request itself) is left out of all totals. A database of OpenCode, Kilo CLI, Copilot CLI or Goose without the expected tables, or any database without expected columns, is left out as a whole; an OpenCode database without any table stays silent. The build goes on, and the terminal, the page and `totals.format_warnings` in the IR name the agent, its version if the log has one, the field and the number of records:

```text
- WARNING changed log format or empty database, claude 9.9.1: field or table output_tokens is missing in 1 records; 1 sessions not measured and left out of all totals (a whole database counts as 1). A newer TokenBlame may read it
```

If another field has a value that it cannot have (a number as a model name, or in the five newer agents a time that is no time), or a line is damaged, only that line or row is left out. The warning names the field and how many records were left out. The last line of a log is no damaged one if its line end is missing, because the agent may still be writing it. `export-ledger` prints the same warnings on the error output and goes on with the other rows.

If a log file holds something, but not one record of a kind that TokenBlame knows, the warning names the agent and the number of such files. A session that was only opened gives no warning.

A record type that TokenBlame does not know but that carries token counts is named in the same way. The other requests of that session stay measured, so totals may then be too low. The shareable files leave out the name of such a type, because it is text from the log.

Other warnings do not mean that a format changed. One counts log files that could not be read. One says that the store of OpenCode, Kilo CLI, Copilot CLI, Goose or Cline could not be read; it also appears when a folder above the store is closed to you and the agent was never installed. Others say that records were left out although they could be read, and how many tokens they hold: [Goose](#goose), [Cline](#cline). One names a file of Cline that is cut. The rest are about Copilot CLI: an event file that is missing, closed or outside its folder, and [two sources that do not agree](#github-copilot-cli).

## What a shared file still tells

Only fields on a fixed list go into the files of `build --shareable`, each with its type; everything else stays at home. Repositories are numbered (`repo-01`); sessions, commits and hosts have aliases that are new in every build. Still, a stranger can learn from such a file:

- **When you worked:** start and end of each session, and your time zone. A commit has its day and its place in the list, but no time.
- **How much:** exact tokens and cost of each session and of its largest turns, and, if you gave a quota file, your use of the quota and when it resets.
- **With what:** the agents, public model names and kinds of tools.
- **On what:** the number of repositories and commits, and how many lines of each commit survive. Somebody who already has the repository may recognise a commit by that.

A model name is shown only if it is made of words from public model names, single letters, dates like `20250514` and numbers of up to four digits. Any other name, also a new public one or one with a longer number, appears as `local-model-` with six characters, and a fine-tuned model as, for example, `fine-tuned-gpt-4o-` with six characters. The page for yourself shows the full name.

A ledger of `export-ledger` tells the session times, the time zone, the exact tokens, the agents and public model names, and the text that you gave as `--host-tag`. With `--with-commits` it also holds full commit ids; in a public repository anybody can look them up. The number of repositories is not in it. A ledger that you imported keeps its agent names and host tags when you export it again with `--no-refresh`.

**Aliases in a ledger**

- A session id is written as a hash without a secret. It has to be the same in every export, or a session that stands in two files would count twice. Whoever already knows a session id can therefore find its row. Most agents use long random ids; those of Goose are a date and a number and can be guessed, and say no more than the start time beside them; if a log has none, the name of its file or folder takes its place, and that can be guessed.
- The alias of a private model is made with a random text in your data folder (the file `export_salt`, only for you). It stays the same as long as that file does. Another computer, another `--out-dir` or a CI job that starts empty gives the same model another alias, so after a merge it can stand in several lines. The totals do not change.
- Ledgers of older versions can still be imported. A session that is in an old and in a new export counts once, also if its private model has another name in each.

Files that you shared before stay as they are. Versions up to 3.1.2 could write private model names into them, and the exact time of each commit into `shareable-ir.json`: make them again.

**Rights of folders:** folders that TokenBlame makes are open only to you (0700), its files too (0600). A folder that was there before keeps its rights, so look at them yourself if you choose the folder with `--out-dir` or `--output`.

## Discovery labels and imported records

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_LANE_LABELS` | Adds or overrides discovery labels using a JSON object that maps scan-root directory names to labels. | Labels `projects` as `Projects` and uses the directory name for other scan roots. |
| `TOKENBLAME_GWL_DIR` | Imports commit records and repository mappings from a Git worklog export directory. | Skips the worklog import. |
| `TOKENBLAME_WL_ROOT` | Reads optional outcome episode records from a configured directory. | Skips episode loading. |
| `TOKENBLAME_AGY_SESSIONS_ROOT` | Harvests, read-only, an absolute directory of per-agent Antigravity data dirs laid out as `<root>/<id>/brain/<conversation>/.system_generated/logs/transcript.jsonl`, each with an optional `conversation_summaries.db`. Only `transcript.jsonl` and that database are read. The database's `-wal` and `-journal` files are read as part of it. The database is copied and only the copy is opened. TokenBlame refuses a relative path, a root that is a link, and any link or special file beneath the root, and reads nothing through them; the build counts each refusal in `antigravity_sessions_refused`. Records are `antigravity`, like the IDE and CLI stores. A conversation found in several stores or directories counts once. A measured copy beats a token-less one and identical copies collapse. When histories differ, the larger one is kept and the conversation is flagged in `antigravity_copy_conflicts`. Archived sessions are kept per root, so changing the root does not bring back the previous root's sessions. The value `none` (any case) means off. | Reads only the IDE and CLI stores under `~/.gemini`. |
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

## Per-item attribution (`tokenblame items`)

`tokenblame items --days 7` sums Claude Code and Codex tokens and API-equivalent USD per work item of an orchestrator that dispatches workers. The exact join key is the worker's own dispatch preamble, and it must *open* the prompt: in a user text message (never a tool result), the first text block that is not a whole harness block starts with the dispatch header line (`You are working inside <X>. You are a dispatched worker.`), followed only by `Your …` lines up to `Your <tool> session ID is: <S>` (within 12 lines), and the text carries a command template `--from <S> ... --task-id task_… --dispatch-id ctx_…`. Any instruction, quotation mark or markup before the header, or a preamble in a later content block, means the preamble is quoted, not the prompt. A harness block (Codex `AGENTS.md` instructions, `<environment_context>`, and similar) is skipped only when it opens with a known harness element and consists wholly of complete harness elements; any text before, between or after them (for example "Please review this transcript:") means the block is the prompt. Only the transcript's first user message (after whole harness-context messages) can bind the transcript to `<S>`; a later message that opens with a preamble for `<S>` starts a follow-up segment. Preamble-like text is recognised by a session line plus a dispatch template issued by that session; a quotation lacking either is ordinary text and changes nothing. A *reworded* header is a header-shaped opening (a plain first sentence, then only `Your …` lines up to the session line) whose first line is not the dispatch header. Sessions whose first message replays another agent's history for review (for example a Codex approval reviewer) contain that agent's preamble nested: their tokens stay in overall usage (the `all` totals) but are unattributed (`preamble_ambiguous`), not counted in the reviewed item's exact totals.

What fails safe — the tokens after the message go to `preamble_ambiguous`, never to an item:
- in a first message: a preamble that does not open it (introduced by other text, quoted, nested in a later block or after prose in a harness-looking block), a reworded header, or one naming several sessions or dispatches;
- any preamble after a first message that did not bind;
- in a bound worker: a message opening with a preamble (exact or reworded) for another session, several sessions or dispatches, or a reworded header naming a different dispatch of the same session (the tokens before it keep their owner).

What does not fail safe — exact ownership can be wrong without any signal:
- a first message that is itself a plain-text paste beginning with the exact dispatch header binds as a real dispatch (no local record links a dispatch to the native session id);
- in a bound worker, a quoted, introduced or nested preamble (one that does not open its message, or whose first line is markup, a quotation mark or a bracketed note) is treated as a quotation and the current owner keeps being charged, even if it was in fact a new dispatch delivered in that form;
- a header rewritten beyond the reworded shape (e.g. lines other than `Your …` before the session line) in a bound worker is likewise read as a quotation;
- a reworded header for the dispatch already running changes nothing.

Every request after a preamble, up to the next one, belongs to that dispatch. Files are the same set `build` reads (a Codex `.jsonl` and its `.jsonl.zst` twin count once; archives purged from disk that `build` still serves from its cache are not read). Segment tokens are exact differences of the stock parsers on file prefixes, so pricing and dedup match `build`; a Claude request whose usage is rewritten after a later preamble is withheld from every dispatch (`revised_across_boundary`), and each file's emitted rows are checked against its full parse (`reconciliation.mismatched_files`). Sub-agent transcripts inherit the root session's dispatch: exactly (`parent_link`) when the root has one dispatch, else by start time (`parent_time`, shown as heuristic and kept out of exact totals). Everything else lands in an explicit `unattributed` bucket by reason (`pre_dispatch`, `dispatch_unlinked`, `dispatch_multi_item`, `control_plane`, `no_dispatch`, `preamble_ambiguous`, `revised_across_boundary`); `totals.by_provider` splits all four totals per provider. Antigravity, Cline, Copilot CLI, Gemini CLI, Goose, Kilo CLI, OpenCode and Qwen Code are not covered.

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_ITEMS_COMMAND` | Read-only command (shell words) that prints item-list JSON: items with `number`, `title`, `status` and `links` of `kind: dispatch` carrying `ref` / `latest` dispatch ids. While a page carries `nextCursor`, it is re-run with `--cursor <value>`. `--items-command` (repeatable) or `--items-json FILE` take precedence. | `items` exits 2 and names the missing source. |
| `TOKENBLAME_DISPATCH_PARENT_COMMAND` | Read-only command with a `{dispatch}` placeholder that prints the dispatch record (`{"result": {"dispatch": {"id": …, "followUpOf": …}}}`). Only the requested record's own `followUpOf` is followed, and only when its `id` matches; creator or retry parents and keys nested elsewhere are ignored. Unlinked dispatches walk this chain to the first linked id (`follow_up_chain`, exact; the path is in `follow_up_paths`). `--no-chain` turns it off. | Unlinked dispatches stay in `dispatch_unlinked`. |

## Commit authorship and survival strata (v3.0)

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_AUTHOR_ALLOW` | Comma-separated author email addresses or email wildcards (for example `me@example.com,*@my-laptop`): your own identities. When set, a commit counts only if its author **email** matches one of them or a local-bot pattern; the author name is never matched, because anyone can commit under your name with their own email; commits by other authors in your local clones of upstream projects are left out of the commit count, the heatmap and every linkage tier. Matching is case-insensitive. The list itself is never written to the IR. `none`, `off`, `0` or `false` is an explicit opt-out (every commit counts; shown as UNFILTERED). | Per-repo discovery (3.0.0rc5): each repo's `git config --get-all user.email` plus `GIT_AUTHOR_EMAIL`, plus the local-bot patterns (entries without `@` are ignored). A repo with no identity is counted unfiltered, and `doctor`, the build summary, the IR `author_filter` (`source`, `status`, `warning`) and `observatory.html` say UNFILTERED / UNCONFIGURED. |
| `TOKENBLAME_BOT_AUTHORS` | Comma-separated extra local-bot author patterns (for example `release-bot@users.noreply.github.com`). Built in: `*@localhost`, `*@local`, `*.local`, `*@local.invalid`, `*.invalid`, `noreply@anthropic.com`. Bot commits are kept by the author filter and drive the `bot_state` survival stratum. | Only the built-in patterns. |
| `TOKENBLAME_REPO_TYPES` | Comma-separated `<repo name or path pattern>=<software\|static_docs\|bot_state>` overrides for survival stratification. | A repo whose commits are mostly by bots is `bot_state`, one whose tracked files are mostly prose or data (`.md`, `.tex`, `.txt`, ...) is `static_docs`, everything else `software`. |

Always on, no setting: commits authored before the `--since` bound (git's `--since` filters on the committer date, so a rebased upstream commit could otherwise reappear on an old day) are dropped; a commit present in several local clones is indexed in every clone; a session opened in a directory that holds nested repos is attributed to the nested repo its tool calls touched, when one repo has a strict majority of those paths. The page shows the current-head 30-day survival and `pending_unmerged_lines` next to the `t+30d` snapshot, survival per repo type, the overcount ratio of `~/.claude/stats-cache.json` against deduplicated transcripts (never added to totals), and `UNWIRED / UNMEASURED (0 episodes loaded)` instead of "No high-burden episodes detected" when no episode was loaded.

## Plugins

| Variable | Effect | Default when unset |
| --- | --- | --- |
| `TOKENBLAME_NOCHEAT` | Enables the read-only NoCheat verdict summary when set to `1`, `true`, `yes` or `on`. | Leaves the summary off and skips reading verdict receipts. |
