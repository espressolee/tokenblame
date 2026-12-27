# TokenBlame roadmap

What the tool does today, what comes next, and what it will not do.

## Done (3.2.0)

- Counts tokens per session, model and day from the logs of ten agents: Claude Code, Codex CLI, Gemini CLI, Antigravity, OpenCode, GitHub Copilot CLI, Kilo CLI, Qwen Code, Goose and Cline.
- Counts the advisor calls of Claude Code, and shows apart from the totals what only Claude Code's own sum holds.
- Reads only what changed since the last run, with the same result as a full read.
- Keeps sessions of Claude Code, Codex CLI, Gemini CLI and Antigravity whose logs were deleted, also from the stores of older versions, as long as the log folder itself exists, and counts a moved log once.
- Links sessions to Git commits and names the kind of evidence for each link.
- Shows how many sampled lines are still there after 30, 60 and 90 days, and how much of the history was measured.
- Estimates cost at API rates, with one-hour and five-minute cache writes of Claude at their own rates; a model without a known price gets no cost instead of zero.
- Says so when a log format changed and a number may be too low, and goes on when a line or a file of a log cannot be used.
- Merges the numbers of several machines through a file without prompts or paths, also those of [an agent in a CI job](https://github.com/espressolee/tokenblame/blob/main/docs/ci-ledger.md), per model and per commit.
- Writes a second page for sharing, without paths, repository names, session ids or commit subjects.
- Understands Windows paths in logs, for a run in a Linux container (experimental).

## Next

- Try the readers for Kilo CLI, Qwen Code, Goose and Cline on real logs; so far they rest on public sources and made-up logs.
- Check the survival numbers against small repositories where the right answer is known.
- Try the export and import of a CI job in a real GitHub run; so far it is tested with made-up logs.
- Windows without Docker: make every test pass there.
- Better support where users ask for it: [open an issue](https://github.com/espressolee/tokenblame/issues).

## Not planned, and not claimed

- No upload of your data, and no service. Everything stays on your computer.
- No splitting of tokens per commit. A session is linked to commits as a whole.
- Spend, commits and surviving lines do not show productivity or correctness.
- A link that is only a guess from the time is never called a proof.

The known limits are in [docs/advanced.md](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md#known-limits).
