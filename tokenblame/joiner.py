"""3-Way Attribution Joiner: Full Local Git Repos + Token Archive + Outcome Ledger."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
import contextlib
from dataclasses import dataclass
import datetime as dt
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any, Callable, Optional

from tokenblame.config import (
    WORKSPACE_LANE,
    lane_labels,
    matches_path_pattern,
    outside_path_map,
    path_flavour,
    path_key,
    path_within,
    pure_path,
    control_plane_paths,
    protective_paths,
    protective_tokens,
    result_roots,
    REPO_TYPES,
    DEFAULT_LOCAL_BOT_AUTHORS as _DEFAULT_BOTS,
    author_allow as _config_author_allow,
    _author_allow_opt_out as _config_author_allow_opt_out,
    author_filter_warning as _config_author_filter_warning,
    resolve_author_allow as _config_resolve_author_allow,
    bot_authors as _config_bot_authors,
    repo_type_overrides as _config_repo_type_overrides,
)
from tokenblame.config import report_command as _config_report_command
from tokenblame.config import scan_roots as _config_scan_roots
from tokenblame.fsutil import sqlite_uri
from tokenblame.gitenv import DIFF_ALGORITHM, FULL_OID, clean_git_env, given_up, run_git
from tokenblame import gitmemo, log_format
from tokenblame.gitmemo import GitMemo
from tokenblame.harvesters import IncrementalCache
from tokenblame.patch_match import compute_commit_patch_id, match_rewritten_receipts
from tokenblame.prescribe import infer_cross_cwd_repos
from tokenblame.observations import model_pair, record_review_rounds
from tokenblame.provenance import resolve_main_from_git_file as _resolve_main_from_git_file
from tokenblame.schema import (
    CommitEvidence,
    ESTIMATED_PRICING_SOURCE,
    SCHEMA_VERSION,
    USER_PRICING_SOURCE,
    SessionRecord,
    TokenBuckets,
    is_placeholder_model,
    resolve_local_tz,
    zone_key,
    unknown_model_for,
)
from tokenblame.bloat import analyze_bloat
from tokenblame.survival import (
    HISTORY_REVISIONS,
    REVERT_SUBJ_RE,
    _empty_coverage,
    _merge_coverage,
    compute_surviving_efficiency,
    measure_30d_line_survival,
    git_failures,
    matured_counts,
    measure_cohort_line_survival,
    scan_repo_reverts,
)
from tokenblame.telemetry import telemetry_tiers

SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def _git_run(cmd: list[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
    """Run a read-only git child with every inherited `GIT_*` variable removed."""
    kw.setdefault("env", clean_git_env())
    return run_git(cmd, **kw)

# Evidence stage -> attribution name. Only an exact hook receipt (or a same-day episode record)
# is "VERIFIED_OUTCOME"; SHA-in-transcript and time-window links keep their own names so a
# heuristic join is never reported as verified.
TIER_ATTRIBUTION = {
    "EXACT_TRANSCRIPT_OID": "VERIFIED_OUTCOME",
    "EXACT_HOOK_OID": "VERIFIED_OUTCOME",
    "PATCH_ID_HOOK": "PATCH_ID_OUTCOME",
    "EPISODE_DAY_MATCH": "VERIFIED_OUTCOME",
    "GIT_SHA_META": "SHA_META_OUTCOME",
    "TIME_WINDOW_HEURISTIC": "WINDOW_OUTCOME",
    # A deliverable file the session wrote (or named as its report) under a configured results root.
    # It is evidence of non-commit work, not an exact receipt, so it keeps its own name.
    "RESULT_FILE": "RESULT_FILE_OUTCOME",
}


def attribution_for_tier(tier: str) -> str:
    """Attribution name for a causality tier; an unknown tier gets the weakest linked stage."""
    return TIER_ATTRIBUTION.get(tier, "WINDOW_OUTCOME")


def _to_seoul_day_epoch(ts: str) -> tuple[str, float]:
    if not ts:
        return ("unknown", 0.0)
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return (d.astimezone(resolve_local_tz()).strftime("%Y-%m-%d"), d.timestamp())
    except Exception:
        return ("unknown", 0.0)


def session_start_epoch(s: Any) -> float:
    """rc5 (D-C): the start of a (model, day) record for the SHA_META base check: its first request
    (`first_request_ts`), falling back to `timestamp` (the last request) when the first is unknown. Both go through
    the same parser, so a Z-suffixed, offset or naive (UTC) form compares on one clock. 0.0 = unknown."""
    first = getattr(s, "first_request_ts", "") or ""
    ep = _to_seoul_day_epoch(first)[1] if first else 0.0
    return ep or (_to_seoul_day_epoch(getattr(s, "timestamp", "") or "")[1] or 0.0)


def _config_file_name(var: str) -> Optional[str]:
    """A bare file name (no directory part) from env var `var`, or None."""
    raw = os.environ.get(var, "").strip()
    if not raw or raw != os.path.basename(raw) or raw in (".", ".."):
        return None
    return raw


def load_workspace_context(workspace_dir: Optional[Path]) -> dict[str, Any]:
    """Read optional workspace-manager worktree history and task metadata (read-only).

    Off unless `TOKENBLAME_WORKTREE_HISTORY_FILE` / `TOKENBLAME_TASK_DB_FILE` name a file in
    the workspace directory.
    """
    ctx: dict[str, Any] = {"worktree_paths": [], "task_count": 0, "task_ids": []}
    if not workspace_dir or not workspace_dir.exists():
        return ctx
    wt_name = _config_file_name("TOKENBLAME_WORKTREE_HISTORY_FILE")
    wt_file = workspace_dir / wt_name if wt_name else None
    if wt_file is not None and wt_file.exists():
        try:
            d = json.loads(wt_file.read_text(encoding="utf-8"))
            for item in d.get("worktrees", []):
                if isinstance(item, list) and item and "::" in item[0]:
                    _, wpath = item[0].split("::", 1)
                    if wpath:
                        ctx["worktree_paths"].append(wpath.rstrip("/"))
        except Exception:
            pass
    db_name = _config_file_name("TOKENBLAME_TASK_DB_FILE")
    bw_db = workspace_dir / db_name if db_name else None
    if bw_db is not None and bw_db.exists():
        try:
            with contextlib.closing(sqlite3.connect(sqlite_uri(bw_db, "mode=ro"), uri=True)) as conn:
                rows = conn.execute("SELECT task_id FROM bot_work").fetchall()
            ctx["task_count"] = len(rows)
            ctx["task_ids"] = [r[0] for r in rows if r[0]]
        except sqlite3.Error:
            pass
    return ctx


def load_wb_handoffs(wb_root: Optional[Path]) -> list[dict[str, Any]]:
    """Read optional `<root>/board/handoff/*.jsonl` handoff records read-only."""
    if not wb_root:
        return []
    hdir = wb_root / "board" / "handoff"
    if not hdir.exists():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(hdir.glob("*.jsonl")):
        line_name = p.stem
        try:
            with p.open("r", encoding="utf-8", errors="replace") as f:
                by_id: dict[str, dict[str, Any]] = {}
                for raw in f:
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        ev = json.loads(raw)
                    except ValueError:
                        continue
                    iid = ev.get("id") or ev.get("item")
                    if not iid:
                        continue
                    rec = by_id.setdefault(iid, {
                        "id": f"wb:{line_name}:{iid}",
                        "line": line_name,
                        "handoff_item": iid,
                        "ts": ev.get("ts") or ev.get("created_at") or "",
                        "title": ev.get("title") or "",
                        "status": ev.get("status") or ev.get("event") or "open",
                        "shas": set(),
                    })
                    if ev.get("ts"):
                        rec["ts"] = ev["ts"]
                    if ev.get("title") and not rec["title"]:
                        rec["title"] = ev["title"]
                    if ev.get("event") in ("done", "cancel", "blocked"):
                        rec["status"] = ev["event"]
                    rec["shas"].update(SHA_RE.findall(raw))
                for rec in by_id.values():
                    day, ep_sec = _to_seoul_day_epoch(rec["ts"])
                    items.append({
                        "episode_id": rec["id"],
                        "day": day,
                        "created_at": rec["ts"],
                        "epoch_sec": ep_sec,
                        "line": rec["line"],
                        "handoff_item": rec["handoff_item"],
                        "task": rec["title"][:220] or f"wb handoff {rec['handoff_item']}",
                        "model": "wb-handoff",
                        "oracle": rec["status"],
                        "d3_burden": {},
                        "d3_reexplain": 0.0,
                        "d3_corrections": 0.0,
                        "d3_blocked_hours": 0.0,
                        "d3_manual_cmds": 0.0,
                        "shas": sorted(rec["shas"]),
                        "kind": "handoff",
                    })
        except OSError:
            continue
    return items


def discover_local_git_repos(
    gwl_repo_map: dict[str, tuple[str, str]],
    scan_roots: Optional[list[Path]] = None,
    extra_paths: Optional[list[str]] = None,
) -> dict[str, tuple[str, str]]:
    """Build {canonical_repo_root: (lane, repo_name)} across git-worklog + local workspaces."""
    repos: dict[str, tuple[str, str]] = dict(gwl_repo_map)
    home_str = str(Path.home())

    if scan_roots is None:
        scan_roots = _config_scan_roots()

    labels = lane_labels()
    candidates: list[tuple[Path, str]] = []
    for root in scan_roots:
        if not os.path.exists(root):
            continue
        default_lane = labels.get(root.name, root.name)
        if os.path.exists(root / ".git"):
            candidates.append((root, default_lane))
        try:
            for child in root.iterdir():
                if os.path.isdir(child) and not child.name.startswith(".") and os.path.exists(child / ".git"):
                    candidates.append((child, default_lane))
        except OSError:
            pass

    for p_str in extra_paths or []:
        p = Path(p_str)
        if os.path.exists(p / ".git") and str(p) != home_str:
            candidates.append((p, WORKSPACE_LANE))

    for cpath, default_lane in candidates:
        c_str = str(cpath.resolve())
        if c_str == home_str:
            continue
        git_entry = cpath / ".git"
        if os.path.isfile(git_entry):
            main_root = _resolve_main_from_git_file(git_entry)
            if main_root:
                c_str = main_root
        if c_str not in repos:
            repos[c_str] = (default_lane, Path(c_str).name)

    return repos


def _resolve_below_prefix(
    norm: str,
    floor: Optional[str],
    repo_map: dict[str, tuple[str, str]],
    home_str: str,
) -> Optional[tuple[str, str, str]]:
    """Repository evidence strictly BELOW `floor` (a prefix-matched root), or anywhere when floor is None.

    Order: linked worktree path, workspace slug, then the live filesystem walk (stopping at `floor`).

    Every comparison uses the cwd's own path rules (`path_flavour`): a Windows cwd compares case- and
    slash-insensitively, and a POSIX transcript path read on a Windows host stays POSIX. The filesystem walk
    runs only when the cwd is a path of the host's own kind."""
    mod = path_flavour(norm)
    pure = pure_path(norm)
    s = str(pure) if mod is ntpath else norm  # Windows: one separator, so the markers below match
    by_key = {path_key(r): r for r in repo_map}
    floor_key = path_key(floor) if floor is not None else None

    def below(path: str) -> bool:
        return floor is None or path_within(path, floor, strictly=True)

    def known(path: str) -> Optional[str]:
        return by_key.get(path_key(path))

    # Linked worktree path pattern (even if deleted from disk!)
    marker = f"{mod.sep}.claude{mod.sep}worktrees{mod.sep}"
    cut = mod.normcase(s).find(marker)
    if cut > 0:
        parent_repo = s[:cut]
        hit = known(parent_repo)
        if hit is not None:
            lane, rname = repo_map[hit]
            return (hit, lane, rname)
        if below(parent_repo):
            return (parent_repo, "Projects", pure_path(parent_repo).name)

    # Generic workspace layout: .../workspaces/<repo_slug>/...
    parts = pure.parts
    folded = [mod.normcase(x) for x in parts]
    if "workspaces" in folded:
        idx = folded.index("workspaces")
        if idx + 1 < len(parts) and below(str(type(pure)(*parts[: idx + 1]))):
            wname = parts[idx + 1].lower()
            exact = [(r, v) for r, v in repo_map.items() if path_key(r) != floor_key and v[1].lower() == wname]
            fuzzy = sorted(
                ((r, v) for r, v in repo_map.items()
                 if path_key(r) != floor_key and (floor is None or len(v[1]) >= 4) and v[1].lower() in wname),
                key=lambda rv: len(rv[1][1]), reverse=True,
            )
            for rroot, (lane, rname) in exact or fuzzy[:1]:
                return (rroot, lane, rname)

    # Walk live filesystem parents to discover any .git directory or linked worktree file
    if mod is not os.path:
        return None
    home_key = path_key(home_str)
    p = Path(s)

    def yes(question: Callable[[], bool]) -> bool:
        try:
            return question()
        except OSError:  # a folder that may not be read
            return False

    if yes(p.exists) and path_key(s) != home_key:
        for anc in (p, *p.parents):
            anc_str = str(anc)
            if (path_key(anc_str) == home_key or anc_str in ("/", "/Users") or anc.parent == anc
                    or not below(anc_str)):
                break
            git_entry = anc / ".git"
            if yes(git_entry.is_dir):
                # A link to a repository is that repository.
                root = known(anc_str) or known(os.path.realpath(anc_str)) or os.path.realpath(anc_str)
                lane, rname = repo_map.get(root, ("Projects", os.path.basename(root)))
                return (root, lane, rname)
            if yes(git_entry.is_file):
                main_root = _resolve_main_from_git_file(git_entry)
                if main_root:
                    root = known(main_root) or main_root
                    lane, rname = repo_map.get(root, ("Projects", pure_path(main_root).name))
                    return (root, lane, rname)
    return None


def _strip_trailing_sep(path: str) -> str:
    """`path` without trailing separators (in its own rules); a filesystem root keeps its separator."""
    mod = path_flavour(path)
    s = path.rstrip("/\\") if mod is ntpath else path.rstrip("/")
    if not s:  # "/" (or "\\")
        return path[:1]
    if mod is ntpath and len(s) == 2 and s[1] == ":" and len(path) > 2:  # "C:\\" stays a root, not "C:"
        return path[:3]
    return s


def _prefix_only_root(cwd: Optional[str], root: Optional[str]) -> bool:
    """True when `root` was reached only as a path prefix of `cwd`: cwd lies strictly below it and no live
    `.git` between cwd and root (root included) confirms that cwd belongs to root's own tree. A cwd of another
    OS's kind than the host cannot be checked on disk, so it counts as prefix-only."""
    if not cwd or not root:
        return False
    norm = _strip_trailing_sep(cwd)
    if not path_within(norm, root, strictly=True):
        return False
    if path_flavour(norm) is not os.path:
        return True
    p = Path(norm)
    if not os.path.exists(p):
        return True
    for anc in (p, *p.parents):
        if os.path.exists(anc / ".git"):
            return path_key(str(anc)) != path_key(root)
        if not path_within(str(anc), root, strictly=True):
            break
    return True


def protective_basis(
    cwd: Optional[str],
    repo_root: Optional[str],
    paths: Optional[list[str]] = None,
    tokens: Optional[list[str]] = None,
) -> Optional[str]:
    """Why a high-burn session counts as PROTECTIVE_VERDICT, or None. Both inputs are opt-in settings:
    CONFIGURED_PATH when the cwd or repo root lies under a TOKENBLAME_PROTECTIVE_PATHS pattern; AUDIT_PATH when
    a cwd path component (below $HOME, split on - _ . and spaces) is a TOKENBLAME_PROTECTIVE_TOKENS word."""
    pats = protective_paths() if paths is None else list(paths)
    toks = set(protective_tokens() if tokens is None else (t.lower() for t in tokens))
    if pats and (matches_path_pattern(repo_root, pats) or matches_path_pattern(cwd, pats)):
        return "CONFIGURED_PATH"
    if toks and cwd:
        home = str(Path.home())
        parts = pure_path(cwd).parts  # the cwd's own path rules, never the host's
        if path_within(cwd, home, strictly=True):
            parts = parts[len(pure_path(home).parts):]
        for part in parts:
            if toks & set(re.split(r"[-_.\s]+", part.lower())):
                return "AUDIT_PATH"
    return None


def _report_command_matches(cand: dict[str, Any], cmd: list[str]) -> bool:
    """A `--report-path` claim counts only when its command words start with the configured command's words
    and every configured `--flag value` (or `--flag=value`) option is present with the same value."""
    words: list[str] = []
    opts: dict[str, str] = {}
    i = 0
    while i < len(cmd) and not cmd[i].startswith("-"):
        words.append(os.path.basename(cmd[i]) if not words else cmd[i])
        i += 1
    while i < len(cmd):
        t = cmd[i]
        if t.startswith("--") and "=" in t:
            k, v = t.split("=", 1)
            opts[k] = v
        elif t.startswith("--") and i + 1 < len(cmd):
            opts[t] = cmd[i + 1]
            i += 1
        i += 1
    if not words:
        return False
    cand_words = list(cand.get("words") or [])
    cand_opts = cand.get("opts") or {}
    return cand_words[: len(words)] == words and all(cand_opts.get(k) == v for k, v in opts.items())


def select_result_files(
    candidates: list[dict[str, Any]],
    roots: Optional[list[str]] = None,
    report_command: Optional[list[str]] = None,
) -> list[str]:
    """Deliverable paths (deduplicated, in order) strictly under a TOKENBLAME_RESULT_ROOTS directory. A write
    counts on its own; a `--report-path` claim also needs TOKENBLAME_REPORT_COMMAND to match. Empty when no
    results root is configured."""
    eff_roots = result_roots() if roots is None else list(roots)
    if not eff_roots:
        return []
    eff_cmd = _config_report_command() if report_command is None else list(report_command)
    out: list[str] = []
    for c in candidates or []:
        path = c.get("path")
        if not isinstance(path, str) or path in out:
            continue
        if not matches_path_pattern(path, eff_roots, strictly_below=True):
            continue
        if c.get("via") == "report" and not (eff_cmd and _report_command_matches(c, eff_cmd)):
            continue
        if c.get("via") not in ("write", "report"):
            continue
        out.append(path)
    return out


DIFF_BYTES_CHUNK = 100
DIFF_BYTES_MAX_PER_REPO = 600


_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _ranges(patch: bytes, added: bool = False) -> dict[bytes, list[tuple[int, int]]]:
    """Half-open line ranges from zero-context git diffs, keyed by the identical path header."""
    result: dict[bytes, list[tuple[int, int]]] = {}
    path = None
    for line in patch.split(b"\n"):
        if line.startswith(b"diff --git "):
            path = line
        elif line.startswith((b"Binary files ", b"GIT binary patch", b"diff --cc ")):
            raise ValueError("unmeasurable patch")
        elif line.startswith(b"@@"):
            match = _HUNK.match(line)
            if not match or path is None:
                raise ValueError("invalid hunk")
            offset = 3 if added else 1
            start, count = int(match[offset]), int(match[offset + 1] or b"1")
            if count:
                result.setdefault(path, []).append((start, start + count))
    return result


def _overlap(left: dict, right: dict) -> int:
    total = 0
    for path, spans in left.items():
        other = right.get(path, [])
        j = 0
        for start, end in spans:
            while j < len(other) and other[j][1] <= start:
                j += 1
            k = j
            while k < len(other) and other[k][0] < end:
                lo, hi = other[k]
                total += min(end, hi) - max(start, lo)
                k += 1
    return total


_OBS_FLAGS = ["--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--unified=0",
              "--src-prefix=a/", "--dst-prefix=b/", "--no-relative", "--ignore-submodules=all"]
_OBS_FMT = "%H%x00%P%x00%(trailers:key=Model,key=AI-Model,key=Co-authored-by,valueonly,separator=%x0a)%x00"
_OBS_WORKERS = 6
# A commit whose patch Git cannot print within the time limit costs that limit in every build. After this many builds
# without an answer it stays unmeasured, as it was, until one of its paths or the Git settings change, or `--full`.
_SLOW_TRIES = 2


def _obs_git(repo: str, *args: str) -> bytes:
    return _git_run(["git", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects",
                     "-C", repo, *args], capture_output=True, check=True, timeout=15).stdout


def _observe_commit(repo: str, oid: str, head: str, reachable: Optional[set[str]]) -> Optional[dict[str, Any]]:
    """One commit's observation at `head`, or None when Git did not answer (never remembered).

    state: "net" (measured), "away" (not in HEAD's history), "bad" (a diff against HEAD cannot be counted), "slow"
    (the time limit passed); "merge" and "own" (the commit's own patch cannot be counted) hold at every HEAD."""
    out: dict[str, Any] = {"names": [], "paths": [], "net": None}
    try:
        data = _obs_git(repo, "show", "--root", "--format=" + _OBS_FMT, "--numstat", "-z", *_OBS_FLAGS, oid, "--")
        actual, parents, trailers, body = data.split(b"\0", 3)
        if actual.decode("ascii") != oid:
            return None
        out["names"] = [n.partition("<")[0].strip() for n in trailers.decode("utf-8", "replace").splitlines()]
        if len(parents.split()) > 1:
            return {**out, "state": "merge"}
        if oid != head:
            if reachable is None:
                r = _git_run(["git", "--no-optional-locks", "--no-replace-objects", "-C", repo,
                              "merge-base", "--is-ancestor", oid, head], capture_output=True, timeout=15)
                if r.returncode not in (0, 1):
                    return {**out, "state": None}
            if r.returncode == 1 if reachable is None else oid not in reachable:
                return {**out, "state": "away"}
        try:
            stats, _, patch = body.lstrip(b"\0\n").partition(b"\0\0")
            additions = deletions = 0
            for stat in stats.split(b"\0") if stats else ():
                plus, minus, name = stat.split(b"\t", 2)
                additions += int(plus)
                deletions += int(minus)
                out["paths"].append(os.fsdecode(name))
            added, deleted = _ranges(patch, True), _ranges(patch)
            if any(sum(b - a for spans in ranges.values() for a, b in spans) != expected
                   for ranges, expected in ((added, additions), (deleted, deletions))):
                return {**out, "state": "own"}
        except ValueError:
            return {**out, "state": "own"}
        net = additions - deletions
        if oid != head:
            try:
                if added:
                    net -= _overlap(added, _ranges(_obs_git(repo, "diff", *_OBS_FLAGS, oid, head, "--", *out["paths"])))
                if deleted:
                    parent = parents.decode("ascii")
                    if not _OID.fullmatch(parent):
                        return {**out, "state": "own"}
                    net += deletions - _overlap(deleted, _ranges(
                        _obs_git(repo, "diff", *_OBS_FLAGS, parent, head, "--", *out["paths"])))
            except ValueError:
                return {**out, "state": "bad"}
        return {**out, "state": "net", "net": net}
    except subprocess.TimeoutExpired:
        return {**out, "state": "slow"}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {**out, "state": None} if out["names"] else None


def _changed_since(repo: str, old: str, new: str) -> Optional[set[str]]:
    """Paths that differ between `old` and its descendant `new`; None when `old` is no ancestor or Git failed."""
    try:
        _obs_git(repo, "merge-base", "--is-ancestor", old, new)
        raw = _obs_git(repo, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--no-relative",
                       "--ignore-submodules=none", old, new, "--")
    except (OSError, subprocess.SubprocessError):
        return None
    return {os.fsdecode(p) for p in raw.split(b"\0") if p}


def record_git_observations(commits: dict[str, dict], linked: list[str], memo: Optional[GitMemo] = None,
                            heads: Optional[dict[str, str]] = None, config: str = "",
                            live: Optional[set[str]] = None) -> None:
    """Net retained line delta at pinned HEAD, excluding merges and unreachable commits.

    Added coordinates are relative to the commit. Deleted coordinates are relative to its
    parent. Intersect each with deletions from that same origin to HEAD. No working-tree reads.

    With `memo`, a commit in `live` (Git listed it in this build) keeps its answer while HEAD stands still. When HEAD
    moves forward, the answer still holds unless a path of the commit changed in between: it depends only on the
    commit's own patch and on those paths at HEAD."""
    from concurrent.futures import ThreadPoolExecutor

    by_repo: dict[str, list[str]] = {}
    for oid in dict.fromkeys(linked):
        c = commits.get(oid)
        if c is None:
            continue
        c.update(surviving_lines=None, survival_snapshot=None, git_trailer_model=None)
        if c.get("repo_root") and _OID.fullmatch(oid):
            by_repo.setdefault(c["repo_root"], []).append(oid)
    work: list[tuple[str, str, str, str, Optional[set[str]]]] = []
    answers: dict[str, tuple[dict[str, Any], str]] = {}
    for repo, oids in by_repo.items():
        head = (heads or {}).get(repo) or ""
        if not head:
            try:
                head = _obs_git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
            except (OSError, ValueError, subprocess.SubprocessError):
                continue
        if not _OID.fullmatch(head):
            continue
        cfg = gitmemo.repo_config_state(repo, config) if memo is not None and config else None
        kind = memo.kind(repo, "observation", cfg) if memo is not None and cfg else ""
        known = memo.all(repo, kind) if kind else {}
        touched: dict[str, Optional[set[str]]] = {}
        misses = []
        for oid in oids:
            row = known.get(oid) if live is None or oid in live else None
            if row is None or (row["state"] == "slow" and row["tries"] < _SLOW_TRIES):
                misses.append(oid)
                continue
            old = row["head"]
            if old != head and row["state"] not in ("merge", "own"):
                if old not in touched:
                    touched[old] = _changed_since(repo, old, head)
                diff = touched[old]
                if (row["state"] == "away" or diff is None or any(t.endswith(".gitattributes") for t in diff)
                        or gitmemo.touches(diff, row["paths"])):
                    misses.append(oid)
                    continue
                memo.put(repo, kind, oid, {**row, "head": head})
            answers[oid] = (row, head)
        reachable: Optional[set[str]] = None
        if len(misses) > 3:  # one walk instead of one `merge-base` per commit
            try:
                reachable = set(_obs_git(repo, "rev-list", head, "--").decode("ascii").split())
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
        work += [(repo, kind, oid, head, reachable) for oid in misses]
    if work:
        with ThreadPoolExecutor(max_workers=min(_OBS_WORKERS, len(work))) as pool:
            rows = list(pool.map(lambda w: _observe_commit(w[0], w[2], w[3], w[4]), work))
        for (repo, kind, oid, head, reach), row in zip(work, rows):
            if row is not None and row["state"] == "slow" and len(work) > 1:
                # The limit is wall-clock time and the other calls took part of it: once more, alone.
                row = _observe_commit(repo, oid, head, reach)
            if row is None:
                continue
            answers[oid] = (row, head)
            if memo is not None and kind and row["state"]:
                if row["state"] == "slow":
                    row["tries"] = 1 + ((memo.get(repo, kind, oid) or {}).get("tries") or 0)
                memo.put(repo, kind, oid, {**row, "head": head})
    for oid, (row, head) in answers.items():
        names = {pair[1] for pair in map(model_pair, row["names"]) if pair}
        if len(names) == 1:
            commits[oid]["git_trailer_model"] = names.pop()
        if row["state"] == "net":
            commits[oid].update(surviving_lines=row["net"], survival_snapshot=head)


def _record_linked_diff_bytes(sessions: list[SessionRecord], commits_by_oid: dict[str, dict[str, Any]],
                              memo: Optional[GitMemo] = None, config: str = "",
                              live: Optional[set[str]] = None) -> None:
    """Set commit['diff_bytes'] = UTF-8 bytes of `git log -p` for each commit linked to a measured session,
    read-only, one git call per chunk of 100 OIDs per live repository. Unreadable chunks stay without it.
    With `memo`, only the OIDs of a chunk without a remembered size are asked; if Git refuses them, the whole
    chunk stays without a size, as when all of it is asked. A commit that used up the time limit in `_SLOW_TRIES`
    builds is not asked again: its chunk stays without sizes."""
    by_repo: dict[str, list[str]] = {}
    for s in sessions:
        if s.status != "MEASURED":
            continue
        for oid in s.linked_oids:
            c = commits_by_oid.get(oid)
            if c and c.get("repo_root") and "diff_bytes" not in c and FULL_OID.fullmatch(oid):
                lst = by_repo.setdefault(c["repo_root"], [])
                if oid not in lst:
                    lst.append(oid)
    for repo, oids in by_repo.items():
        if not os.path.isdir(repo):
            continue
        oids = oids[:DIFF_BYTES_MAX_PER_REPO]
        cfg = gitmemo.repo_config_state(repo, config) if memo is not None and config else None
        k_size, k_slow = ((memo.kind(repo, "diff_bytes", cfg), memo.kind(repo, "diff_slow", cfg)) if cfg else ("", ""))
        known = memo.all(repo, k_size) if cfg else {}
        slow = memo.all(repo, k_slow) if cfg else {}
        if live is not None:
            known = {o: n for o, n in known.items() if o in live}
        for i in range(0, len(oids), DIFF_BYTES_CHUNK):
            whole = oids[i:i + DIFF_BYTES_CHUNK]
            sizes: dict[str, int] = {o: known[o] for o in whole if o in known}
            chunk = [o for o in whole if o not in known]
            if any(slow.get(o, 0) >= _SLOW_TRIES for o in chunk):
                continue
            if not chunk:
                for oid, n in sizes.items():
                    commits_by_oid[oid]["diff_bytes"] = n
                continue
            try:
                p = _git_run(
                    ["git", "--no-optional-locks", "-C", repo, "log", "--no-walk=unsorted", "-p", "--no-color",
                     "--no-ext-diff", "--no-textconv", "--format=COMMIT:%H", *chunk],
                    capture_output=True, text=True, timeout=30, check=False,
                )
            except subprocess.TimeoutExpired as exc:
                at = [o for o in chunk if f"COMMIT:{o}".encode() in (exc.output or b"")]
                if cfg and at:  # the last commit Git had begun is the one it was still printing
                    memo.put(repo, k_slow, at[-1], 1 + slow.get(at[-1], 0))
                continue
            except Exception:
                continue
            if p.returncode != 0:
                continue
            cur = None
            for line in p.stdout.splitlines():
                if line.startswith("COMMIT:") and len(line) >= 47:
                    cur = line[7:].strip()
                    sizes.setdefault(cur, 0)
                elif cur is not None:
                    sizes[cur] += len(line.encode("utf-8", errors="replace")) + 1
            for oid, n in sizes.items():
                if oid in commits_by_oid:
                    commits_by_oid[oid]["diff_bytes"] = n
                    if cfg and oid not in known:
                        memo.put(repo, k_size, oid, n)


def resolve_cwd_to_repo(
    cwd: Optional[str],
    git_origin: Optional[str],
    repo_map: dict[str, tuple[str, str]],
) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Resolve session cwd/origin -> (canonical_repo_root, lane, repo_name) or (None, None, None).

    Paths compare in the cwd's own rules (`path_within`): a Windows drive/UNC cwd matches roots written with
    either separator or drive-letter case, and the returned root is always the repo_map key."""
    home_str = str(Path.home())

    # 1. Exact/prefix match (longest prefix wins for nested repos)
    if cwd:
        norm = _strip_trailing_sep(cwd)
        best_root = None
        best_len = -1
        for rroot in repo_map:
            if path_within(norm, rroot):
                klen = len(path_key(rroot))
                if klen > best_len:
                    best_root, best_len = rroot, klen
        if best_root:
            # A container repository (one whose directory holds worktrees or other repositories) is a path
            # prefix of every repository below it. Only an exact match is final; for a prefix match, deeper
            # evidence below the prefix (a live .git, a linked-worktree path, a workspace slug) names the
            # longer, real repository root.
            if path_key(norm) != path_key(best_root):
                deeper = _resolve_below_prefix(norm, best_root, repo_map, home_str)
                if deeper is not None:
                    return deeper
            lane, rname = repo_map[best_root]
            return (best_root, lane, rname)

        if outside_path_map(norm):  # an equal folder or repository name elsewhere is no evidence
            return (None, None, None)

        # 2-4. Linked worktree path, workspace slug, live filesystem walk
        deeper = _resolve_below_prefix(norm, None, repo_map, home_str)
        if deeper is not None:
            return deeper

    # 5. Origin URL fallback (if Codex stored git_origin_url)
    if git_origin:
        tail = git_origin.rstrip("/").split("/")[-1].removesuffix(".git")
        for rroot, (lane, rname) in repo_map.items():
            if rname.lower() == tail.lower():
                return (rroot, lane, rname)

    return (None, None, None)


def _worktree_heads(repo_root: str) -> list[str]:
    """HEAD OIDs of every worktree (main + linked), so detached linked-worktree commits count."""
    return _worktree_heads_status(repo_root)[0]


def _worktree_heads_status(repo_root: str) -> tuple[list[str], bool]:
    """(`_worktree_heads`, ok): ok is False when `git worktree list` timed out, failed to spawn or exited nonzero
    (review r4 B: an incomplete list must not pass as a complete probe)."""
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except Exception:
        return [], False
    if proc.returncode != 0:
        return [], False
    heads: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("HEAD "):
            oid = line.split(" ", 1)[1].strip()
            if re.fullmatch(r"[0-9a-f]{40}", oid) and oid not in heads:
                heads.append(oid)
    return heads, True


_INTERNAL_CHECKPOINT_SUBJ_RE = re.compile(r"^([\w.-]+) checkpoint ref=refs/\1/checkpoints/")


def is_internal_checkpoint_commit(subject: str) -> bool:
    return bool(_INTERNAL_CHECKPOINT_SUBJ_RE.match(subject or ""))


def _repo_cache_key(repo_root: str, head_oid: str, wt_heads: list[str]) -> str:
    """HEAD + branches, remotes, tags and every worktree HEAD, hashed."""
    return _repo_cache_key_status(repo_root, head_oid, wt_heads)[0]


def _repo_cache_key_status(repo_root: str, head_oid: str, wt_heads: list[str]) -> tuple[str, bool]:
    """(`_repo_cache_key`, ok): ok is False when `git for-each-ref` did not answer. The key is then built from an
    empty ref list and must not be used to read or write the commit cache (review r4 B/C: a stale branch list)."""
    refs = ""
    ok = False
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "for-each-ref", "--format=%(refname) %(objectname)",
             "refs/heads/", "refs/remotes/", "refs/tags/"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if proc.returncode == 0:
            refs = proc.stdout
            ok = True
    except Exception:
        pass
    digest = hashlib.sha256((refs + "|" + ",".join(sorted(wt_heads))).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{head_oid}:{digest}", ok


def _head_is_unborn(repo_root: str) -> bool:
    """True only for a genuinely unborn HEAD: HEAD is a symbolic ref to a branch that does not exist yet (a fresh
    `git init`). Any timeout, spawn error or unexpected answer is False, so the caller treats it as a failure."""
    try:
        sr = _git_run(["git", "--no-optional-locks", "-C", repo_root, "symbolic-ref", "-q", "HEAD"],
                      capture_output=True, text=True, timeout=3, check=False)
        ref = sr.stdout.strip() if sr.returncode == 0 else ""
        if not ref.startswith("refs/"):
            return False
        sv = _git_run(["git", "--no-optional-locks", "-C", repo_root, "show-ref", "--verify", "-q", ref],
                      capture_output=True, text=True, timeout=3, check=False)
        return sv.returncode == 1  # 1 = the branch HEAD names has no commit yet
    except Exception:
        return False


_NO_PROBE = object()
_PROBE_WORKERS = 8


def _probe_one_repo(repo_root: str) -> Optional[tuple[str, list[str]]]:
    """(commit-cache key, worktree HEADs) of one repo, or None when it has no HEAD.

    The commit log spans allowed refs and every linked worktree's HEAD, so the key must too: keying on this
    checkout's HEAD alone served a stale list after a commit on another branch / linked worktree."""
    return _probe_one_repo_status(repo_root)[0]


def _probe_one_repo_status(repo_root: str) -> tuple[Optional[tuple[str, list[str]]], str]:
    """(probe, state): state "ok"; "missing" (no directory); "not_repo" (no `.git`); "no_head" (a genuinely unborn
    HEAD); "failed" (timeout, spawn error, any other nonzero answer, or a worktree / ref list that did not answer).
    Review r3/r4: a failed probe must not read as an empty repo, so the build reports it instead of skipping it."""
    if not os.path.isdir(repo_root):
        return None, "missing"
    try:
        hp = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except Exception:
        return None, "failed"
    head_oid = hp.stdout.strip() if hp.returncode == 0 else ""
    if not head_oid:
        # Review r4 A: a nonzero answer is "empty" only for a genuinely unborn HEAD, or "not a repo" when the
        # directory holds no `.git`; any other nonzero answer (fatal read / permission error) is a failure.
        if not os.path.exists(os.path.join(repo_root, ".git")):
            return None, "not_repo"
        return (None, "no_head") if _head_is_unborn(repo_root) else (None, "failed")
    # Review r4 B/C: the worktree list and the ref list are part of the probe and of the cache key; if either did
    # not answer, the probe failed (the build reports it and never reads or writes the commit cache with that key).
    wt_heads, wt_ok = _worktree_heads_status(repo_root)
    key, key_ok = _repo_cache_key_status(repo_root, head_oid, wt_heads)
    if not (wt_ok and key_ok):
        return None, "failed"
    return (key, wt_heads), "ok"


def _probe_repos(repo_roots: list[str]) -> dict[str, Optional[tuple[str, list[str]]]]:
    """Probe many repos at once: each probe is three short read-only git children that wait on I/O,
    so a warm build with dozens of repos no longer pays for them one after another."""
    if len(repo_roots) <= 1:
        return {r: _probe_one_repo(r) for r in repo_roots}
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(repo_roots))) as pool:
        return dict(zip(repo_roots, pool.map(_probe_one_repo, repo_roots)))


def _probe_repos_status(repo_roots: list[str],
                        memo: Optional[GitMemo] = None) -> dict[str, tuple[Optional[tuple[str, list[str]]], str]]:
    """`_probe_repos` with each probe's state (see `_probe_one_repo_status`). With `memo`, a repository whose HEAD,
    refs and worktree HEADs hold the same bytes as last time answers without a git child."""
    if memo is not None:
        out: dict[str, tuple[Optional[tuple[str, list[str]]], str]] = {}
        before = {r: gitmemo.refs_state(r) for r in repo_roots}
        for r, state in before.items():
            row = memo.get(r, "probe") if state else None
            if row and row[0] == state:
                out[r] = ((row[1], row[2]), "ok")
        for r, res in _probe_repos_status([r for r in repo_roots if r not in out]).items():
            out[r] = res
            # `before` was read first: a ref that moves in between leaves a digest that will not match again
            if before[r] and res[1] == "ok" and res[0] and gitmemo.refs_state(r) == before[r]:
                memo.put(r, "probe", "", [before[r], *res[0]])
        return out
    if len(repo_roots) <= 1:
        return {r: _probe_one_repo_status(r) for r in repo_roots}
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(repo_roots))) as pool:
        return dict(zip(repo_roots, pool.map(_probe_one_repo_status, repo_roots)))


_CANON_PROVIDER_RE = re.compile(r"[a-z0-9]+([-_][a-z0-9]+)*")  # reader330d Fix 2 (`bad_provider`)


def infer_hub_repo(base: str, tool_path_counts: dict[str, int], is_repo: Callable[[str], bool]) -> Optional[str]:
    """The nested repo a session opened in a hub directory actually worked in, or None.

    `base` is the session's cwd (a hub such as a monorepo root holding nested clones, or a plain directory of
    repos). Each tool-call path under `base` votes for the deepest repo containing it (`is_repo` decides what is
    a repo root); paths outside `base` do not vote and a path in no nested repo votes for `base` itself. The
    nested repo wins only with a strict majority of the votes; otherwise the cwd's own resolution stands."""
    if not base or not tool_path_counts:
        return None
    flav = path_flavour(base)
    base_n = flav.normpath(base)
    votes: dict[str, int] = {}
    for raw, n in tool_path_counts.items():
        if not raw or not isinstance(n, int) or n <= 0:
            continue
        p = flav.normpath(raw)
        if not path_within(p, base_n):
            continue
        cur = p
        hit = base_n
        while True:
            if cur == base_n:
                break
            if is_repo(cur):
                hit = cur
                break
            parent = flav.dirname(cur)
            if parent == cur:
                break
            cur = parent
        votes[hit] = votes.get(hit, 0) + n
    total = sum(votes.values())
    if not total:
        return None
    best, best_n = max(((k, v) for k, v in votes.items() if k != base_n), key=lambda kv: (kv[1], kv[0]),
                       default=(None, 0))
    if best is None or 2 * best_n <= total:
        return None
    return best


# rc5 (D-B): a session whose tool-call paths point into ONE repo outside its cwd moves there only when that repo
# holds at least this share of all path votes (the cwd's own repo, other repos and paths in no repo all count)
# and at least this many votes; otherwise (tie, split below the share, too few votes) it abstains.
HUB_OUTSIDE_MIN_SHARE = 0.6
HUB_OUTSIDE_MIN_VOTES = 3


# Agent-config directories under $HOME: never a D-B target (their paths vote "none").
AGENT_CONFIG_DIRS = (".claude", ".codex", ".gemini")


def agent_config_prefixes() -> tuple[str, ...]:
    home = Path.home()
    out: list[str] = []
    for d in AGENT_CONFIG_DIRS:
        for p in (str(home / d), os.path.realpath(home / d)):
            if p not in out:
                out.append(p)
    return tuple(out)


def infer_outside_repo(base: str, own_repo: Optional[str], tool_path_counts: dict[str, int],
                       repo_of: Callable[[str], Optional[str]],
                       temp_prefixes: tuple[str, ...] = (),
                       excluded_prefixes: tuple[str, ...] = ()) -> Optional[str]:
    """The one repo OUTSIDE the session cwd that its tool calls worked in, or None (fail closed).

    The joiner runs it only after `infer_hub_repo` abstained and only for a cwd inside no git work tree; paths
    under `excluded_prefixes` (agent-config dirs) vote "none". Every tool-call path votes, weighted by its count:
    a path under `base` or in `own_repo` (the cwd's own resolution) votes for the cwd; any other path votes for
    the deepest repo containing it (`repo_of`), or for "no repo" when it is in none or under a temp prefix (a
    fixture repo is never a target). The top outside repo wins only with share >= HUB_OUTSIDE_MIN_SHARE of ALL
    votes, >= HUB_OUTSIDE_MIN_VOTES votes and strictly more than any other repo."""
    if not base or not tool_path_counts:
        return None
    flav = path_flavour(base)
    base_n = flav.normpath(base)
    own_n = flav.normpath(own_repo) if own_repo else None
    temps = tuple(flav.normpath(t) for t in (*temp_prefixes, *excluded_prefixes) if t)
    votes: dict[str, int] = {}
    total = 0
    for raw, n in tool_path_counts.items():
        if not raw or not isinstance(n, int) or n <= 0:
            continue
        total += n
        p = flav.normpath(raw)
        if path_within(p, base_n) or (own_n and path_within(p, own_n)):
            key = "\0cwd"
        elif any(path_within(p, t) for t in temps):
            key = "\0none"  # temp fixture or agent-config dir: never a target
        else:
            r = repo_of(p)
            r_n = flav.normpath(r) if r else None
            if not r_n or any(path_within(r_n, t) for t in temps):
                key = "\0none"
            elif (own_n and r_n == own_n) or path_within(base_n, r_n):
                key = "\0cwd"  # the cwd's own repo, or a repo that contains the cwd
            else:
                key = r_n
        votes[key] = votes.get(key, 0) + n
    if not total:
        return None
    # (share test below uses a tiny epsilon so 6 of 10 at 0.6 is "at" the threshold, not lost to float error)
    ranked = sorted(((v, k) for k, v in votes.items() if not k.startswith("\0")), reverse=True)
    if not ranked:
        return None
    best_n, best = ranked[0]
    runner_up = max((v for k, v in votes.items() if k != best), default=0)
    if best_n < HUB_OUTSIDE_MIN_VOTES or best_n <= runner_up or best_n < HUB_OUTSIDE_MIN_SHARE * total - 1e-9:
        return None
    return best


_DOC_EXTS = frozenset({".md", ".markdown", ".rst", ".txt", ".tex", ".bib", ".org", ".adoc", ".csv", ".tsv"})


def classify_repo_type(repo_root: str, *, bot_share: float, doc_share: float) -> str:
    """software | static_docs | bot_state for survival stratification.

    `TOKENBLAME_REPO_TYPES` (repo name or path pattern = type) wins; else a repo whose commits are mostly by
    local-bot authors is bot_state (machine-written state churns by design), one whose tracked files are mostly
    prose/data (`_DOC_EXTS`) is static_docs (append-only text survives by design), and everything else software."""
    import fnmatch

    name = Path(repo_root).name
    for key, typ in _config_repo_type_overrides().items():
        if key == name or fnmatch.fnmatchcase(repo_root, key):
            return typ
    if bot_share > 0.5:
        return "bot_state"
    if doc_share >= 0.6:
        return "static_docs"
    return "software"


def _repo_doc_share(repo_root: str, memo: Optional[GitMemo] = None) -> float:
    """Share of tracked files (HEAD index) with a prose/data extension; 0.0 when git fails."""
    if memo is not None:
        dirs = gitmemo.git_dirs_from_files(repo_root)
        try:
            st = os.stat(os.path.join(dirs[0], "index")) if dirs else None
        except OSError:
            st = None
        if st is None:
            return _doc_share(repo_root) or 0.0
        key = [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        row = memo.get(repo_root, "doc_share")
        if row and row[0] == key:
            return row[1]
        share = _doc_share(repo_root)
        if share is not None:
            memo.put(repo_root, "doc_share", "", [key, share])
        return share or 0.0
    return _doc_share(repo_root) or 0.0


def _doc_share(repo_root: str) -> Optional[float]:
    """`_repo_doc_share`, None when git did not answer."""
    try:
        proc = _git_run(["git", "--no-optional-locks", "-C", repo_root, "ls-files", "-z"],
                        capture_output=True, text=True, timeout=8, check=False)
    except Exception:
        return None
    if proc.returncode != 0:
        return None
    files = [f for f in proc.stdout.split("\0") if f]
    if not files:
        return 0.0
    return sum(1 for f in files if os.path.splitext(f)[1].lower() in _DOC_EXTS) / len(files)


def stratify_line_survival(per_repo: dict[str, tuple[int, int]], repo_types: dict[str, str]) -> dict[str, Any]:
    """Current-head 30d line survival summed per repo type: {type: {repos, added_lines, surviving_lines, pct}}."""
    out: dict[str, Any] = {}
    for rroot, (added, surv) in per_repo.items():
        t = repo_types.get(rroot, "software")
        row = out.setdefault(t, {"repos": 0, "added_lines": 0, "surviving_lines": 0, "pct": None})
        row["repos"] += 1
        row["added_lines"] += int(added)
        row["surviving_lines"] += int(surv)
    for row in out.values():
        row["pct"] = round(100.0 * row["surviving_lines"] / row["added_lines"], 2) if row["added_lines"] else None
    return out


def author_matches(name: str, email: str, patterns: list[str]) -> bool:
    """True when the author EMAIL matches one of `patterns` (case-insensitive shell wildcards).

    The name is never an identity: it is free text anyone can set, so a wildcard written for the owner (for
    example `*me*`) would otherwise capture another person's commits made under a similar name. `name` is kept
    in the signature for callers and diagnostics only."""
    import fnmatch

    del name
    e = (email or "").strip().lower()
    local, at, domain = e.rpartition("@")
    if not (at and local and domain):
        return False  # review r1 M2: an author field that is not an address is never an identity
    for p in patterns:
        p = (p or "").strip().lower()
        if p and fnmatch.fnmatchcase(e, p):
            return True
    return False


def _baseline_author_emails(repo_root: str, oids: list[str]) -> dict[str, str]:
    """{oid: author email} for full OIDs present in `repo_root` (one batched, read-only `git log --no-walk`);
    OIDs git does not know are absent. Any failure returns {} (the callers then count them unverified)."""
    out: dict[str, str] = {}
    full = [o for o in oids if re.fullmatch(r"[0-9a-f]{40}", o or "")]
    for i in range(0, len(full), 500):
        chunk = full[i:i + 500]
        try:
            proc = _git_run(["git", "--no-optional-locks", "-C", repo_root, "log", "--no-walk=unsorted",
                             "--ignore-missing", "--stdin", "--format=%H\x1f%ae"],
                            input="\n".join(chunk) + "\n", capture_output=True, text=True, timeout=20,
                            check=False)
        except Exception:
            continue
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines():
            h, sep, email = line.partition("\x1f")
            if sep and h in chunk:
                out[h] = email
    return out


def author_filter_summary(repo_sources: dict[str, int], *, env_patterns: int, auto_identities: int,
                          bot_patterns: int, unverified_baseline: int = 0,
                          enumeration_failed: int = 0) -> dict[str, Any]:
    """IR `totals.author_filter`: counts and the source only (never an identity).

    `source` is the build-wide source: env / opt_out_none from the variable; otherwise git_config_auto when at
    least one repo had a git identity, unconfigured when none had, and no_repos when no repo was fetched (nothing
    was attributed through a filter decision). `status` FILTERED | PARTIAL | UNFILTERED | NOT_APPLICABLE and
    `warning` (None when FILTERED or NOT_APPLICABLE) travel with it."""
    if _config_author_allow_opt_out():
        source = "opt_out_none"
    elif env_patterns:
        source = "env"
    elif repo_sources:
        source = "git_config_auto" if repo_sources.get("git_config_auto") else "unconfigured"
    elif unverified_baseline:
        # review r2 M3: no repo was readable, yet retained baseline commits are counted with no author check
        source = "unconfigured"
    else:
        source = "no_repos"  # no repo fetched and nothing retained unchecked: no filter decision was needed
    total = sum(repo_sources.values())
    unconf = repo_sources.get("unconfigured", 0) if source == "git_config_auto" else 0
    if source == "no_repos":
        status = "NOT_APPLICABLE"
    elif source in ("opt_out_none", "unconfigured"):
        status = "UNFILTERED"
    else:
        status = "PARTIAL" if (unconf or unverified_baseline) else "FILTERED"
    warning = _config_author_filter_warning(source, unconfigured_repos=unconf, total_repos=total)
    if unverified_baseline and source in ("env", "git_config_auto", "unconfigured"):
        extra = (f"UNVERIFIED: {unverified_baseline} baseline (git-worklog) commits could not be author-checked "
                 "(repo not scanned, unreadable or object missing) and are counted unfiltered.")
        warning = f"{warning} {extra}" if warning else extra
    if enumeration_failed:
        # review r3: a repo whose probe or `git log` did not answer (timeout, git error) is unknown, not empty
        status = "PARTIAL"  # review r4 MINOR: in every author mode (the mode itself stays in `source`)
        extra = (f"UNVERIFIED: {enumeration_failed} repos could not be enumerated (git timeout or error); their "
                 "commits are missing from this build, not zero. Rebuild to retry (successful repos stay cached).")
        warning = f"{warning} {extra}" if warning else extra
    return {
        "configured": source in ("env", "git_config_auto"),
        "source": source,
        "status": status,
        "warning": warning,
        "enumeration_failed_repos": enumeration_failed,
        "allow_patterns": env_patterns if source == "env" else (auto_identities if source == "git_config_auto" else 0),
        "repos_by_source": dict(sorted(repo_sources.items())),
        "bot_patterns": bot_patterns,
        "since_guard": "author_time",
    }


def _glob_to_ere(pat: str) -> str:
    """A shell wildcard (`*`, `?`) as a POSIX extended regex body for `git log --author` (a prefilter only)."""
    out = []
    for ch in pat:
        if ch == "*":
            out.append(".*")
        elif ch == "?":
            out.append(".")
        elif ch in ".[]()^$+{}|\\":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _fetch_repo_commits_cached(
    repo_root: str,
    lane: str,
    repo_name: str,
    cache: Optional[IncrementalCache],
    since: str = "2025-10-01",
    probe: Any = _NO_PROBE,
    author_allow: Optional[list[str]] = None,
    bot_patterns: Optional[list[str]] = None,
    outcome: Optional[dict[str, Any]] = None,
) -> list[dict[str, Any]]:
    """Fetch non-merge commits from repo_root with HEAD-based cache (`probe`: one result of `_probe_repos`).

    `outcome` (review r3): when given, `outcome["ok"]` is set True for a cache hit or a `git log` that answered,
    and False when the enumeration failed (timeout, git error, spawn error): the [] returned then means
    "unknown", never "no commits".

    `author_allow` (the owner's identities, see TOKENBLAME_AUTHOR_ALLOW): when non-empty, only commits whose
    author EMAIL matches it or a local-bot pattern are kept (never the name). git filters first (`--author`, OR'd and
    case-insensitive) so a large upstream clone cannot use up the `-n 8000` cap; an exact wildcard check follows.
    Commits authored before `since` are always dropped: git's `--since` bounds the committer date, so a rebased
    or cherry-picked old upstream commit would otherwise come back on an old day. Raw identities are never
    stored; each commit carries only `author_kind` (owner | bot | external | unfiltered)."""
    if outcome is not None:
        outcome["ok"] = False
    if not os.path.isdir(repo_root):
        return []
    probed = _probe_one_repo(repo_root) if probe is _NO_PROBE else probe
    if not probed:
        return []
    head_oid, wt_heads = probed
    bots = list(bot_patterns) if bot_patterns is not None else _config_bot_authors()
    allow = [p.lower() for p in (author_allow or [])]
    # The result also depends on the `--since` bound, the day boundary (timezone), the author filter and the
    # author-matching rules. fmt4 invalidates rows that could contain internal checkpoints.
    tz_tag = hashlib.sha256(
        f"{since}|{zone_key()}|fmt4|"
        f"{json.dumps(sorted(allow))}|{json.dumps(sorted(bots)) if allow else ''}".encode("utf-8")
    ).hexdigest()[:8]
    head_oid = f"{head_oid}:{tz_tag}"
    fetch_ok = False

    if cache is not None:
        cached = cache.get_repo_commits(repo_root, head_oid)
        if cached is not None:
            if outcome is not None:
                outcome["ok"] = True
            return cached

    author_args: list[str] = []
    if allow:
        author_args = ["--regexp-ignore-case", "--extended-regexp"]
        for pat in sorted(set(allow + bots)):
            rx = _glob_to_ere(pat)
            author_args += [f"--author=<{rx}>"]  # email only: a name is not an identity
    commits: list[dict[str, Any]] = []
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "log", *HISTORY_REVISIONS,
             *wt_heads, "--no-merges", f"--since={since}",
             *author_args, "--format=%H\x1f%at\x1f%ct\x1f%an\x1f%ae\x1f%s", "-n", "8000"],
            capture_output=True, text=True, timeout=8, check=False,
        )
        if proc.returncode == 0:
            fetch_ok = True
            for line in proc.stdout.splitlines():
                parts = line.split("\x1f", 5)
                if len(parts) != 6:
                    continue
                oid, at_str, ct_str, a_name, a_email, subj = parts
                if is_internal_checkpoint_commit(subj):
                    continue  # also reachable through a worktree HEAD or another ref
                if author_matches(a_name, a_email, bots):
                    kind = "bot"
                elif not allow:
                    kind = "unfiltered"
                elif author_matches(a_name, a_email, allow):
                    kind = "owner"
                else:
                    continue  # external author: not the owner's work
                try:
                    ep_sec = float(at_str)
                    committer_ep = float(ct_str)
                    local_tz = resolve_local_tz()
                    day = dt.datetime.fromtimestamp(ep_sec, tz=dt.timezone.utc).astimezone(local_tz).strftime("%Y-%m-%d")
                    iso_ts = dt.datetime.fromtimestamp(ep_sec, tz=dt.timezone.utc).astimezone(local_tz).isoformat()
                except Exception:
                    continue
                if day < since:
                    continue  # authored before the window (rebased / cherry-picked): no phantom old days
                commits.append({
                    "author_kind": kind,
                    "oid": oid,
                    "short_oid": oid[:8],
                    "day": day,
                    "epoch_sec": ep_sec,
                    "committer_epoch": committer_ep,
                    "clock_ts": iso_ts,
                    "lanes": [lane],
                    "repos": [repo_name],
                    "repo_root": repo_root,
                    "subject": subj or "(empty subject)",
                })
    except Exception:
        fetch_ok = False  # timeout / spawn failure: never cache the partial or empty result

    if outcome is not None:
        outcome["ok"] = fetch_ok
    if cache is not None and fetch_ok:
        cache.put_repo_commits(repo_root, head_oid, commits)
    return commits


def load_git_worklog(gwl_run_dir: Optional[Path]) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str]]]:
    """Load baseline commits and repo_map from a git-worklog run directory."""
    if not gwl_run_dir or not gwl_run_dir.exists():
        return [], {}
    ledger_file = gwl_run_dir / "shareable" / "ledger.json"
    receipt_file = gwl_run_dir / "private" / "receipt.json"
    if not ledger_file.exists():
        return [], {}

    ledger = json.loads(ledger_file.read_text(encoding="utf-8"))
    sources_map: dict[str, tuple[str, str, str]] = {}
    repo_map: dict[str, tuple[str, str]] = {}

    if receipt_file.exists():
        receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
        for src in receipt.get("sources_locator", []):
            p = src.get("path", "").rstrip("/")
            lane = src.get("lane", "Unknown")
            rname = Path(p).name if p else src.get("source_id", "unknown")
            sources_map[src["source_id"]] = (lane, p, rname)
            if p:
                repo_map[p] = (lane, rname)

    occurrences = ledger.get("occurrences", [])
    commits: list[dict[str, Any]] = []
    for c in ledger.get("logical_commits", []):
        if is_internal_checkpoint_commit(c.get("subject", "")):
            continue
        oid = c.get("full_oid")
        if not isinstance(oid, str) or not FULL_OID.fullmatch(oid):
            continue
        rnames, rroots = [], []
        for idx in c.get("occurrence_idx", []):
            if 0 <= idx < len(occurrences):
                sid = occurrences[idx].get("source_id")
                if sid in sources_map:
                    _, rpath, rname = sources_map[sid]
                    rnames.append(rname)
                    if rpath:
                        rroots.append(rpath)
        day, ep_sec = _to_seoul_day_epoch(c.get("clock_ts", ""))
        if day == "unknown":
            day = c.get("bucket_day", "unknown")
        commits.append({
            "oid": oid,
            "short_oid": oid[:8],
            "day": day,
            "epoch_sec": ep_sec,
            "clock_ts": c.get("clock_ts", ""),
            "lanes": c.get("lanes", []),
            "repos": sorted(set(rnames)),
            "repo_root": rroots[0] if rroots else None,
            "subject": c.get("subject") or "(subject unavailable)",
        })

    return commits, repo_map


def load_episodes(wl_root: Optional[Path]) -> list[dict[str, Any]]:
    """Load optional outcome episodes from `<root>/records/episodes/*.json`."""
    if not wl_root:
        return []
    ep_dir = wl_root / "records" / "episodes"
    if not ep_dir.exists():
        return []
    episodes: list[dict[str, Any]] = []
    for p in sorted(ep_dir.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        ledger = d.get("ledger") or {}
        cost = ledger.get("cost") or {}
        if not isinstance(cost, dict):
            cost = {}
        d3 = {k: v for k, v in cost.items() if k.startswith("d3_") and isinstance(v, (int, float))}
        raw_text = json.dumps(d.get("outcome", "")) + " " + str(d.get("task", ""))
        shas = sorted(set(SHA_RE.findall(raw_text)))
        ts = d.get("created_at", "")
        day, ep_sec = _to_seoul_day_epoch(ts)
        oracle = ledger.get("oracle") or "none"
        oracle_scope = oracle
        if oracle == "outside_review":
            low_txt = raw_text.lower()
            if any(tok in low_txt for tok in ("codex", "claude", "hostile review", "re-review", "other_agent")):
                oracle_scope = "cross_session_review"
            else:
                oracle_scope = "outside_review"
        episodes.append({
            "episode_id": d.get("episode_id", p.stem),
            "day": day,
            "created_at": ts,
            "epoch_sec": ep_sec,
            "line": d.get("line") or ledger.get("lane") or "unspecified",
            "handoff_item": d.get("handoff_item"),
            "task": str(d.get("task", ""))[:220],
            "model": ledger.get("model") or "unspecified",
            "oracle": oracle,
            "oracle_scope": oracle_scope,
            "d3_burden": d3,
            "d3_reexplain": float(d3.get("d3_reexplain_requests", 0)),
            "d3_corrections": float(d3.get("d3_owner_corrections_after_delivery", 0)),
            "d3_blocked_hours": float(d3.get("d3_blocked_hours", 0)),
            "d3_manual_cmds": float(d3.get("d3_manual_command_requests", 0)),
            "shas": shas,
            "kind": "episode",
        })
    return episodes


def load_nocheat_verdicts(spool_path: Optional[Path]) -> list[dict[str, Any]]:
    """Read optional zero-coupling NoCheat verdict receipts (`nocheat_verdicts.jsonl`)."""
    if not spool_path or not spool_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with spool_path.open("r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(rec, dict) and rec.get("verdict"):
                    records.append(rec)
    except OSError:
        return []
    return records


# =============================================================================================
# Writer v3 (#330): harvest-side 6-gate EXACT resolver (DESIGN_WRITER_V3 section 2). Single pure authority:
# hook receipts never grant EXACT; `--legacy-receipt-fallback` (opt-in) keeps pre-cutover receipts apart.
# =============================================================================================
EXACT_TRANSCRIPT_TIER = "EXACT_TRANSCRIPT_OID"
# Fixed OS temp roots (never derived from $TMPDIR), compared case-folded.
TEMP_PATH_PREFIXES: tuple[str, ...] = (
    "/tmp/", "/private/tmp/", "/var/tmp/", "/private/var/tmp/", "/var/folders/", "/private/var/folders/",
)
_WINDOWS_TEMP_RE = re.compile(r"/appdata/local/temp/|^[a-z]:/windows/temp/")  # these go with "/tmp/" above
EXACT_WINDOW_SLACK_SEC = 15.0
_EV_OUTCOMES = (
    "malformed", "temp_repo", "no_repo", "oid_missing", "repo_mismatch", "oid_ambiguous",
    "outside_lifetime", "outside_call_window", "contest_only", "vetoed_conflict", "credited",
)


def _under_temp(path: Optional[str], prefixes: tuple[str, ...]) -> bool:
    if not path:
        return False
    p = str(path).replace("\\", "/").casefold()
    if not p.endswith("/"):
        p += "/"
    return any(p.startswith(pref.casefold()) for pref in prefixes) or (
        "/tmp/" in prefixes and bool(_WINDOWS_TEMP_RE.search(p)))


def gate1_outside_temp(paths: list[Optional[str]], prefixes: tuple[str, ...]) -> bool:
    """Gate 1: canonical R, git_dir, git_common_dir and evidence_cwd all lie outside the fixed temp roots."""
    return not any(_under_temp(p, prefixes) for p in paths)


def gate2_evidence_ok(ev: Any) -> bool:
    """Gate 2: paired non-error commit-creation evidence (failure gates applied by the harvester)."""
    return isinstance(ev, CommitEvidence) and ev.status == "ok"


def gate3_unique_in_repo(token: str, in_repo: list[str], git_resolved: Optional[str]) -> Optional[str]:
    """Gate 3: the token names exactly one commit of R. A full OID must equal a discovered commit; a prefix
    must match one discovered commit of R AND git's own object database must resolve it to that commit
    (an ambiguous or missing prefix abstains)."""
    if len(in_repo) != 1:
        return None
    oid = in_repo[0]
    if len(token) == 40:
        return oid if oid == token else None
    return oid if git_resolved == oid else None


def gate4_repo_match(ev_repo: Optional[str], commit_roots: set[str]) -> bool:
    """Gate 4: the evidence cwd (else session cwd) resolves to the canonical repo the commit lives in."""
    return ev_repo is not None and ev_repo in commit_roots


def gate5_window(ev: CommitEvidence, s: SessionRecord, committer_epoch: float,
                 slack: float = EXACT_WINDOW_SLACK_SEC) -> str:
    """Gate 5: committer epoch inside [start - 15 s, end + 15 s] and, when call timestamps exist, inside
    [call - 15 s, result + 15 s]. An unknown lifetime or commit time fails closed."""
    lo, hi = float(s.session_start_epoch or 0.0), float(s.session_end_epoch or 0.0)
    if lo <= 0 or hi <= 0 or committer_epoch <= 0:
        return "outside_lifetime"
    if not (lo - slack <= committer_epoch <= hi + slack):
        return "outside_lifetime"
    if ev.call_epoch > 0 and committer_epoch < ev.call_epoch - slack:
        return "outside_call_window"
    if ev.result_epoch > 0 and committer_epoch > ev.result_epoch + slack:
        return "outside_call_window"
    return "ok"


def gate6_unique(contest: set[str], sid: str) -> bool:
    """Gate 6: exactly one session (by session_id) claims the commit, counting failed/torn contest claims."""
    return contest == {sid}


@dataclass
class ExactContext:
    """Everything the resolver may know about git; pure callables so P1-P6 and the mutants run without git.

    commits: oid -> {"repo_root", "committer_epoch"}; oid_roots: oid -> canonical repos it was discovered in;
    resolve_repo(cwd) -> canonical R | None; prefix_resolve(R, tokens) -> {token: full oid | None} from git's
    object database; git_dirs(path) -> (git_dir, git_common_dir)."""
    commits: dict[str, dict[str, Any]]
    oid_roots: dict[str, set[str]]
    resolve_repo: Callable[[Optional[str]], Optional[str]]
    prefix_resolve: Callable[[str, list[str]], dict[str, Optional[str]]]
    git_dirs: Callable[[str], tuple[Optional[str], Optional[str]]]
    temp_prefixes: Optional[tuple[str, ...]] = None


def resolve_exact_v3(sessions: list[SessionRecord], ctx: ExactContext) -> dict[str, Any]:
    """The 6-gate EXACT decision (order-independent). Sets `exact_oids` on the records holding the credited
    evidence and returns {"exact": {oid: session_id}, "contested": oids with any claimant, "diag": {...}}.
    Every evidence item ends in exactly one outcome; `diag["conservation"]` checks that and uniqueness."""
    prefixes = ctx.temp_prefixes if ctx.temp_prefixes is not None else TEMP_PATH_PREFIXES
    outcomes = {k: 0 for k in _EV_OUTCOMES}
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {"ok": 0, "contest": 0}
    total = 0
    pref7: dict[str, list[str]] = {}
    for oid in ctx.commits:
        pref7.setdefault(oid[:7], []).append(oid)
    repo_cache: dict[Optional[str], Optional[str]] = {}
    dirs_cache: dict[str, tuple[Optional[str], Optional[str]]] = {}

    def _repo(cwd: Optional[str]) -> Optional[str]:
        if cwd not in repo_cache:
            repo_cache[cwd] = ctx.resolve_repo(cwd)
        return repo_cache[cwd]

    def _dirs(p: str) -> tuple[Optional[str], Optional[str]]:
        if p not in dirs_cache:
            dirs_cache[p] = ctx.git_dirs(p)
        return dirs_cache[p]

    # Pass A: gates 1, 2 (status recorded), 4 and the repo-scoped candidate list for gate 3
    staged: list[tuple[SessionRecord, CommitEvidence, str, list[str]]] = []
    for s in sessions:
        s.exact_oids = []
        for e in s.commit_evidence or []:
            total += 1
            if not isinstance(e, CommitEvidence) or not re.fullmatch(r"[0-9a-f]{7,40}", str(e.oid_token)):
                outcomes["malformed"] += 1
                continue
            by_kind[e.evidence_kind] = by_kind.get(e.evidence_kind, 0) + 1
            by_status[e.status] = by_status.get(e.status, 0) + 1
            cwd = e.evidence_cwd or s.cwd
            if _under_temp(cwd, prefixes):
                outcomes["temp_repo"] += 1
                continue
            repo = _repo(cwd)
            if repo is None:
                outcomes["no_repo"] += 1
                continue
            if not gate1_outside_temp([repo, *_dirs(repo), *(_dirs(cwd) if cwd else ())], prefixes):
                outcomes["temp_repo"] += 1
                continue
            tok = e.oid_token
            cands = [o for o in pref7.get(tok[:7], []) if o.startswith(tok)]
            if not cands:
                outcomes["oid_missing"] += 1
                continue
            in_repo = [o for o in cands if gate4_repo_match(repo, ctx.oid_roots.get(o, set()))]
            if not in_repo:
                outcomes["repo_mismatch"] += 1
                continue
            staged.append((s, e, repo, in_repo))

    # Gate 3: one batched object-database lookup per repo for the abbreviated tokens
    need: dict[str, set[str]] = {}
    for _, e, repo, _ in staged:
        if len(e.oid_token) < 40:
            need.setdefault(repo, set()).add(e.oid_token)
    git_res: dict[tuple[str, str], Optional[str]] = {}
    for repo, toks in need.items():
        for t, full in (ctx.prefix_resolve(repo, sorted(toks)) or {}).items():
            git_res[(repo, t)] = full

    # Gates 3 and 5; contest / credit sets for gate 6
    contest: dict[str, set[str]] = {}
    credit: dict[str, dict[str, list[SessionRecord]]] = {}
    passed: list[tuple[SessionRecord, CommitEvidence, str]] = []
    for s, e, repo, in_repo in staged:
        oid = gate3_unique_in_repo(e.oid_token, in_repo, git_res.get((repo, e.oid_token)))
        if oid is None:
            outcomes["oid_ambiguous"] += 1
            continue
        try:
            cep = float((ctx.commits.get(oid) or {}).get("committer_epoch") or 0.0)
        except (TypeError, ValueError):
            cep = 0.0
        w = gate5_window(e, s, cep)
        if w != "ok":
            outcomes[w] += 1
            continue
        contest.setdefault(oid, set()).add(s.session_id)
        if gate2_evidence_ok(e):
            recs = credit.setdefault(oid, {}).setdefault(s.session_id, [])
            if all(r is not s for r in recs):
                recs.append(s)
        passed.append((s, e, oid))

    # Gate 6: credit iff the contest set is exactly {S} and S holds passing ok evidence
    exact: dict[str, str] = {}
    vetoed = 0
    winners_by_oid: dict[str, set[str]] = {}
    for oid, who in contest.items():
        winners = sorted(sid for sid in credit.get(oid, {}) if gate6_unique(who, sid))
        if winners:
            winners_by_oid[oid] = set(winners)
            exact[oid] = winners[0]
            for sid in winners:
                for r in credit[oid][sid]:
                    if oid not in r.exact_oids:
                        r.exact_oids.append(oid)
        elif len(who) > 1:
            vetoed += 1
    for s, e, oid in passed:
        if not gate2_evidence_ok(e):
            outcomes["contest_only"] += 1
        elif s.session_id in winners_by_oid.get(oid, set()):
            outcomes["credited"] += 1
        else:
            outcomes["vetoed_conflict"] += 1
    for s in sessions:
        s.exact_oids.sort()

    owners: dict[str, set[str]] = {}
    for s in sessions:
        for o in s.exact_oids:
            owners.setdefault(o, set()).add(s.session_id)
    conservation = {
        "evidence_outcomes_sum": sum(outcomes.values()) == total,
        "exact_single_owner": all(len(v) == 1 for v in owners.values()),
        "exact_matches_records": set(owners) == set(exact),
    }
    conservation["ok"] = all(conservation.values())
    diag = {
        "evidence_total": total,
        "evidence_by_status": by_status,
        "evidence_by_kind": dict(sorted(by_kind.items())),
        "outcomes": outcomes,
        "exact_commits": len(exact),
        "vetoed_commits": vetoed,
        "sessions_with_evidence": len({s.session_id for s in sessions if s.commit_evidence}),
        "sessions_with_exact": len(set(exact.values())),
        "conservation": conservation,
    }
    return {"exact": exact, "contested": set(contest), "diag": diag}


def _prefix_resolver(memo: Optional[GitMemo]) -> Callable[[str, list[str]], dict[str, Optional[str]]]:
    """`_git_prefix_resolve` that asks only for tokens not yet looked up in the same object database. A new object
    can complete or blur any prefix, so one new loose object or pack forgets the repository's answers."""
    if memo is None:
        return _git_prefix_resolve

    def _resolve(repo_root: str, tokens: list[str]) -> dict[str, Optional[str]]:
        state = gitmemo.objects_state(repo_root)
        row = memo.get(repo_root, "prefix") if state else None
        known: dict[str, Optional[str]] = row[1] if row and row[0] == state else {}
        ask = [t for t in tokens if t not in known]
        if ask:
            got = _git_prefix_resolve(repo_root, ask)
            if state and any(got.values()):  # all None can also mean that git did not answer
                memo.put(repo_root, "prefix", "", [state, {**known, **got}])
            known = {**known, **got}
        return {t: known[t] for t in tokens}
    return _resolve


def _git_dirs_lookup(memo: Optional[GitMemo]) -> Callable[[str], tuple[Optional[str], Optional[str]]]:
    if memo is None:
        return _git_dirs

    def _lookup(path: str) -> tuple[Optional[str], Optional[str]]:
        anchor = gitmemo.worktree_anchor(path) if path and os.path.isdir(path) else None
        row = memo.get(path, "git_dirs") if anchor else None
        if row and row[0] == anchor:
            return (row[1], row[2])
        got = _git_dirs(path)
        if anchor and got[0]:
            memo.put(path, "git_dirs", "", [anchor, *got])
        return got
    return _lookup


def _git_prefix_resolve(repo_root: str, tokens: list[str]) -> dict[str, Optional[str]]:
    """{token: full commit OID | None} via one read-only `git cat-file --batch-check` per repo. Whole object
    database, every object type: `ambiguous`, `missing`, a non-commit object or any git failure gives None."""
    out: dict[str, Optional[str]] = {t: None for t in tokens}
    if not tokens or not os.path.isdir(repo_root):
        return out
    good = [t for t in tokens if re.fullmatch(r"[0-9a-f]{4,40}", t)]
    if not good:
        return out
    try:
        p = _git_run(["git", "--no-optional-locks", "-C", repo_root, "cat-file", "--batch-check"],
                     input="".join(t + "\n" for t in good), capture_output=True, text=True, timeout=20,
                     check=False)
    except Exception:
        return out
    if p.returncode != 0:
        return out
    lines = p.stdout.split("\n")
    for t, line in zip(good, lines):
        parts = line.split()
        if len(parts) == 3 and parts[1] == "commit" and re.fullmatch(r"[0-9a-f]{40}", parts[0]) \
                and parts[0].startswith(t):
            out[t] = parts[0]
    return out


def _git_dirs(path: str) -> tuple[Optional[str], Optional[str]]:
    """(absolute git_dir, absolute git_common_dir) of `path`, read-only; (None, None) when unknown."""
    if not path or not os.path.isdir(path):
        return (None, None)
    try:
        p = _git_run(["git", "--no-optional-locks", "-C", path, "rev-parse", "--path-format=absolute",
                      "--git-dir", "--git-common-dir"], capture_output=True, text=True, timeout=5, check=False)
    except Exception:
        return (None, None)
    lines = [ln.strip() for ln in p.stdout.split("\n") if ln.strip()] if p.returncode == 0 else []
    if len(lines) != 2:
        return (None, None)
    return (lines[0], lines[1])


def _evidence_repo_resolver(all_repos: dict[str, tuple[str, str]]) -> Callable[[Optional[str]], Optional[str]]:
    """cwd -> canonical repo root, rejecting container-prefix hijacks: when the nearest live `.git` above the
    cwd belongs to another repository than the one the path prefix names, the evidence has no repo."""
    def _resolve(cwd: Optional[str]) -> Optional[str]:
        if not cwd:
            return None
        root = resolve_cwd_to_repo(cwd, None, all_repos)[0]
        if root is None:
            return None
        if path_flavour(cwd) is os.path and os.path.isdir(cwd):
            p = Path(cwd)
            for anc in (p, *p.parents):
                g = anc / ".git"
                if os.path.isdir(g):
                    owner = str(anc)
                elif os.path.isfile(g):
                    owner = _resolve_main_from_git_file(g) or str(anc)
                else:
                    continue
                if os.path.realpath(owner) != os.path.realpath(root):
                    return None
                break
        return root
    return _resolve


def _recover_rewrites(receipts, sessions_by_id, commits, oid_roots, occupied, contested):
    """Match only within a repo with a missing original and a harvested owner.

    Keep all claims and live OIDs in each window so ambiguity can veto a match.
    One OID shared across clones must still have just one claimant.
    """
    groups = {}
    for row in receipts:
        root = row.get("repo_root")
        if isinstance(root, str) and root:
            groups.setdefault(root, []).append(row)
    exact = {(s.provider, s.session_id) for records in sessions_by_id.values()
             for s in records if s.exact_oids or s.provenance_oids}
    claims = {}
    for root, rows in groups.items():
        if not any(r.get("patch_id") and str(r.get("commit_oid", "")).lower() not in commits
                   and str(r.get("session_id", "")) in sessions_by_id for r in rows):
            continue
        live = []
        for oid, roots in oid_roots.items():
            if root not in roots:
                continue
            pid = commits[oid].get("patch_id") or compute_commit_patch_id(root, oid)
            live.append(dict(oid=oid, repo_root=root, patch_id=pid))
        result = match_rewritten_receipts(rows, live, exact)
        for match in result["matches"]:
            oid = match["commit_oid"]
            if oid in occupied or oid in contested or match["original_oid"] in commits:
                continue
            claims.setdefault(oid, []).append((root, match))
    for oid, matches in claims.items():
        if len(matches) != 1:
            continue
        root, match = matches[0]
        owners = [s for s in sessions_by_id.get(match["session_id"], ())
                  if s.provider == match["provider"] and s.canonical_repo_root == root]
        same_day = [s for s in owners if s.day == commits[oid]["day"]]
        targets = same_day or owners
        if len(targets) == 1:
            targets[0].patch_id_oids.append(oid)
            occupied.add(oid)


def build_observatory_ir(
    sessions: list[SessionRecord],
    commits: list[dict[str, Any]],
    episodes: list[dict[str, Any]],
    repo_map: dict[str, tuple[str, str]],
    harvest_stats: dict[str, Any],
    cache_db: Optional[Path] = None,
    workspace_ctx: Optional[dict[str, Any]] = None,
    handoffs: Optional[list[dict[str, Any]]] = None,
    provenance_records: Optional[list[dict[str, Any]]] = None,
    extra_scan_roots: Optional[list[Path]] = None,
    discover_repos: bool = True,
    compute_survival: Optional[bool] = None,
    nocheat_verdicts: Optional[list[dict[str, Any]]] = None,
    as_of_epoch: Optional[float] = None,
    legacy_receipt_fallback: bool = False,
    legacy_cutover_epoch: Optional[float] = None,
    review_metadata: Optional[Path] = None,
) -> dict[str, Any]:
    """Perform full local Git discovery + 3-way attribution join with 4-tier classification.

    EXACT comes only from harvested transcript evidence (writer v3 6-gate resolver). Hook provenance rows are
    hints (repo discovery + diagnostics). `legacy_receipt_fallback=True` (opt-in, needs `legacy_cutover_epoch`)
    additionally keeps pre-cutover, non-temp, stdout-proven receipts for commits no transcript claims, as
    EXACT_HOOK_OID under the separate `LEGACY_HOOK_EXACT` stage / `legacy_hook_exact` count."""
    if legacy_receipt_fallback and legacy_cutover_epoch is None:
        raise ValueError("legacy_receipt_fallback requires legacy_cutover_epoch (the hook cutover time)")
    # A provider placeholder id (MODEL_PLACEHOLDER_M<n>) is not a model: count its tokens under the
    # provider's unknown-model name. Records from a harvest cache written before the parser fix still carry it.
    for s in sessions:
        if is_placeholder_model(s.model):
            s.model = unknown_model_for(s.provider)
    given_up.clear()
    memo: Optional[GitMemo] = None
    memo_config = ""
    if cache_db:
        IncrementalCache(cache_db).close()  # creates the file 0600 and its `meta` table
        memo = GitMemo(cache_db)
        try:
            version = _git_run(["git", "--no-optional-locks", "--version"], capture_output=True, text=True, timeout=5,
                               check=True).stdout
            memo_config = gitmemo.user_config_state(version)
        except (OSError, subprocess.SubprocessError):
            pass  # unknown Git: diffs are not remembered
    # Merge optional workspace-manager worktree paths + provenance repo paths into full repo_map if enabled
    all_repos = dict(repo_map)
    if discover_repos:
        extra_paths = list((workspace_ctx or {}).get("worktree_paths", []))
        for pr in provenance_records or []:
            if pr.get("repo_root"):
                extra_paths.append(str(pr["repo_root"]))
            if pr.get("worktree_path"):
                extra_paths.append(str(pr["worktree_path"]))
        default_roots = _config_scan_roots()
        if extra_scan_roots:
            default_roots.extend(extra_scan_roots)
        all_repos = discover_local_git_repos(all_repos, scan_roots=default_roots, extra_paths=extra_paths)

    # First resolve each session's cwd -> canonical_repo_root (memoized)
    cwd_cache: dict[tuple[Optional[str], Optional[str]], tuple[Optional[str], Optional[str], Optional[str]]] = {}
    for s in sessions:
        key = (s.cwd, s.git_origin_url)
        if key not in cwd_cache:
            res = resolve_cwd_to_repo(s.cwd, s.git_origin_url, all_repos)
            if res[0] and res[0] not in all_repos:
                all_repos[res[0]] = (res[1] or "Projects", res[2] or Path(res[0]).name)
            cwd_cache[key] = res
        rroot, lane, rname = cwd_cache[key]
        s.attribution_basis = None
        s.canonical_repo_root = rroot
        s.lane = lane or s.lane or ("Non-Git" if rroot is None else "Projects")
        s.repo_name = rname

    # Hub cwd: a session opened in a directory that holds nested repos (a monorepo root with nested clones, a
    # directory of lanes) is attributed to the nested repo its tool calls touched, by strict majority.
    repo_probe: dict[str, bool] = {}

    def _is_repo(p: str) -> bool:
        hit = repo_probe.get(p)
        if hit is None:
            hit = p in all_repos or os.path.exists(os.path.join(p, ".git"))
            repo_probe[p] = hit
        return hit

    # Review r1 B1/M4: every D-B decision looks at REAL paths too, so a symlink alias can neither smuggle a target
    # into an agent-config repo or a temp fixture nor hide that a cwd sits inside a git work tree.
    agent_real = tuple(os.path.realpath(x) for x in agent_config_prefixes())
    temp_real = tuple(os.path.realpath(x) for x in TEMP_PATH_PREFIXES if x)
    real_cache: dict[str, str] = {}

    def _real(p: str) -> str:
        r = real_cache.get(p)
        if r is None:
            r = os.path.realpath(p) if path_flavour(p) is os.path else p
            real_cache[p] = r
        return r

    def _real_agent_config(p: str) -> bool:
        if path_flavour(p) is not os.path:
            return False
        r = _real(p)
        return any(path_within(r, x) for x in agent_real) or any(
            path_within(os.path.normpath(p), os.path.normpath(x)) for x in agent_config_prefixes())

    def _real_temp(p: str) -> bool:
        return path_flavour(p) is os.path and any(path_within(_real(p), x) for x in temp_real)

    hub_moved: set[str] = set()
    hub_moved_records: set[int] = set()
    hub_records = 0
    hub_targets: set[str] = set()
    for s in sessions:
        if not s.cwd or not s.tool_path_counts:
            continue
        nested = infer_hub_repo(s.cwd, s.tool_path_counts, _is_repo)
        if not nested or nested == s.canonical_repo_root:
            continue
        if _real_agent_config(nested):
            continue  # rc5: never resolve into an agent-config repo (~/.claude, ~/.codex, ~/.gemini), by real path
        if nested not in all_repos:
            all_repos[nested] = (s.lane if s.lane and s.lane != "Non-Git" else "Projects", Path(nested).name)
        s.canonical_repo_root = nested
        s.lane, s.repo_name = all_repos[nested]
        hub_records += 1
        hub_moved.add(s.session_id)
        hub_moved_records.add(id(s))
        hub_targets.add(nested)

    # rc5 (D-B): second pass for records the nested rule left alone and whose cwd is a HUB (inside no git work
    # tree, e.g. $HOME): one repo OUTSIDE the cwd, never an agent-config repo (~/.claude, ~/.codex, ~/.gemini).
    # Fail closed on a tie / weak split.
    repo_of_cache: dict[str, Optional[str]] = {}
    canon_cache: dict[str, str] = {}

    def _canonical(root: str) -> str:
        # A linked worktree (`.git` is a file) or a repo below a container prefix resolves exactly as a cwd does,
        # so a target is always the canonical root the evidence resolver and gate 4 use (never a worktree path).
        hit = canon_cache.get(root)
        if hit is None:
            base = _real(root)  # review r1: an alias resolves to the repo it points at
            hit = resolve_cwd_to_repo(base, None, all_repos)[0]
            if hit is None:
                g = Path(base) / ".git"
                hit = (_resolve_main_from_git_file(g) if os.path.isfile(g) else None) or base
            canon_cache[root] = hit
        return hit

    def _repo_of(p: str) -> Optional[str]:
        raw = _repo_of_raw(p)
        if not raw or _real_agent_config(raw) or _real_temp(raw):
            return None  # agent config / temp fixture (by real path): votes "none", never a target
        hit = _canonical(raw)
        return None if (_real_agent_config(hit) or _real_temp(hit)) else hit

    def _repo_of_raw(p: str) -> Optional[str]:
        chain: list[str] = []
        cur, hit = p, None
        while True:
            if cur in repo_of_cache:
                hit = repo_of_cache[cur]
                break
            chain.append(cur)
            if _is_repo(cur):
                hit = cur
                break
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        for c in chain:
            repo_of_cache[c] = hit
        return hit

    wt_cache: dict[str, bool] = {}

    def _cwd_in_work_tree(cwd: str) -> bool:
        # A live `.git` (dir, or file for a linked worktree) at or above the cwd: the session started inside a
        # git work tree, so it is not a hub session.
        # Review r1 M4: both the path as written and its real path are walked (a symlinked cwd into a work tree is
        # still inside it).
        hit = wt_cache.get(cwd)
        if hit is None:
            hit = False
            if path_flavour(cwd) is os.path:
                for start in dict.fromkeys((os.path.normpath(cwd), _real(cwd))):
                    cur = start
                    while not hit:
                        if os.path.exists(os.path.join(cur, ".git")):
                            hit = True
                            break
                        parent = os.path.dirname(cur)
                        if parent == cur:
                            break
                        cur = parent
            wt_cache[cwd] = hit
        return hit

    out_moved: set[str] = set()
    out_records = 0
    out_abstained = 0
    out_not_hub = 0
    out_targets: set[str] = set()
    excluded = agent_config_prefixes()
    for s in sessions:
        if not s.cwd or not s.tool_path_counts or id(s) in hub_moved_records:
            continue
        # rc5 scope (spec: "sessions started in a hub folder"): only a cwd inside NO git work tree qualifies.
        if s.canonical_repo_root is not None or _cwd_in_work_tree(s.cwd):
            out_not_hub += 1
            continue
        target = infer_outside_repo(s.cwd, s.canonical_repo_root, s.tool_path_counts, _repo_of,
                                    temp_prefixes=TEMP_PATH_PREFIXES, excluded_prefixes=excluded)
        if not target:
            # an abstention is counted only when some outside repo got votes (a real split or tie)
            if any(not path_within(path_flavour(s.cwd).normpath(p), path_flavour(s.cwd).normpath(s.cwd))
                   and _repo_of(p) not in (None, s.canonical_repo_root) for p in s.tool_path_counts if p):
                out_abstained += 1
            continue
        # The existing vote test includes excluded and non-repo paths in its
        # denominator. Rank the raw roots only after that stricter test passes.
        raw_roots = {_repo_of_raw(p) for p in s.tool_path_counts if p and _repo_of(p)}
        inferred = infer_cross_cwd_repos(s.cwd, s.tool_path_counts, raw_roots)
        primary = inferred["primary_inferred_root"]
        if not primary or inferred["tie_broken"] or _repo_of(primary) != target:
            out_abstained += 1
            continue
        s.attribution_basis = inferred["attribution_basis"]
        if target not in all_repos:
            all_repos[target] = (s.lane if s.lane and s.lane != "Non-Git" else "Projects", Path(target).name)
        s.canonical_repo_root = target
        s.lane, s.repo_name = all_repos[target]
        out_records += 1
        out_moved.add(s.session_id)
        out_targets.add(target)
    hub_inference = {"records_reassigned": hub_records, "sessions_reassigned": len(hub_moved),
                     "distinct_target_repos": len(hub_targets),
                     "outside_records_reassigned": out_records, "outside_sessions_reassigned": len(out_moved),
                     "outside_distinct_target_repos": len(out_targets), "outside_abstained": out_abstained,
                     "outside_skipped_not_hub": out_not_hub,
                     "outside_min_share": HUB_OUTSIDE_MIN_SHARE, "outside_min_votes": HUB_OUTSIDE_MIN_VOTES}

    # Collect commits from all discovered local Git repositories & merge with git-worklog commits
    commits_by_oid: dict[str, dict[str, Any]] = {
        c["oid"]: dict(c) for c in commits if not is_internal_checkpoint_commit(c.get("subject", ""))
    }
    # Every canonical repo a commit was discovered in (gate 4); a commit can live in several clones.
    oid_roots: dict[str, set[str]] = {}
    for c in commits_by_oid.values():
        if c.get("repo_root"):
            oid_roots.setdefault(c["oid"], set()).add(str(c["repo_root"]))
    eff_author_allow = _config_author_allow()
    eff_bot_authors = _config_bot_authors()
    # rc5 (D-A): the allow-list is resolved per repo (env list / opt-out / the repo's own git identities); a repo
    # with no identity is counted UNFILTERED and said so. Only counts by source leave this function.
    repo_sources: dict[str, int] = {}
    auto_identities: set[str] = set()
    filtered_roots: set[str] = set()
    repo_allow: dict[str, list[str]] = {}
    enumeration_failed: set[str] = set()
    fetched_oids: set[str] = set()
    probes: dict[str, Optional[tuple[str, list[str]]]] = {}
    if discover_repos and all_repos:
        cache = IncrementalCache(cache_db) if cache_db else None
        # Sorted, so the scalar `repo_root` of a commit present in several clones does not depend on the
        # discovery order (every clone is still indexed through `oid_roots`).
        fetch_roots = sorted(all_repos)
        probe_states = _probe_repos_status(fetch_roots, memo)
        probes = {r: p for r, (p, _st) in probe_states.items()}
        try:
            for rroot in fetch_roots:
                lane, rname = all_repos[rroot]
                if probe_states.get(rroot, (None, ""))[1] == "failed":
                    enumeration_failed.add(rroot)  # review r3: git did not answer -> unknown, not empty
                    continue
                if not probes.get(rroot):
                    continue  # not a readable repo: nothing fetched, no filter source to report
                r_allow, r_src = _config_resolve_author_allow(rroot)
                repo_sources[r_src] = repo_sources.get(r_src, 0) + 1
                if r_src == "git_config_auto":
                    auto_identities.update(p for p in r_allow if "@" in p and p not in _DEFAULT_BOTS)
                if r_allow:
                    filtered_roots.add(rroot)
                    repo_allow[rroot] = r_allow
                fetch_outcome: dict[str, Any] = {}
                fetched_rows = _fetch_repo_commits_cached(rroot, lane, rname, cache, probe=probes.get(rroot),
                                                          author_allow=r_allow, bot_patterns=eff_bot_authors,
                                                          outcome=fetch_outcome)
                if not fetch_outcome.get("ok"):
                    enumeration_failed.add(rroot)  # review r3: a failed `git log` is never "0 commits"
                for rc in fetched_rows:
                    oid = rc["oid"]
                    fetched_oids.add(oid)
                    oid_roots.setdefault(oid, set()).add(rroot)
                    if oid in commits_by_oid:
                        # Enrich missing subject / repo_root on existing gwl commit
                        ex = commits_by_oid[oid]
                        if ex.get("subject") == "(subject unavailable)":
                            ex["subject"] = rc["subject"]
                        if not ex.get("repo_root"):
                            ex["repo_root"] = rroot
                        if rname not in ex["repos"]:
                            ex["repos"].append(rname)
                        if "author_kind" not in ex and rc.get("author_kind"):
                            ex["author_kind"] = rc["author_kind"]
                    else:
                        commits_by_oid[oid] = rc
        finally:
            if cache:
                cache.close()
    # Review r1 M3: baseline (git-worklog) commits the filtered enumeration did not return are checked by their
    # author email in a filtered repo that holds them: another author -> dropped; owner / bot -> kept; no such
    # repo or no answer from git -> kept but counted UNVERIFIED, which makes the build PARTIAL (never silent).
    # Review r2 M3: this runs whether or not any repo was readable (a missing / unmounted checkout leaves
    # `filtered_roots` empty, and its retained baselines must still be counted). Rows the caller already classified
    # with the same fetch (`author_kind` owner / bot) are verified; git-worklog's loader never sets that field.
    # An explicit opt-out is already loudly UNFILTERED and is not re-counted.
    baseline_dropped = 0
    unverified_baseline = 0
    if not _config_author_allow_opt_out():
        leftovers = [o for o in commits_by_oid if o not in fetched_oids
                     and commits_by_oid[o].get("author_kind") not in ("owner", "bot")]
        by_repo: dict[str, list[str]] = {}
        for o in leftovers:
            roots = sorted(r for r in oid_roots.get(o, ()) if r in filtered_roots)
            if roots:
                by_repo.setdefault(roots[0], []).append(o)
        verdict: dict[str, str] = {}
        for rroot, oids in by_repo.items():
            for o, email in _baseline_author_emails(rroot, oids).items():
                if author_matches("", email, eff_bot_authors):
                    verdict[o] = "bot"
                elif author_matches("", email, repo_allow.get(rroot, [])):
                    verdict[o] = "owner"
                else:
                    verdict[o] = "external"
        for o in leftovers:
            v = verdict.get(o)
            if v == "external":
                commits_by_oid.pop(o, None)
                oid_roots.pop(o, None)
                baseline_dropped += 1
            elif v:
                commits_by_oid[o].setdefault("author_kind", v)
            else:
                unverified_baseline += 1
    for oid, roots in oid_roots.items():
        if oid in commits_by_oid and len(roots) > 1:
            commits_by_oid[oid]["repo_roots"] = sorted(roots)
    author_filter = author_filter_summary(repo_sources, env_patterns=len(eff_author_allow),
                                          auto_identities=len(auto_identities), bot_patterns=len(eff_bot_authors),
                                          unverified_baseline=unverified_baseline,
                                          enumeration_failed=len(enumeration_failed))
    author_filter["unfiltered_baseline_commits"] = unverified_baseline
    author_filter["baseline_dropped_by_author"] = baseline_dropped

    all_commits = list(commits_by_oid.values())

    # Index commits by OID prefix, repo-scoped prefix, rebase signature, and sorted epoch
    commits_by_prefix: dict[str, str] = {}
    commits_by_repo_prefix: dict[tuple[str, str], str] = {}
    repo_epoch_index: dict[str, tuple[list[float], list[str]]] = {}
    tmp_by_repo: dict[str, list[tuple[float, str]]] = {}

    for c in all_commits:
        oid = c["oid"]
        # Every clone the commit was discovered in, not only the scalar repo_root (a session working in the
        # second clone must still see the commit in its own SHA_META / TIME_WINDOW index).
        c_roots = sorted(oid_roots.get(oid) or ({c["repo_root"]} if c.get("repo_root") else set()))
        ep_sec = float(c.get("epoch_sec") or 0.0)
        for plen in (7, 8, 10):
            pref = oid[:plen]
            commits_by_prefix[pref] = oid
            for rroot in c_roots:
                commits_by_repo_prefix[(rroot, pref)] = oid
        if ep_sec > 0:
            for rroot in c_roots:
                tmp_by_repo.setdefault(rroot, []).append((ep_sec, oid))

    for rroot, pairs in tmp_by_repo.items():
        pairs.sort(key=lambda x: x[0])
        repo_epoch_index[rroot] = ([p[0] for p in pairs], [p[1] for p in pairs])

    all_outcomes = list(episodes) + list(handoffs or [])
    outcomes_by_line_day: dict[tuple[str, str], list[dict[str, Any]]] = {}
    outcomes_by_sha: dict[str, list[str]] = {}
    for ep in all_outcomes:
        outcomes_by_line_day.setdefault((ep["line"].lower(), ep["day"]), []).append(ep)
        for sha in ep.get("shas", []):
            full = commits_by_prefix.get(sha[:8]) or commits_by_prefix.get(sha[:7]) or sha
            outcomes_by_sha.setdefault(full, []).append(ep["episode_id"])

    # Pass 1: Resolve 1:1 Hook Provenance Spool & Verified Transcript OIDs (exclusive claims)
    exclusively_claimed_oids: set[str] = set()
    sessions_by_id: dict[str, list[SessionRecord]] = {}
    sessions_by_repo: dict[str, list[SessionRecord]] = {}
    for s in sessions:
        s.provenance_oids = []
        s.patch_id_oids = []
        s.causality_tier = "NONE"
        if s.session_id:
            sessions_by_id.setdefault(s.session_id, []).append(s)
        if s.canonical_repo_root:
            sessions_by_repo.setdefault(s.canonical_repo_root, []).append(s)

    # Writer v3: harvest-side EXACT is the single authority, resolved before every other tier.
    v3 = resolve_exact_v3(sessions, ExactContext(
        commits=commits_by_oid, oid_roots=oid_roots, resolve_repo=_evidence_repo_resolver(all_repos),
        prefix_resolve=_prefix_resolver(memo), git_dirs=_git_dirs_lookup(memo)))
    transcript_exact: dict[str, str] = v3["exact"]
    exclusively_claimed_oids.update(transcript_exact)
    imported_oids: set[str] = set()
    for s in sessions:
        if s.imported_commits and s.imported_commit_link != "TIME_WINDOW_HEURISTIC":
            imported_oids.update(s.imported_commits)
    exclusively_claimed_oids.update(imported_oids)
    tad: dict[str, Any] = v3["diag"]
    harvest_diag: dict[str, int] = {}
    for s in sessions:
        for k, v in (s.evidence_diag or {}).items():
            harvest_diag[k] = harvest_diag.get(k, 0) + int(v)
    tad["harvest_diag"] = dict(sorted(harvest_diag.items()))

    # Hook provenance rows are hints only (repo discovery above + these diagnostics); they never grant EXACT.
    hints = {"hook_rows_total": len(provenance_records or []), "hint_no_oid": 0, "hint_oid_not_discovered": 0,
             "hint_agrees_exact": 0, "legacy_vs_transcript_conflict": 0, "hint_only": 0}
    legacy = {"enabled": bool(legacy_receipt_fallback), "cutover_epoch": legacy_cutover_epoch,
              "legacy_hook_exact": 0, "skipped_post_cutover": 0, "skipped_temp": 0,
              "skipped_transcript_claimed": 0, "skipped_contested_receipt": 0}
    receipt_claims: list[tuple[str, float, list[SessionRecord], list[str]]] = []
    oid_claimants: dict[str, set[str]] = {}
    # reader330d Fix 1 (legacy path only): every stdout_oid row in the ledger, rejected ones included; two
    # distinct OIDs sharing their first 7 hex digits cannot be told apart from the printed prefix, so neither
    # becomes EXACT (append-only ledger: every prefix match was written or is already present).
    stdout_prefix_oids: dict[str, set[str]] = {}
    if legacy_receipt_fallback:
        for pr in provenance_records or []:
            o = str(pr.get("commit_oid") or "").lower()
            if str(pr.get("oid_source") or "") == "stdout_oid" and len(o) >= 7:
                stdout_prefix_oids.setdefault(o[:7], set()).add(o)
    for pr in provenance_records or []:
        raw_oid = str(pr.get("commit_oid") or "")
        pr_repo = str(pr.get("repo_root") or "").rstrip("/")
        oid_src = str(pr.get("oid_source") or "")
        r_sid = str(pr.get("session_id") or "")
        if not raw_oid:
            hints["hint_no_oid"] += 1
            continue
        if raw_oid not in commits_by_oid:
            hints["hint_oid_not_discovered"] += 1
            continue
        owner = transcript_exact.get(raw_oid)
        if owner is not None and r_sid == owner:
            hints["hint_agrees_exact"] += 1
        elif owner is not None and r_sid:
            hints["legacy_vs_transcript_conflict"] += 1  # transcript proof wins
        else:
            hints["hint_only"] += 1
        if not legacy_receipt_fallback:
            continue
        # Legacy fallback (opt-in): only receipts that PROVE the OID from the git command's own stdout, the
        # ORIGINAL full OID among collected commits (v2.2.4), recorded before the cutover, outside temp roots,
        # for a commit no transcript evidence contests.
        if pr.get("ambiguous") is True or oid_src != "stdout_oid":
            continue
        try:
            pr_ep = float(pr.get("epoch_sec") or 0.0)
        except (TypeError, ValueError):
            pr_ep = 0.0
        if pr_ep <= 0 or pr_ep >= float(legacy_cutover_epoch or 0.0):
            legacy["skipped_post_cutover"] += 1
            continue
        if _under_temp(pr_repo, TEMP_PATH_PREFIXES) or _under_temp(str(pr.get("worktree_path") or ""),
                                                                   TEMP_PATH_PREFIXES):
            legacy["skipped_temp"] += 1
            continue
        if raw_oid in v3["contested"]:
            legacy["skipped_transcript_claimed"] += 1
            continue
        matched_oids: list[str] = [raw_oid]

        # Exact hook attribution requires a direct session_id match; unmatched receipts
        # fall through to TIME_WINDOW_HEURISTIC rather than claiming EXACT_HOOK_OID.
        sid = str(pr.get("session_id") or "")
        # reader330d Fix 2 subset (rows the legacy path can accept): a non-canonical provider spelling is never
        # trimmed into a trusted identity, and a git hook has no agent stdout. A rejected row (like a Fix 1
        # collision) is never positive evidence but still claims its session, so it vetoes a different
        # session's credit for the same OID.
        # Legacy recorder rows may lack the provider field (never synthesized); a PRESENT provider must be canonical.
        prov = pr.get("provider")
        reject = None
        if len(stdout_prefix_oids.get(raw_oid.lower()[:7], ())) > 1:
            reject = "stdout_prefix_collision"
        elif "provider" in pr and (not isinstance(prov, str) or not _CANON_PROVIDER_RE.fullmatch(prov)):
            reject = "bad_provider"
        elif prov == "git-hook":
            reject = "source_provider_mismatch"
        if reject:
            legacy[f"rejected_{reject}"] = legacy.get(f"rejected_{reject}", 0) + 1
            if sid:
                oid_claimants.setdefault(raw_oid, set()).add(sid)
            continue
        pr_epoch = float(pr.get("epoch_sec") or 0.0)
        targets = list(sessions_by_id.get(sid, [])) if sid else []
        # A claim by a session we did not harvest still contests the OID (two claimants cannot
        # both be exact), so it is registered before the "no collected session" skip.
        if sid:
            for moid in matched_oids:
                oid_claimants.setdefault(moid, set()).add(sid)
        if not targets:
            continue
        receipt_claims.append((pr_repo, pr_epoch, targets, matched_oids))

    # Two different sessions both claiming the same commit as EXACT cannot both be right:
    # demote both (the commit falls back to heuristic stages instead of being double-counted).
    contested_oids = {o for o, who in oid_claimants.items() if len(who) > 1}
    legacy_oids: set[str] = set()
    for pr_repo, pr_epoch, targets, matched_oids in receipt_claims:
        for moid in matched_oids:
            if moid in contested_oids:
                legacy["skipped_contested_receipt"] += 1
                continue
            legacy_oids.add(moid)
            c_day = commits_by_oid[moid]["day"]
            day_matches = [t for t in targets if t.day == c_day]
            chosen = day_matches if day_matches else [min(targets, key=lambda t: abs((t.epoch_sec or 0.0) - pr_epoch))]
            for t in chosen:
                if moid not in t.provenance_oids:
                    t.provenance_oids.append(moid)
                if not t.canonical_repo_root and pr_repo:
                    t.canonical_repo_root = pr_repo
                    lane, rname = all_repos.get(pr_repo, ("Projects", Path(pr_repo).name))
                    t.lane = lane
                    t.repo_name = rname
            exclusively_claimed_oids.add(moid)
    legacy["legacy_hook_exact"] = len(legacy_oids)
    _recover_rewrites(provenance_records or [], sessions_by_id, commits_by_oid, oid_roots,
                      exclusively_claimed_oids, v3["contested"])
    tad["hints"] = hints
    tad["legacy"] = legacy

    verified_tx_oids: dict[int, list[str]] = {}
    for s in sessions:
        if not s.transcript_oids:
            continue
        matched_tx: list[str] = []
        start_ep = session_start_epoch(s)
        for cand in s.transcript_oids:
            c7, c8, c10 = cand[:7], cand[:8], cand[:10]
            full = None
            if s.canonical_repo_root:
                full = (
                    commits_by_oid[cand]["oid"] if cand in commits_by_oid
                    else commits_by_repo_prefix.get((s.canonical_repo_root, c10))
                    or commits_by_repo_prefix.get((s.canonical_repo_root, c8))
                    or commits_by_repo_prefix.get((s.canonical_repo_root, c7))
                )
            else:
                full = (
                    commits_by_oid[cand]["oid"] if cand in commits_by_oid
                    else commits_by_prefix.get(c10)
                    or commits_by_prefix.get(c8)
                    or commits_by_prefix.get(c7)
                )
            if not full or full not in commits_by_oid:
                continue
            # A historical log excerpt must not claim an OID or rebind this row's repo.
            # Git reports whole seconds. A command can finish after the last request.
            authored = float(commits_by_oid[full].get("epoch_sec") or 0)
            if authored > 0 and start_ep > 0 and authored < int(start_ep):
                continue
            c_repo = commits_by_oid[full].get("repo_root")
            if s.canonical_repo_root and s.canonical_repo_root in oid_roots.get(full, ()):
                c_repo = s.canonical_repo_root  # the commit also lives in the session's own clone
            if s.canonical_repo_root is None and c_repo:
                s.canonical_repo_root = c_repo
                lane, rname = all_repos.get(c_repo, ("Projects", Path(c_repo).name))
                s.lane = lane
                s.repo_name = rname
            elif s.canonical_repo_root and c_repo and c_repo != s.canonical_repo_root:
                # A full OID from the session's own transcript outranks a root reached only as a path prefix
                # (container hijack); an exact or filesystem-confirmed root is never overridden.
                if not (cand in commits_by_oid and _prefix_only_root(s.cwd, s.canonical_repo_root)):
                    continue
                s.canonical_repo_root = c_repo
                lane, rname = all_repos.get(c_repo, ("Projects", Path(c_repo).name))
                s.lane = lane
                s.repo_name = rname
            if full not in matched_tx:
                matched_tx.append(full)
            exclusively_claimed_oids.add(full)
        if matched_tx:
            verified_tx_oids[id(s)] = matched_tx

    # Strongest stage wins across sessions. Patch equivalence is weaker than either exact stage.
    stage_rank = {"EXACT": 5, "LEGACY_HOOK_EXACT": 4, "PATCH_ID_HOOK": 3, "SHA_META": 2, "WINDOW": 1}
    tier_stage = {EXACT_TRANSCRIPT_TIER: "EXACT", "EXACT_HOOK_OID": "LEGACY_HOOK_EXACT", "PATCH_ID_HOOK": "PATCH_ID_HOOK",
                  "GIT_SHA_META": "SHA_META", "TIME_WINDOW_HEURISTIC": "WINDOW"}
    commit_stage: dict[str, str] = {}

    def _note_stage(oid: str, stage: str) -> None:
        if stage_rank[stage] > stage_rank.get(commit_stage.get(oid, ""), 0):
            commit_stage[oid] = stage

    # Opt-in settings, read once per build (all empty unless the matching TOKENBLAME_* variable is set)
    eff_result_roots = result_roots()
    eff_report_cmd = _config_report_command()
    eff_protect_paths = protective_paths()
    eff_protect_tokens = protective_tokens()
    eff_control_plane = control_plane_paths()

    for s in sessions:
        linked_oids: set[str] = set(s.imported_commits)
        if s.imported_commit_link == "TIME_WINDOW_HEURISTIC":  # a guess; the other machine did not know every claim
            linked_oids -= exclusively_claimed_oids
        blocked_base_oids: set[str] = set()
        if linked_oids:
            s.causality_tier = s.imported_commit_link or "TIME_WINDOW_HEURISTIC"
            for _o in linked_oids:
                _note_stage(_o, tier_stage[s.causality_tier])
        if s.exact_oids:
            linked_oids.update(s.exact_oids)
            s.causality_tier = EXACT_TRANSCRIPT_TIER
            for _o in s.exact_oids:
                _note_stage(_o, "EXACT")
        if s.provenance_oids:
            linked_oids.update(s.provenance_oids)
            if s.causality_tier == "NONE":
                s.causality_tier = "EXACT_HOOK_OID"
            for _o in s.provenance_oids:
                _note_stage(_o, "LEGACY_HOOK_EXACT")

        if s.patch_id_oids:
            linked_oids.update(s.patch_id_oids)
            s.causality_tier = "PATCH_ID_HOOK"
            for oid in s.patch_id_oids:
                _note_stage(oid, "PATCH_ID_HOOK")

        tx_list = verified_tx_oids.get(id(s), [])
        if tx_list:
            linked_oids.update(tx_list)
            for _o in tx_list:
                _note_stage(_o, "SHA_META")
            if s.causality_tier == "NONE":
                s.causality_tier = "GIT_SHA_META"

        if s.git_sha:
            sha_full = None
            if s.git_sha in commits_by_oid:
                sha_full = s.git_sha
            elif s.canonical_repo_root and (s.canonical_repo_root, s.git_sha[:8]) in commits_by_repo_prefix:
                sha_full = commits_by_repo_prefix[(s.canonical_repo_root, s.git_sha[:8])]
            elif s.git_sha[:8] in commits_by_prefix:
                sha_full = commits_by_prefix[s.git_sha[:8]]
            # `session_meta.git.sha` is the HEAD when the session STARTED, i.e. a base commit.
            # Only a commit authored AFTER the session start can be its output. rc5 (D-C): the start is
            # the record's first request (`session_start_epoch`), not its last; with no usable start
            # or commit time the SHA cannot be validated and is treated as a base (fail closed).
            if sha_full:
                start_ep = session_start_epoch(s)
                sha_ep = float((commits_by_oid.get(sha_full) or {}).get("epoch_sec") or 0.0)
                if start_ep <= 0 or sha_ep <= 0 or sha_ep <= start_ep:
                    blocked_base_oids.add(sha_full)
                    sha_full = None
            if sha_full:
                linked_oids.add(sha_full)
                _note_stage(sha_full, "SHA_META")
                if s.causality_tier == "NONE":
                    s.causality_tier = "GIT_SHA_META"

        if s.causality_tier == "NONE" and s.canonical_repo_root and s.canonical_repo_root in repo_epoch_index:
            eps_list, oids_list = repo_epoch_index[s.canonical_repo_root]
            if s.epoch_sec > 0:
                # [-2 hours, +12 hours] midnight-safe attribution window, excluding exclusively claimed OIDs
                lo = bisect_left(eps_list, s.epoch_sec - 7200.0)
                hi = bisect_right(eps_list, s.epoch_sec + 43200.0)
                added_heuristic = False
                for idx in range(lo, min(hi, lo + 10)):
                    cand_oid = oids_list[idx]
                    if cand_oid in exclusively_claimed_oids or cand_oid in blocked_base_oids:
                        continue
                    linked_oids.add(cand_oid)
                    _note_stage(cand_oid, "WINDOW")
                    added_heuristic = True
                if added_heuristic:
                    s.causality_tier = "TIME_WINDOW_HEURISTIC"

        linked_eps: set[str] = set()
        for oid in linked_oids:
            linked_eps.update(outcomes_by_sha.get(oid, []))

        for key_name in filter(None, (s.lane, s.repo_name)):
            for ep in outcomes_by_line_day.get((key_name.lower(), s.day), []):
                linked_eps.add(ep["episode_id"])

        s.linked_oids = sorted(linked_oids)
        s.linked_episodes = sorted(linked_eps)
        if s.causality_tier == "NONE" and linked_eps:
            s.causality_tier = "EPISODE_DAY_MATCH"
        # Last-resort tier: a deliverable the session wrote, or named as its report, under a configured
        # results root (TOKENBLAME_RESULT_ROOTS). Set only when no commit or episode tier applied.
        s.result_files = select_result_files(s.result_candidates, roots=eff_result_roots,
                                             report_command=eff_report_cmd)
        has_result = bool(s.result_files)
        if s.causality_tier == "NONE" and has_result:
            s.causality_tier = "RESULT_FILE"
        s.protective_basis = None

        if s.status in ("UNEXPOSED_LOCALLY", log_format.NOT_READ):
            s.attribution = "UNEXPOSED"
            continue

        linked_attr = attribution_for_tier(s.causality_tier)
        if s.bucket_fidelity == "total_only":
            s.attribution = linked_attr if (linked_oids or linked_eps) else "REPO_EXPLORATION"
            continue

        scost = s.session_cost_usd() or 0.0
        result_attr = attribution_for_tier("RESULT_FILE")
        if linked_oids or linked_eps:
            s.attribution = linked_attr
        elif not has_result and eff_control_plane and (
                matches_path_pattern(s.cwd, eff_control_plane)
                or matches_path_pattern(s.canonical_repo_root, eff_control_plane)):
            # Orchestrator / agent-config spend with no outcome: its own bucket, never the HIGH_BURN_NO_COMMIT
            # triage queue (a result file or a commit link still wins).
            s.attribution = "CONTROL_PLANE"
        elif s.canonical_repo_root is None:
            s.attribution = result_attr if has_result else "NON_GIT_WORKSPACE"
        elif s.model != "codex-auto-review" and (s.buckets.generated_output >= 25_000 or scost >= 5.0):
            # A configured protective path (or audit/review path word) marks burn that protects the codebase
            # without a commit: PROTECTIVE_VERDICT with its basis, not the HIGH_BURN_NO_COMMIT triage queue.
            # It takes precedence over a result file.
            s.protective_basis = protective_basis(s.cwd, s.canonical_repo_root,
                                                  paths=eff_protect_paths, tokens=eff_protect_tokens)
            if s.protective_basis:
                s.attribution = "PROTECTIVE_VERDICT"
            else:
                s.attribution = result_attr if has_result else "HIGH_BURN_NO_COMMIT"
        else:
            s.attribution = result_attr if has_result else "REPO_EXPLORATION"

    # Pass 2.5: Post-Commit Revert & 30d Line-Level Survival Analysis (cached by HEAD OID)
    eff_survival = discover_repos if compute_survival is None else compute_survival
    global_reverts: dict[str, str] = {}
    for c in all_commits:
        if c.get("reverted_by"):
            global_reverts[c["oid"]] = str(c["reverted_by"])

    # Fast in-memory subject revert fallback (`Revert "<subject>"`)
    subj_to_oids: dict[tuple[Optional[str], str], list[tuple[float, str]]] = {}
    for c in all_commits:
        subj = str(c.get("subject") or "").strip()
        if subj:
            subj_to_oids.setdefault((c.get("repo_root"), subj), []).append((float(c.get("epoch_sec") or 0.0), c["oid"]))
    for lst in subj_to_oids.values():
        lst.sort(key=lambda x: x[0])
    for c in all_commits:
        m_rev = REVERT_SUBJ_RE.match(str(c.get("subject") or "").strip())
        if m_rev:
            orig = m_rev.group(1).strip()
            rev_ep = float(c.get("epoch_sec") or 0.0)
            cands = [
                oid for ep, oid in subj_to_oids.get((c.get("repo_root"), orig), [])
                if oid != c["oid"] and (rev_ep == 0.0 or (rev_ep - 30 * 86400.0) <= ep <= rev_ep)
            ]
            if cands and cands[-1] not in global_reverts:
                global_reverts[cands[-1]] = c["oid"]

    ai_oids_all: set[str] = set()
    ai_oids_by_repo: dict[str, list[str]] = {}
    ai_commits_all_by_repo: dict[str, list[dict[str, Any]]] = {}
    max_commit_ep = max((float(c.get("epoch_sec") or 0.0) for c in all_commits), default=0.0)
    eff_as_of_ep = float(as_of_epoch) if as_of_epoch is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    as_of_day = dt.datetime.fromtimestamp(eff_as_of_ep, tz=dt.timezone.utc).strftime("%Y-%m-%d")
    cutoff_30d_ep = eff_as_of_ep - (30.0 * 86400.0) if eff_as_of_ep > 0 else 0.0

    for s in sessions:
        if s.status == "MEASURED":
            for oid in s.linked_oids:
                c_obj = commits_by_oid.get(oid)
                if c_obj is None:
                    continue  # linked on another machine; nothing is known here about what became of it
                ai_oids_all.add(oid)
                if c_obj and c_obj.get("repo_root"):
                    all_list = ai_commits_all_by_repo.setdefault(c_obj["repo_root"], [])
                    if not any(x["oid"] == oid for x in all_list):
                        all_list.append(c_obj)
                    if float(c_obj.get("epoch_sec") or 0.0) >= cutoff_30d_ep:
                        r_list = ai_oids_by_repo.setdefault(c_obj["repo_root"], [])
                        if oid not in r_list:
                            r_list.append(oid)

    sampled_30d_added = 0
    sampled_30d_surviving = 0
    sampled_30d_unobserved = 0
    per_repo_line_surv: dict[str, tuple[int, int]] = {}
    t30d_per_oid: dict[str, dict[str, int]] = {}
    cohort_agg: dict[str, dict[str, Any]] = {
        f"t{h}d": {
            "horizon_days": h,
            "matured_commits": 0,
            "not_yet_commits": 0,
            "added_lines": 0,
            "surviving_lines": 0,
            "unobserved_lines": 0,
            "unobserved_commits": 0,
            "retention_pct": None,
            **_empty_coverage(),
            "fallback_used": False,
            "repos_measured": 0,
        }
        for h in (30, 60, 90)
    }
    head_cov: dict[str, Any] = _empty_coverage()

    if eff_survival and all_repos:
        commits_grouped_by_repo: dict[str, list[dict[str, Any]]] = {}
        for c in all_commits:
            if c.get("repo_root"):
                commits_grouped_by_repo.setdefault(c["repo_root"], []).append(c)
        scache = IncrementalCache(cache_db) if cache_db else None
        try:
            # Inspect active repos with AI commits first, capped so cold builds stay fast
            active_roots = sorted(
                commits_grouped_by_repo.keys(),
                key=lambda r: len(ai_oids_by_repo.get(r, [])),
                reverse=True,
            )[:30]
            for rroot in active_roots:
                if not os.path.isdir(rroot):
                    continue
                probed = probes.get(rroot) or _probe_one_repo(rroot)
                if not probed:
                    continue
                # HEAD, refs and worktree HEADs: reverts may land on any of them, not only on this checkout's HEAD
                ref_key = probed[0]
                head_oid = ref_key.partition(":")[0]
                recent_ai = ai_oids_by_repo.get(rroot, [])
                all_ai_repo = ai_commits_all_by_repo.get(rroot, [])
                # Everything the answer depends on: the ordered commits, and which of them are old enough for each
                # horizon now. (A calendar day in the key would reuse a morning's answer for a commit that matures
                # at noon, and would forget every repository at midnight.)
                oids_digest = gitmemo.digest(
                    json.dumps(recent_ai), json.dumps([[x["oid"], x.get("committer_epoch"), x.get("epoch_sec")]
                                                       for x in all_ai_repo]),
                    json.dumps([[c["oid"], c.get("epoch_sec"), c.get("subject")]
                                for c in commits_grouped_by_repo[rroot]]),
                    json.dumps(matured_counts(all_ai_repo, eff_as_of_ep)))
                surv_cache_key = f"{ref_key}|in:{oids_digest}|diff:{DIFF_ALGORITHM}|names:z"
                cached_surv = scache.get_repo_survival(rroot, surv_cache_key) if scache else None
                # historical_v5 adds per_oid on cohorts (v4: PENDING_UNMERGED; v3: coverage counters)
                if cached_surv is None or cached_surv.get("cohort_schema") != "historical_v5":
                    failures = git_failures()
                    rev_map = (cached_surv or {}).get("reverts") if cached_surv else scan_repo_reverts(rroot, commits_grouped_by_repo[rroot])
                    lsurv = (
                        measure_30d_line_survival(rroot, recent_ai, snapshot_oid=head_oid)
                        if recent_ai
                        else {"added_lines": 0, "surviving_lines": 0, "unobserved_lines": 0}
                    )
                    cohorts_r = measure_cohort_line_survival(
                        rroot, all_ai_repo, as_of_epoch=eff_as_of_ep, ref=head_oid, memo=memo
                    )
                    cached_surv = {"cohort_schema": "historical_v5", "as_of_day": as_of_day, "reverts": rev_map, "line_survival": lsurv, "cohorts": cohorts_r}
                    # a timeout is not an answer, nor is a file that a partial clone does not hold yet
                    if scache is not None and git_failures() == failures and not (any(
                            r["unobserved_lines"] or r.get("unobserved_commits") for r in (lsurv, *cohorts_r.values()))
                            and gitmemo.is_partial_clone(rroot)):
                        scache.put_repo_survival(rroot, surv_cache_key, cached_surv)
                global_reverts.update(cached_surv.get("reverts") or {})
                ls = cached_surv.get("line_survival") or {}
                r_add = int(ls.get("added_lines") or 0)
                r_surv = int(ls.get("surviving_lines") or 0)
                r_unobs = int(ls.get("unobserved_lines") or 0)
                if r_add > 0:
                    per_repo_line_surv[rroot] = (r_add, r_surv)
                sampled_30d_added += r_add
                sampled_30d_surviving += r_surv
                sampled_30d_unobserved += r_unobs
                _merge_coverage(head_cov, ls)
                for ck, cv in (cached_surv.get("cohorts") or {}).items():
                    if ck == "t30d" and isinstance(cv, dict):
                        for p_oid, p_stats in (cv.get("per_oid") or {}).items():
                            cur_p = t30d_per_oid.setdefault(p_oid, {"added": 0, "surviving": 0})
                            cur_p["added"] += int(p_stats.get("added") or 0)
                            cur_p["surviving"] += int(p_stats.get("surviving") or 0)
                    if ck in cohort_agg and isinstance(cv, dict):
                        _merge_coverage(cohort_agg[ck], cv)
                        cohort_agg[ck]["unobserved_commits"] += int(cv.get("unobserved_commits") or 0)
                        if int(cv.get("added_lines") or 0) > 0:
                            cohort_agg[ck]["repos_measured"] += 1
                        cohort_agg[ck]["matured_commits"] += int(cv.get("matured_commits") or 0)
                        cohort_agg[ck]["not_yet_commits"] += int(cv.get("not_yet_commits") or 0)
                        cohort_agg[ck]["added_lines"] += int(cv.get("added_lines") or 0)
                        cohort_agg[ck]["surviving_lines"] += int(cv.get("surviving_lines") or 0)
                        cohort_agg[ck]["unobserved_lines"] += int(cv.get("unobserved_lines") or 0)
        finally:
            if scache:
                scache.close()

    for c in all_commits:
        c["reverted_by"] = global_reverts.get(c["oid"])

    for s in sessions:
        if not any(oid in commits_by_oid for oid in s.linked_oids):
            s.reverted_oids = []
            s.outcome_durability = "N/A"
            continue
        s.reverted_oids = [oid for oid in s.linked_oids if oid in global_reverts]
        if len(s.reverted_oids) == len(s.linked_oids):
            s.outcome_durability = "REVERTED"
        elif s.reverted_oids:
            s.outcome_durability = "PARTIAL_REVERT"
        else:
            s.outcome_durability = "ACTIVE"

    for ck, cv in cohort_agg.items():
        cv["fallback_used"] = cv["fallback_commits"] > 0
        if cv["added_lines"] > 0:
            cv["retention_pct"] = round(100.0 * cv["surviving_lines"] / cv["added_lines"], 2)
        cv["status"] = (
            "MEASURED" if cv["added_lines"] > 0
            else "PENDING_UNMERGED" if cv.get("pending_unmerged_commits")
            else "UNMEASURED"
        )

    # Survival by repo type: machine-written state and append-only prose sit at opposite extremes of the pooled
    # rate, so the pooled current-head number is reported next to these strata, never alone.
    repo_types: dict[str, str] = {}
    for rroot in per_repo_line_surv:
        rc_all = [c for c in all_commits if c.get("repo_root") == rroot]
        bot_share = (sum(1 for c in rc_all if c.get("author_kind") == "bot") / len(rc_all)) if rc_all else 0.0
        repo_types[rroot] = classify_repo_type(rroot, bot_share=bot_share, doc_share=_repo_doc_share(rroot, memo))
    line_surv_by_type = stratify_line_survival(per_repo_line_surv, repo_types)

    ai_reverted_cnt = sum(1 for oid in ai_oids_all if oid in global_reverts)
    durability_summary = {
        "line_survival_30d_by_repo_type": line_surv_by_type,
        "repo_type_counts": {t: sum(1 for v in repo_types.values() if v == t) for t in REPO_TYPES},
        "total_commits": len(all_commits),
        "reverted_commits": sum(1 for c in all_commits if c.get("reverted_by")),
        "ai_attributed_commits": len(ai_oids_all),
        "ai_reverted_commits": ai_reverted_cnt,
        "commit_survival_pct": round(100.0 * (len(ai_oids_all) - ai_reverted_cnt) / len(ai_oids_all), 2) if ai_oids_all else 100.0,
        "sampled_30d_added_lines": sampled_30d_added,
        "sampled_30d_surviving_lines": sampled_30d_surviving,
        "sampled_30d_unobserved_lines": sampled_30d_unobserved,
        "line_survival_30d_pct": round(100.0 * sampled_30d_surviving / sampled_30d_added, 2) if sampled_30d_added > 0 else None,
        "sampled_30d_coverage": {**head_cov, "fallback_used": head_cov["fallback_commits"] > 0},
        # PENDING_UNMERGED: AI commits not reachable from the repo's HEAD (unmerged branches), outside the denominator
        "pending_unmerged_commits": int(head_cov.get("pending_unmerged_commits") or 0),
        "pending_unmerged_lines": int(head_cov.get("pending_unmerged_lines") or 0),
        "line_retention_metric_scope": "current_head_retention_of_recent_30d_commits",
        "diff_algorithm": DIFF_ALGORITHM,
        "cohorts": cohort_agg,
    }

    # Patch bytes of every commit linked to a measured session (output tokens per diff byte column)
    _record_linked_diff_bytes(sessions, commits_by_oid, memo, memo_config, fetched_oids)
    if eff_survival:
        heads = {r: p[0].partition(":")[0] for r, p in probes.items() if p}
        record_git_observations(commits_by_oid, sorted(ai_oids_all), memo, heads, memo_config, fetched_oids)
    if memo is not None:
        memo.close()
    record_review_rounds(all_commits, review_metadata)

    # Aggregate 4-Bucket metrics + 4-Category Conservation Check + Separated Side Ledgers
    total_buckets = TokenBuckets()
    total_cost_usd = 0.0
    # Honest null: a spend total with no priced session behind it is unmeasured (None), never $0.00.
    total_has_cost = False
    unexposed_sessions = 0
    unexposed_turns = 0
    est_tx_stats = {
        "sessions": 0,
        "turns": 0,
        "est_input_tokens": 0,
        "est_output_tokens": 0,
        "attributed_repo_sessions": 0,
        "linked_commits_count": 0,
    }
    causality_counts = {
        "EXACT_TRANSCRIPT_OID": 0,
        "EXACT_HOOK_OID": 0,
        "PATCH_ID_HOOK": 0,
        "GIT_SHA_META": 0,
        "TIME_WINDOW_HEURISTIC": 0,
        "EPISODE_DAY_MATCH": 0,
        "RESULT_FILE": 0,
        "NONE": 0,
    }
    sqlite_only_sessions = 0
    sqlite_only_cumulative = 0
    # #332: Codex SQLite-only threads (rollout pruned before harvest) by model, and approval-review
    # (`codex-auto-review`) overhead kept apart from worker sessions.
    sqlite_only_by_model: dict[str, dict[str, Any]] = {}
    codex_roles: dict[str, dict[str, int]] = {
        role: {"exact_sessions": 0, "exact_tokens": 0, "sqlite_only_threads": 0, "sqlite_only_tokens": 0}
        for role in ("worker", "auto_review")
    }

    attr_cats: dict[str, dict[str, Any]] = {
        cat: {"sessions": 0, "buckets": TokenBuckets(), "cost_usd": 0.0, "has_cost": False}
        for cat in (
            "VERIFIED_OUTCOME", "PATCH_ID_OUTCOME", "SHA_META_OUTCOME", "WINDOW_OUTCOME", "RESULT_FILE_OUTCOME",
            "REPO_EXPLORATION", "NON_GIT_WORKSPACE", "HIGH_BURN_NO_COMMIT", "PROTECTIVE_VERDICT",
            "CONTROL_PLANE",
        )
    }

    by_model: dict[str, dict[str, Any]] = {}
    by_day: dict[str, dict[str, Any]] = {}

    def _ensure_day(day: str) -> dict[str, Any]:
        if day not in by_day:
            by_day[day] = {
                "day": day,
                "commits": 0,
                "episodes": 0,
                "fresh_input": 0,
                "cached_read": 0,
                "generated_output": 0,
                "cost_usd": 0.0,
                "has_cost": False,
                "unexposed_sessions": 0,
                "sessions": [],
                "commit_list": [],
                "episode_list": [],
            }
        return by_day[day]

    for c in all_commits:
        d_rec = _ensure_day(c["day"])
        d_rec["commits"] += 1
        d_rec["commit_list"].append(c)

    for ep in all_outcomes:
        d_rec = _ensure_day(ep["day"])
        d_rec["episodes"] += 1
        d_rec["episode_list"].append(ep)

    for s in sessions:
        if s.status == log_format.NOT_READ:
            continue  # named in totals.format_warnings
        d_rec = _ensure_day(s.day)
        if s.status == "UNEXPOSED_LOCALLY":
            unexposed_sessions += 1
            unexposed_turns += s.request_count
            d_rec["unexposed_sessions"] += 1
            if s.bucket_fidelity == "estimated_transcript":
                est_tx_stats["sessions"] += 1
                est_tx_stats["turns"] += s.request_count
                est_tx_stats["est_input_tokens"] += s.estimated_input_tokens
                est_tx_stats["est_output_tokens"] += s.estimated_output_tokens
                if s.canonical_repo_root:
                    est_tx_stats["attributed_repo_sessions"] += 1
                est_tx_stats["linked_commits_count"] += len(s.linked_oids)
            continue

        if s.bucket_fidelity == "total_only":
            sqlite_only_sessions += 1
            sqlite_only_cumulative += int(s.sqlite_reported_total or 0)
            if s.provider == "codex":
                m_row = sqlite_only_by_model.setdefault(
                    s.model, {"threads": 0, "tokens": 0, "first_day": s.day, "last_day": s.day})
                m_row["threads"] += 1
                m_row["tokens"] += int(s.sqlite_reported_total or 0)
                m_row["first_day"] = min(m_row["first_day"], s.day)
                m_row["last_day"] = max(m_row["last_day"], s.day)
                role = codex_roles["auto_review" if s.model == "codex-auto-review" else "worker"]
                role["sqlite_only_threads"] += 1
                role["sqlite_only_tokens"] += int(s.sqlite_reported_total or 0)
            continue

        if s.provider == "codex":
            role = codex_roles["auto_review" if s.model == "codex-auto-review" else "worker"]
            role["exact_sessions"] += 1
            role["exact_tokens"] += s.buckets.total_measured_tokens

        causality_counts[s.causality_tier if s.causality_tier in causality_counts else "NONE"] += 1

        total_buckets.add(s.buckets)
        scost = s.session_cost_usd()
        if scost is not None:
            total_cost_usd += scost
            total_has_cost = True
            d_rec["cost_usd"] += scost
            d_rec["has_cost"] = True

        cat_rec = attr_cats[s.attribution]
        cat_rec["sessions"] += 1
        cat_rec["buckets"].add(s.buckets)
        if scost is not None:
            cat_rec["cost_usd"] += scost
            cat_rec["has_cost"] = True

        d_rec["fresh_input"] += s.buckets.fresh_input
        d_rec["cached_read"] += s.buckets.cached_read
        d_rec["generated_output"] += s.buckets.generated_output
        d_rec["sessions"].append(s.to_dict())

        from tokenblame.schema import resolve_model_pricing
        _, psrc = resolve_model_pricing(s.model, speed_tier=s.speed_tier)
        m_key = f"{s.provider}::{s.model}::{s.speed_tier}"
        if m_key not in by_model:
            by_model[m_key] = {
                "provider": s.provider,
                "model": s.model,
                "speed_tier": s.speed_tier,
                "pricing_source": psrc,
                "sessions": 0,
                "requests": 0,
                "buckets": TokenBuckets(),
                "cost_usd": 0.0,
                "has_cost": False,
                "verified_sessions": 0,
                "patch_id_sessions": 0,
                "sha_meta_sessions": 0,
                "window_sessions": 0,
                "result_file_sessions": 0,
                "explore_sessions": 0,
                "high_burn_sessions": 0,
                "protective_sessions": 0,
                "control_plane_sessions": 0,
                "non_git_sessions": 0,
            }
        m_rec = by_model[m_key]
        m_rec["sessions"] += 1
        m_rec["requests"] += s.request_count
        m_rec["buckets"].add(s.buckets)
        if scost is not None:
            m_rec["cost_usd"] += scost
            m_rec["has_cost"] = True
        if s.attribution == "VERIFIED_OUTCOME":
            m_rec["verified_sessions"] += 1
        elif s.attribution == "PATCH_ID_OUTCOME":
            m_rec["patch_id_sessions"] += 1
        elif s.attribution == "SHA_META_OUTCOME":
            m_rec["sha_meta_sessions"] += 1
        elif s.attribution == "WINDOW_OUTCOME":
            m_rec["window_sessions"] += 1
        elif s.attribution == "RESULT_FILE_OUTCOME":
            m_rec["result_file_sessions"] += 1
        elif s.attribution == "HIGH_BURN_NO_COMMIT":
            m_rec["high_burn_sessions"] += 1
        elif s.attribution == "PROTECTIVE_VERDICT":
            m_rec["protective_sessions"] += 1
        elif s.attribution == "CONTROL_PLANE":
            m_rec["control_plane_sessions"] += 1
        elif s.attribution == "NON_GIT_WORKSPACE":
            m_rec["non_git_sessions"] += 1
        else:
            m_rec["explore_sessions"] += 1

    model_rows = []
    tot_gen = max(1, total_buckets.generated_output)
    unpriced_out = sum(
        m["buckets"].generated_output for m in by_model.values() if m["pricing_source"] == "unpriced"
    )
    unpriced_sess = sum(m["sessions"] for m in by_model.values() if m["pricing_source"] == "unpriced")
    alias_or_fast_sess = sum(
        m["sessions"]
        for m in by_model.values()
        if m["pricing_source"] not in ("official_snapshot", "unpriced", USER_PRICING_SOURCE, ESTIMATED_PRICING_SOURCE)
    )
    official_sess = sum(m["sessions"] for m in by_model.values() if m["pricing_source"] == "official_snapshot")
    user_file_sess = sum(m["sessions"] for m in by_model.values() if m["pricing_source"] == USER_PRICING_SOURCE)
    est_models = [m for m in by_model.values() if m["pricing_source"] == ESTIMATED_PRICING_SOURCE]
    est_out = sum(m["buckets"].generated_output for m in est_models)
    pricing_coverage = {
        "official_sessions": official_sess,
        "alias_or_fast_sessions": alias_or_fast_sess,
        "estimated_sessions": sum(m["sessions"] for m in est_models),
        "estimated_generated_output": est_out,
        "estimated_output_pct": round(100.0 * est_out / tot_gen, 2),
        "user_file_sessions": user_file_sess,
        "unpriced_sessions": unpriced_sess,
        "unpriced_generated_output": unpriced_out,
        "unpriced_output_pct": round(100.0 * unpriced_out / tot_gen, 2),
    }

    def _subtotal(sources: Optional[set[str]] = None, exclude: Optional[set[str]] = None) -> Optional[float]:
        rows = [m for m in by_model.values() if m["has_cost"]
                and (sources is None or m["pricing_source"] in sources)
                and (exclude is None or m["pricing_source"] not in exclude)]
        return round(sum(m["cost_usd"] for m in rows), 2) if rows else None

    official_srcs = {"official_snapshot", "official_fast_mode"}
    # Separate subtotals; api_equiv_cost_usd stays the sum of all four (honest null when nothing is priced).
    cost_subtotals = {
        "official_usd": _subtotal(official_srcs),
        "tier_alias_usd": _subtotal(exclude=official_srcs | {ESTIMATED_PRICING_SOURCE, USER_PRICING_SOURCE,
                                                             "unpriced"}),
        "estimated_usd": _subtotal({ESTIMATED_PRICING_SOURCE}),
        "user_file_usd": _subtotal({USER_PRICING_SOURCE}),
    }
    for m in by_model.values():
        b: TokenBuckets = m["buckets"]
        model_rows.append({
            "provider": m["provider"],
            "model": m["model"],
            "speed_tier": m["speed_tier"],
            "pricing_source": m["pricing_source"],
            "sessions": m["sessions"],
            "requests": m["requests"],
            "fresh_input": b.fresh_input,
            "cached_read": b.cached_read,
            "generated_output": b.generated_output,
            "reasoning_output": b.reasoning_output,
            "total_measured": b.total_measured_tokens,
            "output_share_pct": round(100.0 * b.generated_output / tot_gen, 2),
            "api_equiv_cost_usd": round(m["cost_usd"], 2) if m["has_cost"] else None,
            "verified_sessions": m["verified_sessions"],
            "patch_id_sessions": m["patch_id_sessions"],
            "sha_meta_sessions": m["sha_meta_sessions"],
            "window_sessions": m["window_sessions"],
            "result_file_sessions": m["result_file_sessions"],
            "explore_sessions": m["explore_sessions"],
            "high_burn_sessions": m["high_burn_sessions"],
            "protective_sessions": m["protective_sessions"],
            "control_plane_sessions": m["control_plane_sessions"],
            "non_git_sessions": m["non_git_sessions"],
        })
    model_rows.sort(key=lambda r: (r["generated_output"], r["fresh_input"]), reverse=True)

    # True High-Burn No-Commit Radar (ONLY inside real Git repos!)
    futile_burn = [
        s.to_dict()
        for s in sessions
        if s.attribution == "HIGH_BURN_NO_COMMIT" and s.bucket_fidelity == "4_bucket"
    ]
    futile_burn.sort(
        key=lambda r: (r["buckets"]["generated_output"] + r["buckets"]["fresh_input"]),
        reverse=True,
    )

    burden_episodes = [
        ep for ep in episodes
        if ep["d3_reexplain"] > 0 or ep["d3_corrections"] > 0 or ep["d3_blocked_hours"] > 0 or ep["oracle"] == "none"
    ]
    burden_episodes.sort(
        key=lambda e: (e["d3_reexplain"] + e["d3_corrections"], e["d3_blocked_hours"], e["day"]),
        reverse=True,
    )

    valid_days = sorted(d for d in by_day.keys() if re.fullmatch(r"\d{4}-\d{2}-\d{2}", d))
    heatmap_days = [
        {
            "day": d,
            "commits": by_day[d]["commits"],
            "episodes": by_day[d]["episodes"],
            "fresh_input": by_day[d]["fresh_input"],
            "cached_read": by_day[d]["cached_read"],
            "generated_output": by_day[d]["generated_output"],
            "cost_usd": round(by_day[d]["cost_usd"], 2) if by_day[d]["has_cost"] else None,
            "unexposed_sessions": by_day[d]["unexposed_sessions"],
        }
        for d in valid_days
    ]

    # No artificial truncation: keep all active days!
    feed_days = []
    for d in reversed(valid_days):
        rec = by_day[d]
        if rec["commits"] == 0 and rec["episodes"] == 0 and not rec["sessions"]:
            continue
        feed_days.append({
            "day": d,
            "commits": rec["commits"],
            "episodes": rec["episodes"],
            "fresh_input": rec["fresh_input"],
            "cached_read": rec["cached_read"],
            "generated_output": rec["generated_output"],
            "cost_usd": round(rec["cost_usd"], 2) if rec["has_cost"] else None,
            "commit_list": sorted(rec["commit_list"], key=lambda x: x.get("clock_ts", ""), reverse=True),
            "episode_list": rec["episode_list"],
            "session_list": sorted(
                rec["sessions"],
                key=lambda x: x["buckets"]["generated_output"],
                reverse=True,
            ),
        })

    attribution_summary = {
        cat: {
            "sessions": v["sessions"],
            "generated_output": v["buckets"].generated_output,
            "fresh_input": v["buckets"].fresh_input,
            "cached_read": v["buckets"].cached_read,
            "output_share_pct": round(100.0 * v["buckets"].generated_output / tot_gen, 2),
            "api_equiv_cost_usd": round(v["cost_usd"], 2) if v["has_cost"] else None,
        }
        for cat, v in attr_cats.items()
    }

    # Per-Repository Durability & Burn Leaderboard (powers public OSS right-hand panel)
    repo_agg: dict[str, dict[str, Any]] = {}
    for s in sessions:
        if s.status != "MEASURED" or s.bucket_fidelity != "4_bucket" or not s.canonical_repo_root:
            continue
        rroot = s.canonical_repo_root
        rrec = repo_agg.setdefault(
            rroot,
            {
                "repo_root": rroot,
                "repo_name": s.repo_name or Path(rroot).name,
                "lane": s.lane or "Projects",
                "sessions": 0,
                "verified_sessions": 0,
                "patch_id_sessions": 0,
                "sha_meta_sessions": 0,
                "window_sessions": 0,
                "result_file_sessions": 0,
                "high_burn_sessions": 0,
                "protective_sessions": 0,
                "control_plane_sessions": 0,
                "generated_output": 0,
                "verified_cost_usd": 0.0,
                "verified_has_cost": False,
                "high_burn_cost_usd": 0.0,
                "high_burn_has_cost": False,
                "ai_oids": set(),
                "worst_loop": None,
                "worst_loop_out": -1,
            },
        )
        rrec["sessions"] += 1
        rrec["generated_output"] += s.buckets.generated_output
        # Honest null: a spend with no priced session behind it stays unmeasured (None), never $0.00.
        scost = s.session_cost_usd()
        if s.attribution == "VERIFIED_OUTCOME":
            rrec["verified_sessions"] += 1
            if scost is not None:
                rrec["verified_cost_usd"] += scost
                rrec["verified_has_cost"] = True
        elif s.attribution == "PATCH_ID_OUTCOME":
            rrec["patch_id_sessions"] += 1
        elif s.attribution == "SHA_META_OUTCOME":
            rrec["sha_meta_sessions"] += 1
        elif s.attribution == "WINDOW_OUTCOME":
            rrec["window_sessions"] += 1
        elif s.attribution == "RESULT_FILE_OUTCOME":
            rrec["result_file_sessions"] += 1
        elif s.attribution == "PROTECTIVE_VERDICT":
            rrec["protective_sessions"] += 1
        elif s.attribution == "CONTROL_PLANE":
            rrec["control_plane_sessions"] += 1
        elif s.attribution == "HIGH_BURN_NO_COMMIT":
            rrec["high_burn_sessions"] += 1
            if scost is not None:
                rrec["high_burn_cost_usd"] += scost
                rrec["high_burn_has_cost"] = True
        rrec["ai_oids"].update(s.linked_oids)
        lw = (s.forensics or {}).get("loop_warning")
        if lw and s.buckets.generated_output > rrec["worst_loop_out"]:
            rrec["worst_loop"] = lw
            rrec["worst_loop_out"] = s.buckets.generated_output

    commits_per_repo_root: dict[str, int] = {}
    for c in all_commits:
        rr = c.get("repo_root")
        if rr:
            commits_per_repo_root[rr] = commits_per_repo_root.get(rr, 0) + 1

    repo_leaderboard: list[dict[str, Any]] = []
    for rroot, rrec in repo_agg.items():
        ai_oids_r = rrec["ai_oids"]
        ai_rev_r = sum(1 for oid in ai_oids_r if oid in global_reverts)
        csurv_r = round(100.0 * (len(ai_oids_r) - ai_rev_r) / len(ai_oids_r), 1) if ai_oids_r else 100.0
        add_30d, surv_30d = per_repo_line_surv.get(rroot, (0, 0))
        lsurv_r = round(100.0 * surv_30d / add_30d, 1) if add_30d > 0 else None
        repo_leaderboard.append({
            "repo_name": rrec["repo_name"],
            "lane": rrec["lane"],
            "sessions": rrec["sessions"],
            "verified_sessions": rrec["verified_sessions"],
            "patch_id_sessions": rrec["patch_id_sessions"],
            "sha_meta_sessions": rrec["sha_meta_sessions"],
            "window_sessions": rrec["window_sessions"],
            "result_file_sessions": rrec["result_file_sessions"],
            "high_burn_sessions": rrec["high_burn_sessions"],
            "protective_sessions": rrec["protective_sessions"],
            "control_plane_sessions": rrec["control_plane_sessions"],
            "commits": commits_per_repo_root.get(rroot, 0),
            "ai_commits": len(ai_oids_r),
            "ai_reverted": ai_rev_r,
            "commit_survival_pct": csurv_r,
            "added_lines_30d": add_30d,
            "surviving_lines_30d": surv_30d,
            "line_survival_30d_pct": lsurv_r,
            "generated_output": rrec["generated_output"],
            "verified_cost_usd": round(rrec["verified_cost_usd"], 2) if rrec["verified_has_cost"] else None,
            "high_burn_cost_usd": round(rrec["high_burn_cost_usd"], 2) if rrec["high_burn_has_cost"] else None,
            "worst_loop": rrec["worst_loop"],
        })
    repo_leaderboard.sort(key=lambda x: (x["generated_output"], x["ai_commits"], x["commits"]), reverse=True)

    # Commit-level evidence stages: how many commits are linked by an exact receipt, by a SHA
    # seen in session metadata, or only by the time-window heuristic (strongest stage wins).
    commit_stage_counts = dict.fromkeys((*stage_rank, "UNLINKED"), 0)
    for c in all_commits:
        commit_stage_counts[commit_stage.get(c["oid"], "UNLINKED")] += 1
    # Writer v3 conservation: stage counts agree with the resolver and partition all commits; hint rows partition.
    cons = tad["conservation"]
    own = Counter(commit_stage[c["oid"]] for c in all_commits if c["oid"] in commit_stage and not (
        c["oid"] in imported_oids and c["oid"] not in transcript_exact and c["oid"] not in legacy_oids))
    cons["stage_exact_matches"] = own["EXACT"] == tad["exact_commits"]
    cons["stage_legacy_matches"] = own["LEGACY_HOOK_EXACT"] == legacy["legacy_hook_exact"]
    cons["stage_partition"] = sum(commit_stage_counts.values()) == len(all_commits)
    cons["hints_partition"] = hints["hook_rows_total"] == sum(v for k, v in hints.items() if k != "hook_rows_total")
    cons["ok"] = all(v for k, v in cons.items() if k != "ok")

    # Optional Zero-Coupling NoCheat Verdict Summary
    nc_summary: Optional[dict[str, Any]] = None
    if nocheat_verdicts:
        nc_counts = {"PASS": 0, "BLOCK": 0, "ABSTAIN": 0, "BASELINE_FAIL": 0}
        nc_surv = 0
        nc_t0 = 0
        for rec in nocheat_verdicts:
            v = str(rec.get("verdict") or "").upper()
            if v in nc_counts:
                nc_counts[v] += 1
            nc_surv += int(rec.get("survived_mutants") or 0)
            nc_t0 += int(rec.get("tier0_count") or 0)
        nc_summary = {
            "total": len(nocheat_verdicts),
            "verdicts": nc_counts,
            "survived_mutants_flagged": nc_surv,
            "tier0_findings_flagged": nc_t0,
        }

    feed_session_rows = [r for fd in feed_days for r in fd["session_list"]]
    surviving_efficiency = compute_surviving_efficiency(
        sessions,
        commits_by_oid,
        t30d_per_oid,
        as_of_epoch=eff_as_of_ep,
        min_age_days=30,
    )
    bloat_summary = analyze_bloat(feed_session_rows, top=10, min_turns=2)
    format_warnings = log_format.format_warnings(sessions)
    background = log_format.background_requests(sessions)
    unrecorded = log_format.unrecorded_buckets(sessions)
    silent = len(given_up - enumeration_failed)
    if silent:
        author_filter["status"] = "PARTIAL"
        author_filter["warning"] = " ".join(filter(None, (author_filter["warning"], (
            f"UNVERIFIED: Git does not answer in {silent} repos; lines, survival and reverts of their commits that are "
            "not known from an earlier build are not measured in this build, not zero."))))

    return {
        "schema": SCHEMA_VERSION,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "harvest_stats": harvest_stats,
        "discovered_repos_count": len(all_repos),
        "workspace_task_count": (workspace_ctx or {}).get("task_count", 0),
        "totals": {
            "measured_buckets": total_buckets.to_dict(),
            "api_equiv_cost_usd": round(total_cost_usd, 2) if total_has_cost else None,
            "cost_disclaimer": "PRICED_SUBSET_ESTIMATE_NOT_BILL_INCLUDES_ALIAS_TIERS",
            "pricing_coverage": pricing_coverage,
            "cost_subtotals": cost_subtotals,
            "commits": len(all_commits),
            "episodes": len(episodes),
            "handoffs": len(handoffs or []),
            "measured_4bucket_sessions": sum(r["sessions"] for r in model_rows),
            "unexposed_sessions": unexposed_sessions,
            "unexposed_turns": unexposed_turns,
            "estimated_transcript": est_tx_stats,
            "causality_breakdown": {
                **causality_counts,
                "provenance_receipts_count": len(provenance_records or []),
            },
            "durability": durability_summary,
            "codex_sqlite_only_threads": sqlite_only_sessions,
            "codex_sqlite_diagnostics": harvest_stats.get("codex_sqlite_diagnostics"),
            "codex_sqlite_cumulative_tokens_unbucketed": sqlite_only_cumulative,
            "codex_sqlite_only_by_model": sqlite_only_by_model,
            "codex_roles": codex_roles,
            "author_filter": author_filter,
            "hub_cwd_inference": hub_inference,
            "attribution_breakdown": attribution_summary,
            "commit_stage_counts": commit_stage_counts,
            "transcript_attribution_diagnostics": tad,
            **({"format_warnings": format_warnings} if format_warnings else {}),
            **({"claude_background": background} if background else {}),
            **({"unrecorded_buckets": unrecorded} if unrecorded else {}),
        },
        "models": model_rows,
        "surviving_efficiency": surviving_efficiency,
        "bloat": bloat_summary,
        "repo_leaderboard": repo_leaderboard[:25],
        "nocheat_summary": nc_summary,
        "heatmap": heatmap_days,
        "futile_burn": futile_burn[:25],
        "burden_episodes": burden_episodes[:25],
        "feed": feed_days,
        # Two-tier telemetry over all measured 4-bucket sessions (all-time; `summary` recomputes per window)
        **telemetry_tiers(feed_session_rows),
    }
