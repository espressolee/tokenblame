"""Post-commit revert detection and cached line-level survival analysis (HEAD & historical fixed-horizon)."""
from __future__ import annotations

from collections import Counter, defaultdict
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Iterable, Optional

from tokenblame.gitenv import FULL_OID, clean_git_env, run_git

# EXACT_TRANSCRIPT_OID: writer v3 harvest-side EXACT; EXACT_HOOK_OID now only via opt-in legacy receipt fallback.
CONFIRMED_CAUSALITY_TIERS = frozenset({"EXACT_TRANSCRIPT_OID", "EXACT_HOOK_OID", "GIT_SHA_META"})

# Keep the history walk consistent with the ref namespaces in the commit cache key.
HISTORY_REVISIONS = ("--branches", "--remotes", "--tags", "HEAD")


def _git_run(cmd: list[str], **kw: Any) -> "subprocess.CompletedProcess[Any]":
    """Run a read-only git child with every inherited `GIT_*` variable removed."""
    kw.setdefault("env", clean_git_env())
    try:
        return run_git(cmd, **kw)
    except (OSError, subprocess.SubprocessError):
        _failures[0] += 1
        raise


_failures = [0]


def git_failures() -> int:
    """How many git children of this module gave no answer (timeout, spawn error): what was computed around one of
    them is used for this build and not remembered."""
    return _failures[0]


def matured_counts(commit_records: list[dict[str, Any]], as_of_epoch: float,
                   horizons_days: tuple[int, ...] = (30, 60, 90)) -> list[int]:
    """Commits old enough for each horizon. With the ordered commit times this fixes the matured sets."""
    eps = [float(c.get("committer_epoch") or c.get("epoch_sec") or 0.0) for c in commit_records]
    return [sum(1 for e in eps if as_of_epoch - e >= h * 86400.0) for h in horizons_days]


REVERT_BODY_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})\b", re.IGNORECASE)
REVERT_SUBJ_RE = re.compile(r'^Revert\s+"(.+)"\s*$')
BLAME_HDR_RE = re.compile(r"^([0-9a-f]{40})\s+\d+\s+\d+(?:\s+\d+)?$")

_SKIP_SURVIVAL_EXTS = frozenset({
    ".lock", ".json", ".jsonl", ".html", ".md", ".svg", ".png",
    ".jpg", ".jpeg", ".gif", ".pdf", ".sqlite", ".db", ".csv", ".txt", ".map",
})


def _normalize_code_line(raw: str) -> str:
    return " ".join(raw.strip().split())


def _is_substantive_line(norm: str) -> bool:
    return len(norm) >= 10 and any(ch.isalnum() for ch in norm)


def _resolve_ref_oid(repo_root: str, ref: str = "HEAD") -> Optional[str]:
    """Resolve a branch/ref/OID once to its canonical 40-char commit OID."""
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0:
            oid = proc.stdout.strip()
            return oid if oid else None
    except Exception:
        pass
    return None


def _ls_tree_blobs(repo_root: str, snapshot_oid: str, rel_paths: list[str]) -> Optional[dict[str, int]]:
    """Inspect blob existence and byte size strictly inside `snapshot_oid` (zero working-tree reads)."""
    if not rel_paths:
        return {}
    try:
        proc = _git_run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "ls-tree",
                "-l",
                "-z",
                snapshot_oid,
                "--",
                *rel_paths,
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return None
    except Exception:
        return None

    sizes: dict[str, int] = {}
    for rec in proc.stdout.split("\x00"):
        if not rec or "\t" not in rec:
            continue
        meta, path = rec.split("\t", 1)
        parts = meta.split()
        if len(parts) >= 4 and parts[1] == "blob":
            try:
                sizes[path] = int(parts[3])
            except ValueError:
                continue
    return sizes


def _is_commit_ancestor(repo_root: str, oid: str, target_ref: str = "HEAD") -> bool:
    """Return True if `oid` is an ancestor of `target_ref` (not rewritten by squash/rebase)."""
    try:
        proc = _git_run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "merge-base",
                "--is-ancestor",
                oid,
                target_ref,
            ],
            capture_output=True,
            timeout=2,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return True


def _resolve_snapshot_at_epoch(
    repo_root: str,
    tip_oid: str,
    target_epoch: int,
    commit_oid: str,
) -> Optional[str]:
    """Select the exact historical commit OID on `tip_oid`'s history at or before `target_epoch`."""
    for extra in (["--first-parent"], []):
        try:
            proc = _git_run(
                [
                    "git",
                    "--no-optional-locks",
                    "-C",
                    repo_root,
                    "rev-list",
                    "-n",
                    "1",
                    *extra,
                    f"--before={int(target_epoch)}",
                    tip_oid,
                ],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0:
                snap = proc.stdout.strip()
                if snap:
                    # Guard against clock skew where selected snapshot predates the commit itself
                    if snap == commit_oid or _is_commit_ancestor(repo_root, commit_oid, snap):
                        return snap
                    # If commit was squashed/rebased (not ancestor of tip_oid), allow snap on tip_oid
                    if not _is_commit_ancestor(repo_root, commit_oid, tip_oid):
                        return snap
        except Exception:
            continue
    return None


def _extract_commit_added_lines(repo_root: str, oid: str, rel_p: str) -> list[str]:
    """Extract normalized added lines from `oid` for `rel_p` (used for squash-merge fallback)."""
    try:
        proc = _git_run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "show",
                "--no-ext-diff",
                "--no-textconv",
                "--format=",
                "--unified=0",
                oid,
                "--",
                rel_p,
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return []
    except Exception:
        return []

    added: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("+++ "):
            continue
        if line.startswith("+"):
            added.append(_normalize_code_line(line[1:]))
    return added


def scan_repo_reverts(
    repo_root: str,
    repo_commits: list[dict[str, Any]],
) -> dict[str, str]:
    """Return {reverted_full_oid: reverting_full_oid} read-only via `--no-optional-locks`."""
    if not repo_commits or not os.path.isdir(repo_root):
        return {}

    by_oid: dict[str, dict[str, Any]] = {}
    by_prefix: dict[str, str] = {}
    by_subject: dict[str, list[tuple[float, str]]] = defaultdict(list)

    for c in repo_commits:
        oid = c["oid"]
        by_oid[oid] = c
        for plen in (7, 8, 10, 12):
            by_prefix[oid[:plen]] = oid
        subj = str(c.get("subject") or "").strip()
        if subj:
            by_subject[subj].append((float(c.get("epoch_sec") or 0.0), oid))

    for lst in by_subject.values():
        lst.sort(key=lambda x: x[0])

    try:
        proc = _git_run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "log",
                *HISTORY_REVISIONS,
                "--grep=revert",
                "-i",
                "--format=%H\x1f%at\x1f%s\x1f%b\x1e",
                "-n",
                "500",
            ],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if proc.returncode != 0:
            return {}
    except Exception:
        return {}

    reverted_map: dict[str, str] = {}
    for raw_rec in proc.stdout.split("\x1e"):
        raw_rec = raw_rec.strip()
        if not raw_rec:
            continue
        parts = raw_rec.split("\x1f", 3)
        if len(parts) < 3:
            continue
        rev_oid = parts[0].strip()
        try:
            rev_ep = float(parts[1].strip())
        except ValueError:
            rev_ep = 0.0
        subj = parts[2].strip()
        body = parts[3] if len(parts) > 3 else ""

        matched_targets: list[str] = []
        for cand in REVERT_BODY_RE.findall(body):
            cand_l = cand.lower()
            full = (
                cand_l if cand_l in by_oid
                else by_prefix.get(cand_l[:12])
                or by_prefix.get(cand_l[:10])
                or by_prefix.get(cand_l[:8])
                or by_prefix.get(cand_l[:7])
            )
            if full and full != rev_oid:
                matched_targets.append(full)

        if not matched_targets:
            m_subj = REVERT_SUBJ_RE.match(subj)
            if m_subj:
                orig_subj = m_subj.group(1).strip()
                cands = [
                    oid for ep, oid in by_subject.get(orig_subj, [])
                    if oid != rev_oid and (rev_ep == 0.0 or (rev_ep - 30 * 86400.0) <= ep <= rev_ep)
                ]
                if cands:
                    matched_targets.append(cands[-1])

        for t_oid in matched_targets:
            reverted_map[t_oid] = rev_oid

    return reverted_map


_COVERAGE_INT_KEYS = (
    "eligible_commits", "selected_commits", "measured_commits",
    "changed_paths", "eligible_paths", "selected_paths", "measured_paths", "unobserved_paths",
    "fallback_commits",
    # Commit-level exclusion: selected commits not reachable from the measured snapshot and without a
    # squash/rebase line match. They have not reached the ref, so they leave the line denominator.
    "pending_unmerged_commits", "pending_unmerged_lines",
)
_EXCLUSION_KEYS = ("extension", "size", "cap")


def _empty_coverage() -> dict[str, Any]:
    """Coverage counters shared by the HEAD-instance and per-horizon cohort results."""
    cov: dict[str, Any] = {k: 0 for k in _COVERAGE_INT_KEYS}
    cov["excluded_paths"] = {k: 0 for k in _EXCLUSION_KEYS}
    return cov


def _merge_coverage(dst: dict[str, Any], src: dict[str, Any]) -> None:
    """Add `src` coverage counters into `dst` (missing keys in legacy dicts count as 0)."""
    for k in _COVERAGE_INT_KEYS:
        dst[k] = int(dst.get(k) or 0) + int(src.get(k) or 0)
    ex = dst.setdefault("excluded_paths", {k: 0 for k in _EXCLUSION_KEYS})
    for k in _EXCLUSION_KEYS:
        ex[k] = int(ex.get(k) or 0) + int((src.get("excluded_paths") or {}).get(k) or 0)


def measure_30d_line_survival(
    repo_root: str,
    candidate_oids: list[str],
    max_commits: int = 30,
    max_files: int = 18,
    snapshot_oid: str = "HEAD",
) -> dict[str, Any]:
    """Measure exact line survival at pinned `snapshot_oid` via pure Git objects + `git blame --porcelain`.

    Never inspects working-tree filesystem state; file presence and sizes come strictly from
    `git ls-tree -l <snapshot_oid>`.
    """
    empty: dict[str, Any] = {
        "snapshot_oid": None,
        "added_lines": 0,
        "surviving_lines": 0,
        "unobserved_lines": 0,
        "unobserved_files": [],
        "unobserved_commits": 0,
        "denominator_unknown": False,
        "per_oid": {},
        "squash_fallback_oids": [],
        "pending_unmerged_oids": [],
        **_empty_coverage(),
    }
    if not candidate_oids or not os.path.isdir(repo_root):
        return empty

    unique_oids = [o for o in dict.fromkeys(candidate_oids) if FULL_OID.fullmatch(o)]
    sampled_oids = unique_oids[:max_commits]
    oid_set = set(sampled_oids)
    empty["eligible_commits"] = len(unique_oids)
    empty["selected_commits"] = len(sampled_oids)

    resolved_snap = _resolve_ref_oid(repo_root, snapshot_oid)
    if not resolved_snap:
        empty["unobserved_commits"] = len(sampled_oids)
        empty["denominator_unknown"] = True
        return empty

    try:
        ns = _git_run(
            [
                "git",
                "--no-optional-locks",
                # print non-ASCII paths verbatim: under git's default (quotepath=true) a unicode path
                # comes back octal-escaped in quotes and its lines silently leave the denominator
                "-c",
                "core.quotepath=false",
                "-C",
                repo_root,
                "show",
                "--numstat",
                "--no-renames",
                "--format=COMMIT:%H",
                *sampled_oids,
            ],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if ns.returncode != 0:
            empty["snapshot_oid"] = resolved_snap
            empty["unobserved_commits"] = len(sampled_oids)
            empty["denominator_unknown"] = True
            return empty
    except Exception:
        empty["snapshot_oid"] = resolved_snap
        empty["unobserved_commits"] = len(sampled_oids)
        empty["denominator_unknown"] = True
        return empty

    # Map file -> {oid: added_lines}
    file_oid_added: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    ext_excluded: set[str] = set()
    cur_oid = ""
    for line in ns.stdout.splitlines():
        if line.startswith("COMMIT:"):
            cur_oid = line.split(":", 1)[1].strip()
            continue
        if not cur_oid or "\t" not in line:
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3 or parts[0] == "-":
            continue
        try:
            added_n = int(parts[0])
        except ValueError:
            continue
        if added_n <= 0:
            continue
        rel_path = parts[2].strip()
        if not rel_path:
            continue
        if Path(rel_path).suffix.lower() in _SKIP_SURVIVAL_EXTS:
            ext_excluded.add(rel_path)
            continue
        file_oid_added[rel_path][cur_oid] += added_n

    empty["excluded_paths"] = {"extension": len(ext_excluded), "size": 0, "cap": 0}
    # every path that gained lines in the sampled commits (before any exclusion)
    empty["changed_paths"] = len(file_oid_added) + len(ext_excluded)
    if not file_oid_added:
        empty["snapshot_oid"] = resolved_snap
        return empty

    # Inspect file presence & blob sizes strictly inside `resolved_snap` (zero working-tree mixing)
    blob_sizes = _ls_tree_blobs(repo_root, resolved_snap, list(file_oid_added.keys()))
    if blob_sizes is None:
        empty["snapshot_oid"] = resolved_snap
        empty["unobserved_lines"] = sum(sum(m.values()) for m in file_oid_added.values())
        empty["unobserved_files"] = sorted(file_oid_added.keys())
        empty["denominator_unknown"] = True
        return empty

    eligible_files: list[tuple[int, int, str, bool]] = []
    size_excluded = 0
    for rel_p, oid_counts in file_oid_added.items():
        if rel_p in blob_sizes:
            if blob_sizes[rel_p] > 262_144:
                size_excluded += 1
                continue
            eligible_files.append((len(oid_counts), sum(oid_counts.values()), rel_p, True))
        else:
            # Confirmed absent from Git tree at `resolved_snap` -> 0 surviving lines
            eligible_files.append((len(oid_counts), sum(oid_counts.values()), rel_p, False))

    eligible_files.sort(key=lambda x: (x[0], x[1]), reverse=True)
    selected = eligible_files[:max_files]
    empty["excluded_paths"]["size"] = size_excluded
    empty["excluded_paths"]["cap"] = max(0, len(eligible_files) - len(selected))

    per_oid: dict[str, dict[str, int]] = defaultdict(lambda: {"added": 0, "surviving": 0})
    ancestor_cache: dict[str, bool] = {}
    squash_fallback_oids: set[str] = set()
    unobserved_lines = 0
    unobserved_files: list[str] = []
    for _, _, rel_p, exists_at_snap in selected:
        oid_map = file_oid_added[rel_p]
        if not exists_at_snap:
            for oid, add_cnt in oid_map.items():
                per_oid[oid]["added"] += add_cnt
            continue

        try:
            bp = _git_run(
                [
                    "git",
                    "--no-optional-locks",
                    "-C",
                    repo_root,
                    "blame",
                    "--porcelain",
                    "--no-textconv",
                    # an empty value clears blame.ignoreRevsFile / blame.ignoreRevs from the user's config
                    "--ignore-revs-file=",
                    resolved_snap,
                    "--",
                    rel_p,
                ],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if bp.returncode != 0:
                unobserved_lines += sum(oid_map.values())
                unobserved_files.append(rel_p)
                continue
        except Exception:
            unobserved_lines += sum(oid_map.values())
            unobserved_files.append(rel_p)
            continue

        for oid, add_cnt in oid_map.items():
            per_oid[oid]["added"] += add_cnt

        file_surviving: dict[str, int] = defaultdict(int)
        unmatched_snap_lines: Counter[str] = Counter()
        cur_blame_oid = ""
        cur_matched_exact = False
        for bline in bp.stdout.splitlines():
            if len(bline) >= 44 and bline[40] == " ":
                m = BLAME_HDR_RE.match(bline)
                if m:
                    cur_blame_oid = m.group(1)
                    if cur_blame_oid in oid_set and cur_blame_oid in oid_map:
                        file_surviving[cur_blame_oid] += 1
                        cur_matched_exact = True
                    else:
                        cur_matched_exact = False
            elif bline.startswith("\t"):
                if not cur_matched_exact:
                    unmatched_snap_lines[_normalize_code_line(bline[1:])] += 1

        # Pass 2: Squash-Merge / Rebase line-fingerprint fallback for non-ancestor OIDs
        if unmatched_snap_lines:
            for oid, add_cnt in oid_map.items():
                if file_surviving.get(oid, 0) > 0:
                    continue
                if oid not in ancestor_cache:
                    ancestor_cache[oid] = _is_commit_ancestor(repo_root, oid, target_ref=resolved_snap)
                if ancestor_cache[oid]:
                    continue
                added_lines = _extract_commit_added_lines(repo_root, oid, rel_p)
                if not added_lines:
                    continue
                substantive = [l for l in added_lines if _is_substantive_line(l)]
                if substantive:
                    subst_hits = sum((Counter(substantive) & unmatched_snap_lines).values())
                    if subst_hits == 0:
                        continue
                matched = 0
                for norm in added_lines:
                    if unmatched_snap_lines[norm] > 0:
                        unmatched_snap_lines[norm] -= 1
                        matched += 1
                if matched > 0:
                    file_surviving[oid] += min(matched, add_cnt)
                    squash_fallback_oids.add(oid)

        for oid, s_cnt in file_surviving.items():
            per_oid[oid]["surviving"] += min(s_cnt, oid_map[oid])

    # PENDING_UNMERGED: a commit that is not an ancestor of the snapshot and has no squash/rebase line match is
    # not "0% surviving"; it has not (yet) reached the measured ref, so it leaves the denominator. A squash-merged
    # commit whose lines were all deleted later cannot be told apart here and is also kept out (not scored).
    pending_oids: list[str] = []
    pending_lines = 0
    for oid in list(per_oid.keys()):
        if per_oid[oid]["surviving"] > 0 or oid in squash_fallback_oids:
            continue
        if oid not in ancestor_cache:
            ancestor_cache[oid] = _is_commit_ancestor(repo_root, oid, target_ref=resolved_snap)
        if not ancestor_cache[oid]:
            pending_oids.append(oid)
            pending_lines += per_oid.pop(oid)["added"]

    tot_added = sum(v["added"] for v in per_oid.values())
    tot_surv = sum(v["surviving"] for v in per_oid.values())
    return {
        "eligible_commits": len(unique_oids),
        "selected_commits": len(sampled_oids),
        # a measured commit has >=1 observed added line in the sampled denominator
        "measured_commits": sum(1 for v in per_oid.values() if v["added"] > 0),
        "changed_paths": empty["changed_paths"],
        "eligible_paths": len(eligible_files),
        "selected_paths": len(selected),
        "measured_paths": len(selected) - len(unobserved_files),
        "unobserved_paths": len(unobserved_files),
        "excluded_paths": dict(empty["excluded_paths"]),
        "fallback_commits": len(squash_fallback_oids),
        "pending_unmerged_commits": len(pending_oids),
        "pending_unmerged_lines": pending_lines,
        "pending_unmerged_oids": sorted(pending_oids),
        "snapshot_oid": resolved_snap,
        "added_lines": tot_added,
        "surviving_lines": tot_surv,
        "unobserved_lines": unobserved_lines,
        "unobserved_files": unobserved_files,
        "unobserved_commits": 0,
        "denominator_unknown": False,
        "per_oid": dict(per_oid),
        "squash_fallback_oids": sorted(squash_fallback_oids),
    }


def _remember(memo: Any, repo_root: str, kind: str, key: str, ask: Callable[[], Any]) -> Any:
    hit = memo.get(repo_root, kind, key) if memo is not None else None
    if hit is None:
        before = git_failures()
        hit = ask()
        if memo is not None and hit is not None and git_failures() == before \
                and not (isinstance(hit, dict) and (hit["unobserved_lines"] or hit["unobserved_commits"])):
            memo.put(repo_root, kind, key, hit)
    return hit


def measure_cohort_line_survival(
    repo_root: str,
    commit_records: list[dict[str, Any]],
    as_of_epoch: float,
    horizons_days: tuple[int, ...] = (30, 60, 90),
    max_commits: int = 30,
    max_files: int = 18,
    ref: str = "HEAD",
    time_policy: str = "committer_epoch",
    memo: Any = None,
) -> dict[str, dict[str, Any]]:
    """Measure true historical fixed-horizon cohort line survival (`t+30/60/90d`) with `notYet` separation.

    For each matured commit `c` (where `as_of_epoch - commit_epoch >= H * 86400`), resolves the exact
    historical Git snapshot OID on `ref`'s pinned history at `commit_epoch + H * 86400` and evaluates
    file presence + `git blame --porcelain <snapshot_oid>` against that historical snapshot.
    `added_lines` denotes observed added lines whose files were blamable at `snapshot_oid`; failed
    reads are kept separate in `unobserved_lines` and `unobserved_commits`.

    `memo` (a `GitMemo`) remembers each snapshot's measurement: it depends on immutable commits only.
    """
    out: dict[str, dict[str, Any]] = {}
    tip_oid = _resolve_ref_oid(repo_root, ref) if os.path.isdir(repo_root) else None
    if not commit_records or not tip_oid or as_of_epoch <= 0:
        for h in horizons_days:
            out[f"t{h}d"] = {
                "horizon_days": h,
                "ref": ref,
                "tip_oid": tip_oid,
                "time_policy": time_policy,
                "matured_commits": 0,
                "not_yet_commits": 0,
                "added_lines": 0,
                "surviving_lines": 0,
                "unobserved_lines": 0,
                "unobserved_commits": 0,
                "snapshots_evaluated": [],
                "retention_pct": None,
                "per_oid": {},
                **_empty_coverage(),
                "fallback_used": False,
                "coverage_schema": "v2",
                "status": "UNMEASURED",
            }
        return out

    seen: dict[str, float] = {}
    for c in commit_records:
        oid = str(c.get("oid") or "")
        ep = float(c.get("committer_epoch") or c.get("epoch_sec") or 0.0)
        if FULL_OID.fullmatch(oid) and ep > 0 and oid not in seen:
            seen[oid] = ep

    at_tip = memo.kind(repo_root, "snapshot", tip_oid) if memo is not None else ""
    ordered = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)
    for h in horizons_days:
        min_age = float(h) * 86400.0
        matured_pairs = [(oid, ep) for oid, ep in ordered if (as_of_epoch - ep) >= min_age]
        not_yet_pairs = [(oid, ep) for oid, ep in ordered if (as_of_epoch - ep) < min_age]

        add_n = 0
        surv_n = 0
        unobs_lines = 0
        unobs_commits = 0
        by_snapshot: dict[str, list[str]] = defaultdict(list)
        per_oid_h: dict[str, dict[str, int]] = {}
        cov = _empty_coverage()
        cov["eligible_commits"] = len(matured_pairs)
        cov["selected_commits"] = len(matured_pairs[:max_commits])

        for oid, ep in matured_pairs[:max_commits]:
            target_ep = int(ep + min_age)
            snap_oid = _remember(memo, repo_root, at_tip, f"{target_ep} {oid}",
                                 lambda: _resolve_snapshot_at_epoch(repo_root, tip_oid, target_ep, oid))
            if not snap_oid:
                unobs_commits += 1
                continue
            by_snapshot[snap_oid].append(oid)

        for snap_oid, snap_oids in by_snapshot.items():
            res = _remember(memo, repo_root, "line_survival", f"{snap_oid} {max_files} {' '.join(snap_oids)}",
                            lambda: measure_30d_line_survival(repo_root, snap_oids, max_commits=len(snap_oids),
                                                              max_files=max_files, snapshot_oid=snap_oid))
            add_n += int(res.get("added_lines") or 0)
            surv_n += int(res.get("surviving_lines") or 0)
            unobs_lines += int(res.get("unobserved_lines") or 0)
            unobs_commits += int(res.get("unobserved_commits") or 0)
            for oid, oid_stats in (res.get("per_oid") or {}).items():
                cur = per_oid_h.setdefault(oid, {"added": 0, "surviving": 0})
                cur["added"] += int(oid_stats.get("added") or 0)
                cur["surviving"] += int(oid_stats.get("surviving") or 0)
            # path totals are path-snapshot observations (one per path per evaluated snapshot)
            for k in ("measured_commits", "changed_paths", "eligible_paths", "selected_paths", "measured_paths",
                      "unobserved_paths", "fallback_commits", "pending_unmerged_commits", "pending_unmerged_lines"):
                cov[k] += int(res.get(k) or 0)
            for k in _EXCLUSION_KEYS:
                cov["excluded_paths"][k] += int((res.get("excluded_paths") or {}).get(k) or 0)

        if add_n > 0:
            status = "MEASURED"
        elif cov["pending_unmerged_commits"]:
            status = "PENDING_UNMERGED"
        else:
            status = "UNMEASURED"
        out[f"t{h}d"] = {
            **cov,
            "status": status,
            "fallback_used": cov["fallback_commits"] > 0,
            "coverage_schema": "v2",
            "horizon_days": h,
            "ref": ref,
            "tip_oid": tip_oid,
            "time_policy": time_policy,
            "matured_commits": len(matured_pairs),
            "not_yet_commits": len(not_yet_pairs),
            "added_lines": add_n,
            "surviving_lines": surv_n,
            "unobserved_lines": unobs_lines,
            "unobserved_commits": unobs_commits,
            "snapshots_evaluated": sorted(by_snapshot.keys())[:10],
            "retention_pct": round(100.0 * surv_n / add_n, 2) if add_n > 0 else None,
            "per_oid": per_oid_h,
        }
    return out


def compute_surviving_efficiency(
    sessions: Iterable[Any],
    commits_by_oid: dict[str, dict[str, Any]],
    per_oid_survival: dict[str, dict[str, int]],
    *,
    as_of_epoch: float,
    min_age_days: int = 30,
    min_confirmed_commits: int = 5,
    min_confirmed_sessions: int = 3,
    min_surviving_lines: int = 100,
) -> dict[str, Any]:
    """Compute per-model cost per 100 surviving lines at >= min_age_days using confirmed links ONLY.

    Includes EXACT_TRANSCRIPT_OID, EXACT_HOOK_OID and GIT_SHA_META. TIME_WINDOW_HEURISTIC and unconfirmed
    matches are excluded. Immature (< min_age_days) confirmed commits are reported separately under
    `immature_window` with status IMMATURE_WINDOW. Models with < min_confirmed_commits or
    < min_confirmed_sessions or < min_surviving_lines get INSUFFICIENT_SAMPLE and no unit cost.
    """
    if min_surviving_lines < 1 or min_confirmed_commits < 1 or min_confirmed_sessions < 1:
        raise ValueError("min_surviving_lines, min_confirmed_commits and min_confirmed_sessions must be >= 1")
    min_age_sec = float(min_age_days) * 86400.0
    mature_by_model: dict[str, dict[str, Any]] = {}
    imm_by_model: dict[str, dict[str, Any]] = {}

    for s in sessions or ():
        if isinstance(s, dict):
            status = s.get("status")
            fidelity = s.get("bucket_fidelity")
            tier = s.get("causality_tier")
            model = str(s.get("model") or "")
            provider = str(s.get("provider") or "")
            linked_oids = list(s.get("linked_oids") or [])
            scost = s.get("api_equiv_cost_usd")
        else:
            status = s.status
            fidelity = s.bucket_fidelity
            tier = s.causality_tier
            model = str(s.model or "")
            provider = str(s.provider or "")
            linked_oids = list(s.linked_oids or [])
            # Same precedence as to_dict()/store/quota: an imported row's recorded cost wins over this host's card.
            scost = s.session_cost_usd()

        if status != "MEASURED" or fidelity != "4_bucket":
            continue
        if tier not in CONFIRMED_CAUSALITY_TIERS or not linked_oids or not model:
            continue

        mature_measured: list[str] = []
        immature: list[str] = []
        for oid in linked_oids:
            c = commits_by_oid.get(oid)
            c_ep = float((c or {}).get("committer_epoch") or (c or {}).get("epoch_sec") or 0.0)
            if c_ep <= 0.0:
                continue
            if (as_of_epoch - c_ep) >= min_age_sec:
                if oid in per_oid_survival:
                    mature_measured.append(oid)
            else:
                immature.append(oid)

        if immature:
            im = imm_by_model.setdefault(model, {"oids": set(), "sessions": 0})
            im["oids"].update(immature)
            im["sessions"] += 1

        if mature_measured:
            mm = mature_by_model.setdefault(
                model,
                {
                    "model": model,
                    "provider_counts": Counter(),
                    "confirmed_oids": set(),
                    "confirmed_session_ids": set(),
                    "confirmed_cost_usd": 0.0,
                    "has_cost": False,
                    "unpriced_sessions": 0,
                },
            )
            mm["provider_counts"][provider] += 1
            mm["confirmed_oids"].update(mature_measured)
            sid = s.get("session_id") if isinstance(s, dict) else s.session_id
            mm["confirmed_session_ids"].add(sid or object())
            if scost is not None:
                alloc = float(scost) * (len(mature_measured) / float(len(linked_oids)))
                mm["confirmed_cost_usd"] += alloc
                mm["has_cost"] = True
            else:
                mm["unpriced_sessions"] += 1

    model_rows: list[dict[str, Any]] = []
    for model, mm in mature_by_model.items():
        oids = mm["confirmed_oids"]
        confirmed_commits = len(oids)
        lines_added = sum(int(per_oid_survival[o].get("added") or 0) for o in oids)
        lines_surv = sum(int(per_oid_survival[o].get("surviving") or 0) for o in oids)
        surv_rate = round(lines_surv / float(lines_added), 4) if lines_added > 0 else None
        confirmed_cost = round(mm["confirmed_cost_usd"], 4) if mm["has_cost"] else None

        confirmed_sessions = len(mm["confirmed_session_ids"])
        if (confirmed_commits < min_confirmed_commits or confirmed_sessions < min_confirmed_sessions
                or lines_surv < min_surviving_lines):
            row_status = "INSUFFICIENT_SAMPLE"
            usd_per_100: Optional[float] = None
        elif confirmed_cost is None:
            row_status = "UNPRICED"
            usd_per_100 = None
        elif mm["unpriced_sessions"]:
            # Some confirmed sessions have no price: the subtotal is a lower bound, not a measured total.
            row_status = "PARTIALLY_PRICED"
            usd_per_100 = None
        else:
            row_status = "MEASURED"
            usd_per_100 = round((confirmed_cost / float(lines_surv)) * 100.0, 4)

        dom_provider = mm["provider_counts"].most_common(1)[0][0] if mm["provider_counts"] else "unknown"
        imm_info = imm_by_model.get(model)
        model_rows.append({
            "model": model,
            "provider": dom_provider,
            "status": row_status,
            "confirmed_commits": confirmed_commits,
            "confirmed_sessions": confirmed_sessions,
            "confirmed_cost_usd": confirmed_cost,
            "lines_added": lines_added,
            "lines_surviving_30d": lines_surv,
            "survival_rate": surv_rate,
            "usd_per_100_surviving_lines": usd_per_100,
            "immature_commits": len(imm_info["oids"]) if imm_info else 0,
            "immature_sessions": imm_info["sessions"] if imm_info else 0,
        })

    model_rows.sort(
        key=lambda r: (
            0 if r["status"] == "MEASURED" else 1,
            r["usd_per_100_surviving_lines"] if r["usd_per_100_surviving_lines"] is not None else float("inf"),
            -int(r["lines_surviving_30d"]),
            r["model"],
        )
    )

    imm_models = {
        m: {
            "model": m,
            "status": "IMMATURE_WINDOW",
            "commits": len(v["oids"]),
            "sessions": v["sessions"],
        }
        for m, v in sorted(imm_by_model.items())
    }
    all_imm_oids = {o for v in imm_by_model.values() for o in v["oids"]}

    return {
        "schema": "tokenblame-surviving-efficiency/1.0",
        "min_age_days": min_age_days,
        "min_confirmed_commits": min_confirmed_commits,
        "min_confirmed_sessions": min_confirmed_sessions,
        "min_surviving_lines": min_surviving_lines,
        "allowed_causality_tiers": sorted(CONFIRMED_CAUSALITY_TIERS),
        "models": model_rows,
        "by_model": {r["model"]: r for r in model_rows},
        "immature_window": {
            "status": "IMMATURE_WINDOW",
            "min_age_days": min_age_days,
            "commits": len(all_imm_oids),
            "sessions": sum(v["sessions"] for v in imm_by_model.values()),
            "by_model": imm_models,
        },
    }
