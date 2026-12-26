# Changelog

Older versions: [releases on GitHub](https://github.com/espressolee/tokenblame/releases).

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
