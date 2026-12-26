# Changelog

Older versions: [releases on GitHub](https://github.com/espressolee/tokenblame/releases).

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
