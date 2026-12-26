# Tokens used inside a CI job

When an agent works in a CI job, its logs are deleted together with the runner. The job can write its token counts to a small file first, and you add that file to your own numbers at home.

This is useful if agents run in your CI and you want their tokens in the same totals as those of your computer. If agents run only on your computer, you do not need it.

It needs version 3.1.1 or later, in the job and at home. The export of 3.1.0 counts all models of a session under one of them, writes no commits and contains the session ids.

## Steps

1. Let the job export as its last step, after the agent and under the same user: [examples/ci-ledger.yml](https://github.com/espressolee/tokenblame/blob/main/docs/examples/ci-ledger.yml) is a workflow for GitHub Actions.

   ```bash
   tokenblame export-ledger --host-tag ci --with-commits --output tokens.jsonl
   ```

2. Download the file of each run and keep all of them in one folder:

   ```bash
   gh run download <run-id> --dir ci-ledgers
   ```

3. Build at home with all of the files:

   ```bash
   find ci-ledgers -name '*.jsonl' -exec cat {} + > ci-all.jsonl
   tokenblame build --import-ledger ci-all.jsonl
   ```

TokenBlame does not store the imported rows: a later `build` without `--import-ledger` shows your own computer only. The same file given twice counts once, and different jobs add up.

## What the file contains

One line per session: the agent, a hash in place of the session id, the label from `--host-tag`, start and end time, and for each model the number of requests, the tokens and the estimated cost. With `--with-commits` also the full hashes of the commits the session is linked to, and the kind of evidence for the link.

It does not contain prompts, answers, commands, paths, file names, branch names, commit subjects, or the name of the repository. The hash of a commit in a public repository can be looked up, though, and leads to that repository. Leave `--with-commits` out if that matters; the tokens stay the same. In a public repository, others can download the file of a run too.

The label from `--host-tag` is written into the file as given, so do not use a repository name.

## Files you can trust

Do not run this job for pull requests of strangers, with `pull_request` or with `pull_request_target`, and do not start it by hand on such a branch. Their code runs in the job and can write any numbers into the file.

An imported file is only read as data; nothing in it is run. But a false file can add sessions, tokens and costs that never existed, link them to commits, and take the place of one of your own sessions if it has the same id and more tokens. A `build` without that file shows your own numbers again.

A file is refused as a whole in these cases. The message names the file and, unless the file is too large, the line:

- it is larger than 64 MiB. A session takes about 350 bytes, and about 1,000 with three models, so this is more than 60,000 sessions; split a larger file and give `--import-ledger` several times.
- a session or a part of one costs more than 1,000,000,000 dollars, starts before 1970, or ends more than a day after the clock of your computer. No real session does. The year 1970 itself is allowed, because the export writes it for a log without any time.
- the parts of a session do not add up to it, or lie outside its start and end.
- a line is not valid UTF-8 or not a complete ledger row in JSON.

`--import-ledger` follows a symbolic link, as you name the file yourself. `export-ledger --output` does not write through one.

The day view of the page draws the last 1,098 days up to the newest one and says so when older days are left out. The totals always include them.

## Limits

- The agent must write its logs in the home folder of the user that runs the export. An agent in a container of its own, or with another `HOME`, leaves nothing to count, and the file is then empty.
- The job links commits with what its checkout shows. A commit made after the export is missing. A link that is only a guess from the time can differ from what you would get at home.
- At home, an imported session has its commits but no repository name.
- A session is linked to its commits as a whole; its tokens are not split between them.
- The example has been tried with made-up logs on one computer, not yet on GitHub.
