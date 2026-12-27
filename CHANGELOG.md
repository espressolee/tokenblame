# Changelog

Older versions: [releases on GitHub](https://github.com/espressolee/tokenblame/releases).

## 3.2.0 (2026-12-27)

Five more agents are read: GitHub Copilot CLI, Kilo CLI, Qwen Code, Goose and Cline. The readers for Kilo, Qwen, Goose and Cline were built from public sources only and have not been tried on real logs. The one for Copilot CLI was checked with the real logs of one person (35 sessions). If a number looks wrong, please [open an issue](https://github.com/espressolee/tokenblame/issues).

If you use OpenCode, its numbers can change with this version, also those of past days, although you used nothing new. Those of other agents can go down where the same log or request was there twice.

**What changes if you already use OpenCode**

- Tokens can go down: messages that a forked session copied count once. Before, they counted again in every fork.
- Tokens and requests can go up: every step of an answer is counted. Before, an answer with several steps counted as one request with the tokens of its last step. Values per turn change too, because a step is now a turn.
- Tokens can go up: databases with the older tables (`session`, `message`, `part`) are read, and the finished steps of an aborted answer count.
- Day: a request with step data counts on the day on which it ended, not on the day on which the answer began.
- Repository: the folder noted in the message decides, and only then the folder of the session.
- Model: more names are recognised, so some sessions move from `opencode-unknown` to their model and get a price. A step that names its own model counts under that one.
- Failed tool calls: a command that ends with a nonzero exit code now counts as failed. More sessions can therefore get a `FAILURE_LOOP` label or a `RETRY_LOOP` flag.
- One step without readable token counts now takes all requests of that session, model and day out of the totals, with a warning. Before, the tokens of the answer were used.
- A database that cannot be read, or in which an expected table or column is missing, is now named in a warning. Before, the build said nothing, or stopped with an error if a folder above the database was closed.
- If `opencode.db` is a symbolic link, newly written rows are seen at the next build. Before, they could be missed until the database file itself changed.
- The first build after the update can show these differences as new use in the line "Since previous build".

**New**

- GitHub Copilot CLI: model calls from its event files and its database; a call that is in both counts once. `COPILOT_HOME` is followed.
- Kilo CLI: every step of an answer from `kilo.db`. The cost comes from TokenBlame's price table, not from Kilo. `XDG_DATA_HOME` and `KILO_DB` are followed.
- Qwen Code: the monthly usage files, and the chat and sub-agent files for what is older. `QWEN_HOME` and `QWEN_RUNTIME_DIR` are followed. Qwen does not record cache writes; the build output, the page and the JSON say so.
- Goose: every model call of its ledger, and what the session totals hold from before it. Imported sessions, and sessions that run Claude Code, Codex or Gemini CLI, are left out with a warning, because their tokens may already be counted from the log of that agent. `XDG_DATA_HOME` and `GOOSE_PATH_ROOT` are followed.
- Cline: the sessions of its newer store and the tasks of its older one, also in VS Code, Cursor, Windsurf and VSCodium. Copies in forked sessions count once, and of imported sessions only what came after the import. In the older store requests are left out, with a warning, if they name no provider or one that is not in the README's list, because it is then not known whether the input contains the cached part. What runs through Claude Code is left out too, because that agent's own log is read already. Cline does not record reasoning; the build output, the page and the JSON say so.
- The README has a [table of the agents](https://github.com/espressolee/tokenblame#supported-agents): what is counted, from which files, and what is not.

**Odd logs and copies, all agents**

- A log line, log file or folder name with something in it that cannot be used no longer stops the build. What cannot be read is left out, and a warning says how much and of which agent. A damaged database of TokenBlame's own is set aside, not deleted.
- Tokens can go down: a log that is also there through a link counts once, and so does a Claude Code request that stands in two session files. A link to a repository is the same repository. In `export-ledger`, a session now starts at its first request, not at its last.

**Also**

- Build warnings have new texts. "Changed log format" now stands only before warnings about fields, tables and record types; adapt a script that searches for it.
- `tokenblame items` names all agents that it does not cover.
- The first build takes about a tenth longer (3.8 s instead of 3.4 s for 60 MB of made-up logs); later builds do not.

**Not covered**

- OpenCode, Copilot CLI, Kilo CLI, Qwen Code, Goose and Cline are counted only while their logs exist. Sessions of deleted logs are kept for the other four agents.
- `tokenblame items` and `tokenblame doctor` do not know the five new agents.
- Qwen models have no price yet, nor do some models of Copilot CLI, Kilo CLI, Goose and Cline; add your own with `--pricing-file`.
- In rare cases a total is too high or too low, above all after forking, renaming or deleting sessions: [list of the cases](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#known-limits-of-the-newer-readers). The Copilot rules rest on public sources and on the real logs of one person (35 sessions), those for Kilo, Qwen, Goose and Cline on public sources only.

## 3.1.3 (2026-12-27)

Privacy update. If you have given files of TokenBlame to others, look at them again: they could say more than we promised.

**What was shown that should not have been**

- **Private model names.** `shareable-ir.json`, `shareable-observatory.html` and the ledgers of `export-ledger` showed the model name from the agent's settings as it is written there. A name of your own can hold a customer, a project, a user or a computer (`gpt-5.5-acme`, `zoe@studio`). Only names with a slash were replaced, and in a ledger so that somebody could try out names until one fits.
- **The time of each commit.** `shareable-ir.json` held the exact time of every commit and the size of its change. By that, a commit can be found in a public repository, and with it the repository.
- **Texts from your own optional files.** `shareable-ir.json` held the status of handoffs, the `oracle` and the names of cost fields of episodes, and two notes from the quota file. The status and the `oracle` stood in the workbench view of the shareable page too.

These files are made only when you ask for them. TokenBlame itself sends nothing anywhere.

**What you may want to delete or make again**

- Every `shareable-ir.json`, `shareable-observatory.html` and exported ledger that an older version made and that somebody else can see. They stay as they are until you delete them. Make them again with `tokenblame build --shareable` or `tokenblame export-ledger`. If the first two still lie in the data folder, TokenBlame now names them after each build; it deletes none. It does not recognise files that you moved or renamed, nor an old `shareable-ir.json` that holds no time of a session or commit when the old page no longer lies beside it.
- Folders called `tokenblame-sqlite-…` in your folder for temporary files: copies of an agent's database that stay behind when the computer goes off during a build. TokenBlame now deletes those that are older than an hour.

**What changes for you**

- Only fields on a fixed list go into the shareable files. A model name stays only if it is made of words from public model names, single letters, dates like `20250514` and numbers of up to four digits (so `gpt-5-4711` and `claude-u8642` stay as they are). A fine-tuned model becomes `fine-tuned-<family>-…`, any other name `local-model-…`: also a new public one that is not known yet, and some with a size of five digits or a date of six (`mixtral-8x7b-32768`, `deepseek-r1-250120`). A commit has its day only. What such a file still tells is [written down](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#what-a-shared-file-still-tells).
- In a ledger, the alias of a private model is made with a random text that stays in your data folder. A session that is in an old and in a new ledger still counts once: for that, its id stays a hash without a secret. If a log has no id, the hash is made from the name of its file or folder, and somebody who guesses that name can check it.
- `export-ledger --no-refresh` also passes on the ledgers that you imported, with the agent names and host tags in them.
- `build --out-dir`, `export-ledger --output` and the other commands no longer change the rights of a folder that was there before. If an older version closed a shared folder to others, open it again yourself.
- One time in a log that cannot be read no longer stops `export-ledger`. Its record keeps the tokens and gets the date 1970-01-01. So `--since` leaves it out, unless the start that you give is 1970-01-01 00:00 UTC or earlier (a date without a time counts in your time zone); `--no-refresh` always leaves it out. A warning gives the number and the tokens, or says that this could not be checked. A time before 1970 is readable: it gets the same date, but is not counted there.
- A build, `summary`, `bloat` and `quota` warn too: such tokens are in the totals, but under no day, so the list of days, every `--days` window, `quota`, `bloat` and `precheck-burn` lack them. Until now nothing said so.
- `export-ledger` now says on the error output what it could not read in the logs.
- A log in which TokenBlame recognises nothing at all is named, because its tokens are missing from the totals. Not every new format is noticed: for example not a Gemini chat or an OpenCode database with a new inner structure, and not a file that an older version already read as empty (`tokenblame build --full` reads it again).
- Text from logs can no longer send control characters to the terminal or into a page. A line end in a name and a few invisible marks still reach the terminal.
- A compressed Codex log is no longer called damaged when the `zstd` program ends a moment after its output.

Tokens, cost and commits of your own page do not change.

## 3.1.2 (2026-12-27)

Security update. Please update, above all if you unpack or copy repositories from other people into a folder that TokenBlame looks through.

**What could happen**

- TokenBlame asks Git about your local repositories. A repository folder that brings its own Git settings, for example from an unpacked archive or a shared folder, could make Git start a program of its author's choice while TokenBlame was reading it. An ordinary `git clone` does not bring such settings; with the commit hook, a specially made folder inside a clone was enough. TokenBlame now switches these settings off in its own Git calls. They still work in your own Git commands, so be careful with repository folders from people you do not know.
- If the output folder held a symbolic link or a hard link in place of one of TokenBlame's files, the file behind it could be overwritten. Now `build`, every command that builds first, `attribution-v3`, `export-ledger` (also for `--output`), `quota --save`, `precheck-burn` and `ack-burn-alert` stop before they write anything and name the link. The same holds for the files that SQLite keeps beside a database (`-wal`, `-shm`, `-journal`); commands that only read the database could overwrite a file through them too, and now stop. The commit hook writes nothing in such a case and stays silent.
- A folder given with `--gwl-dir` could hold an option for Git in place of a commit id, and Git then wrote a file. Now only full commit ids are taken from there.
- A specially made repository folder could keep a build from ever ending. Now TokenBlame gives up a repository in which Git does not answer, names it, and says that it was not measured in this build. Each such repository still costs up to about 35 seconds in every build, until you remove it or its cause. If Git waits only at single commits, the first two builds can take longer.
- `shareable-ir.json` could contain a model name from your Codex settings as it is written there. A file made with an older version stays as it is: make it again with `tokenblame build --shareable`, and look at what you have already shared. Only names with a slash or other special characters are replaced: a plain name of your own, such as `acme-private-model`, still stands in shareable files as it is written.

**What changes for you**

- TokenBlame no longer downloads anything into your repositories. In a partial clone (`git clone --filter=...`) the survival of lines is therefore missing until you have fetched the missing files yourself. Tokens, cost and commits stay the same.
- If your Git settings convert files for `git diff` (textconv) or show signatures in `git log`, some survival numbers were wrong and are now right. Run `tokenblame build --full` once to replace the stored ones.
- An output folder that is a symbolic link, or an output file that is a symbolic or hard link, is refused. A link from another place to the output folder still works, and so do log folders that you moved and linked back.
- A damaged `quota_calibration.json` gives a message in place of a Python error.

## 3.1.1

Update from 3.1.0 if you import ledger files: their totals per model were wrong and are now right. Update also if you use Python 3.13 on Windows: nothing could be written there.

**Ledger files (`export-ledger`, `--import-ledger`)**

- An imported file now gives the same totals per model as a direct run. Before, all models of a session were counted under one of them.
- `export-ledger --with-commits` also writes the full hashes of the linked commits. It is off by default, because the hash of a public commit leads to its repository.
- A session id is written as a hash, `sess-` and 12 characters. An id that already looks like that stays as it is, so a second export gives the same id.
- The file format is 1.1. Version 3.1.0 refuses such a file, so update both machines. Files of older versions still import.
- A session whose parts do not add up to its tokens or its cost, or lie outside its start and end, is refused.
- A damaged or false file can no longer blow up the page or put `Infinity` into the JSON: [limits](https://github.com/espressolee/tokenblame/blob/main/docs/ci-ledger.md#files-you-can-trust) for size, cost and dates. The export also recognises more kinds of keys, and an error message does not repeat what was given to `--since`.
- New page: [tokens used inside a CI job](https://github.com/espressolee/tokenblame/blob/main/docs/ci-ledger.md), with an example workflow.

**Windows (experimental)**

- Fixed: with Python 3.13, nothing could be written, because the program tried to open a folder.

**Also**

- `python bench/build_time.py` measures a first and a repeated build with made-up logs.
- The day view draws at most the last three years and says so when it leaves out older days.
- The start of the README says what the tool is for, and how it differs from `ccusage`.
