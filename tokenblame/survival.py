"""Post-commit revert detection and cached 30-day line-level survival analysis."""
from __future__ import annotations

from collections import Counter, defaultdict
import os
from pathlib import Path
import re
import subprocess
from typing import Any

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


def _is_commit_ancestor(repo_root: str, oid: str) -> bool:
    """Return True if `oid` is an ancestor of HEAD (not rewritten by squash/rebase)."""
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "merge-base",
                "--is-ancestor",
                oid,
                "HEAD",
            ],
            capture_output=True,
            timeout=2,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        return True


def _extract_commit_added_lines(repo_root: str, oid: str, rel_p: str) -> list[str]:
    """Extract normalized added lines from `oid` for `rel_p` (used for squash-merge fallback)."""
    try:
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "show",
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
        proc = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                repo_root,
                "log",
                "--all",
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


def measure_30d_line_survival(
    repo_root: str,
    candidate_oids: list[str],
    max_commits: int = 30,
    max_files: int = 18,
) -> dict[str, Any]:
    """Measure exact HEAD line survival via single-pass per-file `git blame --porcelain`."""
    if not candidate_oids or not os.path.isdir(repo_root):
        return {"added_lines": 0, "surviving_lines": 0, "per_oid": {}}

    sampled_oids = list(dict.fromkeys(candidate_oids))[:max_commits]
    oid_set = set(sampled_oids)

    try:
        ns = subprocess.run(
            [
                "git",
                "--no-optional-locks",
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
            return {"added_lines": 0, "surviving_lines": 0, "per_oid": {}}
    except Exception:
        return {"added_lines": 0, "surviving_lines": 0, "per_oid": {}}

    # Map file -> {oid: added_lines}
    file_oid_added: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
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
        if not rel_path or Path(rel_path).suffix.lower() in _SKIP_SURVIVAL_EXTS:
            continue
        file_oid_added[rel_path][cur_oid] += added_n

    if not file_oid_added:
        return {"added_lines": 0, "surviving_lines": 0, "per_oid": {}}

    # Prioritize files touched by the most sampled commits; exclude oversized >256KB files
    repo_p = Path(repo_root)
    eligible_files: list[tuple[int, int, str, bool]] = []
    for rel_p, oid_counts in file_oid_added.items():
        fp = repo_p / rel_p
        if fp.is_file():
            try:
                sz = fp.stat().st_size
            except OSError:
                continue
            if sz > 262_144:
                continue
            eligible_files.append((len(oid_counts), sum(oid_counts.values()), rel_p, True))
        elif not fp.exists():
            # Deleted file at HEAD -> 0 surviving lines, 0ms cost!
            eligible_files.append((len(oid_counts), sum(oid_counts.values()), rel_p, False))

    eligible_files.sort(key=lambda x: (x[0], x[1]), reverse=True)
    selected = eligible_files[:max_files]

    per_oid: dict[str, dict[str, int]] = defaultdict(lambda: {"added": 0, "surviving": 0})
    ancestor_cache: dict[str, bool] = {}
    squash_fallback_oids: set[str] = set()
    unobserved_lines = 0
    unobserved_files: list[str] = []
    for _, _, rel_p, exists_now in selected:
        oid_map = file_oid_added[rel_p]
        if not exists_now:
            # Confirmed deleted at HEAD -> 0 surviving lines
            for oid, add_cnt in oid_map.items():
                per_oid[oid]["added"] += add_cnt
            continue

        try:
            bp = subprocess.run(
                [
                    "git",
                    "--no-optional-locks",
                    "-C",
                    repo_root,
                    "blame",
                    "--porcelain",
                    "HEAD",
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
        unmatched_head_lines: Counter[str] = Counter()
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
                    unmatched_head_lines[_normalize_code_line(bline[1:])] += 1

        # Pass 2 (v2.1): Squash-Merge / Rebase line-fingerprint fallback for non-ancestor OIDs
        if unmatched_head_lines:
            for oid, add_cnt in oid_map.items():
                if file_surviving.get(oid, 0) > 0:
                    continue
                if oid not in ancestor_cache:
                    ancestor_cache[oid] = _is_commit_ancestor(repo_root, oid)
                if ancestor_cache[oid]:
                    continue
                added_lines = _extract_commit_added_lines(repo_root, oid, rel_p)
                if not added_lines:
                    continue
                substantive = [l for l in added_lines if _is_substantive_line(l)]
                if substantive:
                    subst_hits = sum((Counter(substantive) & unmatched_head_lines).values())
                    if subst_hits == 0:
                        continue
                matched = 0
                for norm in added_lines:
                    if unmatched_head_lines[norm] > 0:
                        unmatched_head_lines[norm] -= 1
                        matched += 1
                if matched > 0:
                    file_surviving[oid] += min(matched, add_cnt)
                    squash_fallback_oids.add(oid)

        for oid, s_cnt in file_surviving.items():
            per_oid[oid]["surviving"] += min(s_cnt, oid_map[oid])

    tot_added = sum(v["added"] for v in per_oid.values())
    tot_surv = sum(v["surviving"] for v in per_oid.values())
    return {
        "added_lines": tot_added,
        "surviving_lines": tot_surv,
        "unobserved_lines": unobserved_lines,
        "unobserved_files": unobserved_files,
        "per_oid": dict(per_oid),
        "squash_fallback_oids": sorted(squash_fallback_oids),
    }


def measure_cohort_line_survival(
    repo_root: str,
    commit_records: list[dict[str, Any]],
    as_of_epoch: float,
    horizons_days: tuple[int, ...] = (30, 60, 90),
    max_commits: int = 30,
    max_files: int = 18,
) -> dict[str, dict[str, Any]]:
    """Measure fixed-horizon matured cohort HEAD line retention (`t+30/60/90d`) with explicit `notYet` separation."""
    out: dict[str, dict[str, Any]] = {}
    if not commit_records or not os.path.isdir(repo_root) or as_of_epoch <= 0:
        for h in horizons_days:
            out[f"t{h}d"] = {
                "horizon_days": h,
                "matured_commits": 0,
                "not_yet_commits": 0,
                "added_lines": 0,
                "surviving_lines": 0,
                "unobserved_lines": 0,
                "retention_pct": None,
            }
        return out

    seen: dict[str, float] = {}
    for c in commit_records:
        oid = str(c.get("oid") or "")
        ep = float(c.get("epoch_sec") or 0.0)
        if oid and ep > 0 and oid not in seen:
            seen[oid] = ep

    # Evaluate matured commits once per unique matured set (most recent matured first)
    ordered = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)
    for h in horizons_days:
        min_age = float(h) * 86400.0
        matured = [oid for oid, ep in ordered if (as_of_epoch - ep) >= min_age]
        not_yet = [oid for oid, ep in ordered if (as_of_epoch - ep) < min_age]
        if matured:
            res = measure_30d_line_survival(
                repo_root, matured, max_commits=max_commits, max_files=max_files
            )
            add_n = int(res.get("added_lines") or 0)
            surv_n = int(res.get("surviving_lines") or 0)
            unobs_n = int(res.get("unobserved_lines") or 0)
        else:
            add_n = surv_n = unobs_n = 0
        out[f"t{h}d"] = {
            "horizon_days": h,
            "matured_commits": len(matured),
            "not_yet_commits": len(not_yet),
            "added_lines": add_n,
            "surviving_lines": surv_n,
            "unobserved_lines": unobs_n,
            "retention_pct": round(100.0 * surv_n / add_n, 2) if add_n > 0 else None,
        }
    return out
