# Commit attribution v3 (writer v3, #330)

EXACT commit-to-session links come only from the agent transcripts, read-only. The git hook ledger
(`commit_provenance.jsonl`) is a hint: it adds repositories to discovery and feeds diagnostics, and never
grants EXACT on its own.

## How a commit becomes EXACT

The harvester records `CommitEvidence` for each paired shell call whose command commits
(`git commit|merge|cherry-pick|rebase|am`, including `cd …&&`, `git -C`, and heredocs). For Claude Code,
Claude's native `toolUseResult.gitOperation.commit` also counts. The output must show the commit: either
`[branch <hex>] msg` or a full 40-hex OID.

Failed calls still produce evidence, marked `contest`, but this evidence can never be credited. A call
counts as failed when any of these holds:

- `is_error` is set;
- `toolUseResult` is not a dict;
- the call was `interrupted` or hit `timedOutAfterMs`;
- the exit code is non-zero or missing;
- the output contains `Script error`;
- the output contains git failure text.

A torn or truncated transcript line that still carries a commit token is also marked `contest`.

The joiner credits commit `C` in repo `R` to session `S` as `EXACT_TRANSCRIPT_OID` only when all six
gates pass:

1. `R`, its git dir, its common dir and the evidence cwd are all outside the fixed temp roots, compared
   case-folded: `/tmp/`, `/private/tmp/`, `/var/tmp/`, `/private/var/tmp/`, `/var/folders/`,
   `/private/var/folders/`.
2. The evidence is `ok`, not `contest`.
3. The OID resolves to exactly one commit in `R`. A full OID must equal the commit's OID. An abbreviated
   OID is checked against the discovered commits of `R` and against `git cat-file --batch-check`, which
   covers git's whole object database.
4. The evidence cwd (or the session cwd) resolves to `R` or to a linked worktree of `R`. A container
   prefix that names a different repository is rejected.
5. The committer epoch lies within the session lifetime, ±15 s. When the call's timestamps are known,
   it must also lie within the call/result window, ±15 s.
6. Exactly one session id claims `C`, counting `contest` claims. Any second claimant vetoes everyone.

Codex `.jsonl.zst` rollouts are streamed. Python 3.14 uses `compression.zstd`. Older interpreters use
`zstandard` if it is installed, or `zstd -dc` if not; no new dependency is added. Lines are split only on
`\n`.

## Legacy receipts (opt-in)

```sh
tokenblame build --legacy-receipt-fallback --legacy-cutover 2026-12-13T00:00:00+08:00
```

This keeps hook receipts that meet all of the following:

- recorded before the cutover;
- outside the temp roots;
- the OID was proven from stdout;
- no transcript evidence contests the commit.

Those receipts are credited as `EXACT_HOOK_OID`, counted separately as
`commit_stage_counts.LEGACY_HOOK_EXACT` and as `transcript_attribution_diagnostics.legacy.legacy_hook_exact`.
The cutover has no default and must be given explicitly.

## Read-only evaluation entry point (U4)

```sh
tokenblame attribution-v3 --out-dir <scratch-dir> [--provenance-file <ledger.jsonl>] \
    [--legacy-receipt-fallback --legacy-cutover <ISO>] [--scan-root <dir>] [--json]
```

The command does the following:

- harvests the local transcripts;
- discovers local git repos;
- runs the resolver, without survival work.

It refuses the default data directory. It writes only these files into `--out-dir`:

- `harvest_cache.v3.0.sqlite`;
- `exact_v3.jsonl`, one row per EXACT commit: `commit_oid`, `tier`, `session_id`, `provider`,
  `repo_root`, `committer_epoch`, `evidence_kinds`;
- `attribution_v3_diagnostics.json`.

The diagnostics file holds counts only:

- sessions by provider;
- evidence by status, kind and provider;
- per-gate outcomes;
- hint and legacy counts;
- the conservation checks.

A labelled precision/recall evaluation compares `exact_v3.jsonl` against independently built labels.
