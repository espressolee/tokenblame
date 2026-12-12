"""3-Way Attribution Joiner: Full Local Git Repos + Token Archive + Outcome Ledger."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
import datetime as dt
import hashlib
import json
import ntpath
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any, Optional

from tokenblame.config import (
    WORKSPACE_LANE,
    lane_labels,
    matches_path_pattern,
    path_flavour,
    path_key,
    path_within,
    pure_path,
    control_plane_paths,
    protective_paths,
    protective_tokens,
    result_roots,
)
from tokenblame.config import report_command as _config_report_command
from tokenblame.config import scan_roots as _config_scan_roots
from tokenblame.fsutil import sqlite_uri
from tokenblame.gitenv import DIFF_ALGORITHM, clean_git_env, pin_diff_config, utf8_text
from tokenblame.harvesters import IncrementalCache
from tokenblame.provenance import resolve_main_from_git_file as _resolve_main_from_git_file
from tokenblame.schema import (
    ESTIMATED_PRICING_SOURCE,
    SCHEMA_VERSION,
    USER_PRICING_SOURCE,
    SessionRecord,
    TokenBuckets,
    is_placeholder_model,
    resolve_local_tz,
    unknown_model_for,
)
from tokenblame.bloat import analyze_bloat
from tokenblame.survival import (
    REVERT_SUBJ_RE,
    _empty_coverage,
    _merge_coverage,
    compute_surviving_efficiency,
    measure_30d_line_survival,
    measure_cohort_line_survival,
    scan_repo_reverts,
)
from tokenblame.telemetry import telemetry_tiers

SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")


def _git_run(cmd: list[str], **kw: Any) -> "subprocess.CompletedProcess[str]":
    """Run a read-only git child with every inherited `GIT_*` variable removed."""
    kw.setdefault("env", clean_git_env())
    return subprocess.run(pin_diff_config(cmd), **utf8_text(kw))

# Evidence stage -> attribution name. Only an exact hook receipt (or a same-day episode record)
# is "VERIFIED_OUTCOME"; SHA-in-transcript and time-window links keep their own names so a
# heuristic join is never reported as verified.
TIER_ATTRIBUTION = {
    "EXACT_HOOK_OID": "VERIFIED_OUTCOME",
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
            conn = sqlite3.connect(sqlite_uri(bw_db, "mode=ro"), uri=True)
            rows = conn.execute("SELECT task_id FROM bot_work").fetchall()
            conn.close()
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
        if not root.exists():
            continue
        default_lane = labels.get(root.name, root.name)
        if (root / ".git").exists():
            candidates.append((root, default_lane))
        try:
            for child in root.iterdir():
                if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                    candidates.append((child, default_lane))
        except OSError:
            pass

    for p_str in extra_paths or []:
        p = Path(p_str)
        if p.exists() and (p / ".git").exists() and str(p) != home_str:
            candidates.append((p, WORKSPACE_LANE))

    for cpath, default_lane in candidates:
        c_str = str(cpath.resolve())
        if c_str == home_str:
            continue
        git_entry = cpath / ".git"
        if git_entry.is_file():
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
    if p.exists() and path_key(s) != home_key:
        for anc in (p, *p.parents):
            anc_str = str(anc)
            if (path_key(anc_str) == home_key or anc_str in ("/", "/Users") or anc.parent == anc
                    or not below(anc_str)):
                break
            git_entry = anc / ".git"
            if git_entry.is_dir():
                root = known(anc_str) or anc_str
                lane, rname = repo_map.get(root, ("Projects", anc.name))
                return (root, lane, rname)
            if git_entry.is_file():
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
    if not p.exists():
        return True
    for anc in (p, *p.parents):
        if (anc / ".git").exists():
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


def _record_linked_diff_bytes(sessions: list[SessionRecord], commits_by_oid: dict[str, dict[str, Any]]) -> None:
    """Set commit['diff_bytes'] = UTF-8 bytes of `git log -p` for each commit linked to a measured session,
    read-only, one git call per chunk of 100 OIDs per live repository. Unreadable chunks stay without it."""
    by_repo: dict[str, list[str]] = {}
    for s in sessions:
        if s.status != "MEASURED":
            continue
        for oid in s.linked_oids:
            c = commits_by_oid.get(oid)
            if c and c.get("repo_root") and "diff_bytes" not in c:
                lst = by_repo.setdefault(c["repo_root"], [])
                if oid not in lst:
                    lst.append(oid)
    for repo, oids in by_repo.items():
        if not os.path.isdir(repo):
            continue
        oids = oids[:DIFF_BYTES_MAX_PER_REPO]
        for i in range(0, len(oids), DIFF_BYTES_CHUNK):
            chunk = oids[i:i + DIFF_BYTES_CHUNK]
            try:
                p = _git_run(
                    ["git", "--no-optional-locks", "-C", repo, "log", "--no-walk=unsorted", "-p", "--no-color",
                     "--no-ext-diff", "--no-textconv", "--format=COMMIT:%H", *chunk],
                    capture_output=True, text=True, timeout=30, check=False,
                )
            except Exception:
                continue
            if p.returncode != 0:
                continue
            cur = None
            sizes: dict[str, int] = {}
            for line in p.stdout.splitlines():
                if line.startswith("COMMIT:") and len(line) >= 47:
                    cur = line[7:].strip()
                    sizes.setdefault(cur, 0)
                elif cur is not None:
                    sizes[cur] += len(line.encode("utf-8", errors="replace")) + 1
            for oid, n in sizes.items():
                if oid in commits_by_oid:
                    commits_by_oid[oid]["diff_bytes"] = n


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
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "worktree", "list", "--porcelain"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except Exception:
        return []
    if proc.returncode != 0:
        return []
    heads: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith("HEAD "):
            oid = line.split(" ", 1)[1].strip()
            if re.fullmatch(r"[0-9a-f]{40}", oid) and oid not in heads:
                heads.append(oid)
    return heads


def _repo_cache_key(repo_root: str, head_oid: str, wt_heads: list[str]) -> str:
    """HEAD + every ref tip + every worktree HEAD, hashed."""
    refs = ""
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "for-each-ref", "--format=%(refname) %(objectname)"],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if proc.returncode == 0:
            refs = proc.stdout
    except Exception:
        pass
    digest = hashlib.sha256((refs + "|" + ",".join(sorted(wt_heads))).encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{head_oid}:{digest}"


_NO_PROBE = object()
_PROBE_WORKERS = 8


def _probe_one_repo(repo_root: str) -> Optional[tuple[str, list[str]]]:
    """(commit-cache key, worktree HEADs) of one repo, or None when it has no HEAD.

    The commit log spans every ref and every linked worktree's HEAD, so the key must too: keying on this
    checkout's HEAD alone served a stale list after a commit on another branch / linked worktree."""
    if not os.path.isdir(repo_root):
        return None
    try:
        hp = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=3, check=False,
        )
    except Exception:
        return None
    head_oid = hp.stdout.strip() if hp.returncode == 0 else ""
    if not head_oid:
        return None
    wt_heads = _worktree_heads(repo_root)
    return (_repo_cache_key(repo_root, head_oid, wt_heads), wt_heads)


def _probe_repos(repo_roots: list[str]) -> dict[str, Optional[tuple[str, list[str]]]]:
    """Probe many repos at once: each probe is three short read-only git children that wait on I/O,
    so a warm build with dozens of repos no longer pays for them one after another."""
    if len(repo_roots) <= 1:
        return {r: _probe_one_repo(r) for r in repo_roots}
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=min(_PROBE_WORKERS, len(repo_roots))) as pool:
        return dict(zip(repo_roots, pool.map(_probe_one_repo, repo_roots)))


def _fetch_repo_commits_cached(
    repo_root: str,
    lane: str,
    repo_name: str,
    cache: Optional[IncrementalCache],
    since: str = "2025-10-01",
    probe: Any = _NO_PROBE,
) -> list[dict[str, Any]]:
    """Fetch non-merge commits from repo_root with HEAD-based cache (`probe`: one result of `_probe_repos`)."""
    if not os.path.isdir(repo_root):
        return []
    probed = _probe_one_repo(repo_root) if probe is _NO_PROBE else probe
    if not probed:
        return []
    head_oid, wt_heads = probed
    # The result also depends on the `--since` bound and on the day boundary (timezone).
    tz_tag = hashlib.sha256(
        f"{since}|{os.environ.get('TOKENBLAME_TZ', '')}|{resolve_local_tz()}".encode("utf-8")
    ).hexdigest()[:8]
    head_oid = f"{head_oid}:{tz_tag}"
    fetch_ok = False

    if cache is not None:
        cached = cache.get_repo_commits(repo_root, head_oid)
        if cached is not None:
            return cached

    commits: list[dict[str, Any]] = []
    try:
        proc = _git_run(
            ["git", "--no-optional-locks", "-C", repo_root, "log", "--all", *wt_heads, "--no-merges", f"--since={since}",
             "--format=%H\x1f%at\x1f%ct\x1f%s", "-n", "8000"],
            capture_output=True, text=True, timeout=8, check=False,
        )
        if proc.returncode == 0:
            fetch_ok = True
            for line in proc.stdout.splitlines():
                parts = line.split("\x1f", 3)
                if len(parts) != 4:
                    continue
                oid, at_str, ct_str, subj = parts
                try:
                    ep_sec = float(at_str)
                    committer_ep = float(ct_str)
                    local_tz = resolve_local_tz()
                    day = dt.datetime.fromtimestamp(ep_sec, tz=dt.timezone.utc).astimezone(local_tz).strftime("%Y-%m-%d")
                    iso_ts = dt.datetime.fromtimestamp(ep_sec, tz=dt.timezone.utc).astimezone(local_tz).isoformat()
                except Exception:
                    continue
                commits.append({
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
        oid = c["full_oid"]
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
) -> dict[str, Any]:
    """Perform full local Git discovery + 3-way attribution join with 4-tier classification."""
    # A provider placeholder id (MODEL_PLACEHOLDER_M<n>) is not a model: count its tokens under the
    # provider's unknown-model name. Records from a harvest cache written before the parser fix still carry it.
    for s in sessions:
        if is_placeholder_model(s.model):
            s.model = unknown_model_for(s.provider)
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
        s.canonical_repo_root = rroot
        s.lane = lane or s.lane or ("Non-Git" if rroot is None else "Projects")
        s.repo_name = rname

    # Collect commits from all discovered local Git repositories & merge with git-worklog commits
    commits_by_oid: dict[str, dict[str, Any]] = {c["oid"]: dict(c) for c in commits}
    if discover_repos and all_repos:
        cache = IncrementalCache(cache_db) if cache_db else None
        probes = _probe_repos(list(all_repos))
        try:
            for rroot, (lane, rname) in all_repos.items():
                for rc in _fetch_repo_commits_cached(rroot, lane, rname, cache, probe=probes.get(rroot)):
                    oid = rc["oid"]
                    if oid in commits_by_oid:
                        # Enrich missing subject / repo_root on existing gwl commit
                        ex = commits_by_oid[oid]
                        if ex.get("subject") == "(subject unavailable)":
                            ex["subject"] = rc["subject"]
                        if not ex.get("repo_root"):
                            ex["repo_root"] = rroot
                        if rname not in ex["repos"]:
                            ex["repos"].append(rname)
                    else:
                        commits_by_oid[oid] = rc
        finally:
            if cache:
                cache.close()

    all_commits = list(commits_by_oid.values())

    # Index commits by OID prefix, repo-scoped prefix, rebase signature, and sorted epoch
    commits_by_prefix: dict[str, str] = {}
    commits_by_repo_prefix: dict[tuple[str, str], str] = {}
    repo_epoch_index: dict[str, tuple[list[float], list[str]]] = {}
    tmp_by_repo: dict[str, list[tuple[float, str]]] = {}

    for c in all_commits:
        oid = c["oid"]
        rroot = c.get("repo_root")
        ep_sec = float(c.get("epoch_sec") or 0.0)
        for plen in (7, 8, 10):
            pref = oid[:plen]
            commits_by_prefix[pref] = oid
            if rroot:
                commits_by_repo_prefix[(rroot, pref)] = oid
        if rroot and ep_sec > 0:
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
        s.causality_tier = "NONE"
        if s.session_id:
            sessions_by_id.setdefault(s.session_id, []).append(s)
        if s.canonical_repo_root:
            sessions_by_repo.setdefault(s.canonical_repo_root, []).append(s)

    receipt_claims: list[tuple[str, float, list[SessionRecord], list[str]]] = []
    oid_claimants: dict[str, set[str]] = {}
    for pr in provenance_records or []:
        raw_oid = str(pr.get("commit_oid") or "")
        pr_repo = str(pr.get("repo_root") or "").rstrip("/")
        oid_src = str(pr.get("oid_source") or "")
        # Only receipts that PROVE the OID from the git command's own stdout may be EXACT. Lines
        # with no `oid_source` (older ledgers) or a recency guess are never exact evidence.
        if not raw_oid or pr.get("ambiguous") is True or oid_src != "stdout_oid":
            continue
        # v2.2.4: only the ORIGINAL full OID present among collected commits is exact. A rewritten
        # commit (rebase/amend) that merely shares author epoch + subject is NOT evidence of the same
        # change (audit A2-A4), so it is left to the lower, independent tiers.
        if raw_oid not in commits_by_oid:
            continue
        matched_oids: list[str] = [raw_oid]

        # Exact hook attribution requires a direct session_id match; unmatched receipts
        # fall through to TIME_WINDOW_HEURISTIC rather than claiming EXACT_HOOK_OID.
        sid = str(pr.get("session_id") or "")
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
    for pr_repo, pr_epoch, targets, matched_oids in receipt_claims:
        for moid in matched_oids:
            if moid in contested_oids:
                continue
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

    verified_tx_oids: dict[int, list[str]] = {}
    for s in sessions:
        if not s.transcript_oids:
            continue
        matched_tx: list[str] = []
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
            c_repo = commits_by_oid[full].get("repo_root")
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

    # Pass 2: 3-tier causality resolution, midnight-safe time-window join & 4-category classification
    # Per-commit evidence stage (strongest stage wins across sessions): EXACT > SHA_META > WINDOW.
    stage_rank = {"EXACT": 3, "SHA_META": 2, "WINDOW": 1}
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
        linked_oids: set[str] = set()
        blocked_base_oids: set[str] = set()
        if s.provenance_oids:
            linked_oids.update(s.provenance_oids)
            s.causality_tier = "EXACT_HOOK_OID"
            for _o in s.provenance_oids:
                _note_stage(_o, "EXACT")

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
            # Only a commit authored AFTER the session start can be its output. `epoch_sec` is the
            # last turn (session end), so the start is read from `timestamp`; with no usable start
            # or commit time the SHA cannot be validated and is treated as a base (fail closed).
            if sha_full:
                start_ep = _to_seoul_day_epoch(s.timestamp)[1] or 0.0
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

        if s.status == "UNEXPOSED_LOCALLY":
            s.attribution = "UNEXPOSED"
            continue

        linked_attr = attribution_for_tier(s.causality_tier)
        if s.bucket_fidelity == "total_only":
            s.attribution = linked_attr if (linked_oids or linked_eps) else "REPO_EXPLORATION"
            continue

        scost = s.buckets.estimate_cost_usd(s.model, speed_tier=s.speed_tier) or 0.0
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
                ai_oids_all.add(oid)
                c_obj = commits_by_oid.get(oid)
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
                head_oid = ""
                try:
                    hp = _git_run(
                        ["git", "--no-optional-locks", "-C", rroot, "rev-parse", "HEAD"],
                        capture_output=True, text=True, timeout=2, check=False,
                    )
                    if hp.returncode == 0:
                        head_oid = hp.stdout.strip()
                except Exception:
                    continue
                if not head_oid:
                    continue
                recent_ai = ai_oids_by_repo.get(rroot, [])
                all_ai_repo = ai_commits_all_by_repo.get(rroot, [])
                oids_sig_src = "|".join(sorted(recent_ai)) + "||" + "|".join(sorted(str(x.get("oid") or "") for x in all_ai_repo))
                oids_digest = hashlib.sha256(oids_sig_src.encode("utf-8")).hexdigest()[:12]
                # reverts may land on any ref or linked worktree, not only on this checkout's HEAD
                ref_key = _repo_cache_key(rroot, head_oid, _worktree_heads(rroot))
                surv_cache_key = f"{ref_key}|asof:{as_of_day}|oids:{oids_digest}|diff:{DIFF_ALGORITHM}"
                cached_surv = scache.get_repo_survival(rroot, surv_cache_key) if scache else None
                # historical_v5 adds per_oid on cohorts (v4: PENDING_UNMERGED; v3: coverage counters)
                if cached_surv is None or cached_surv.get("cohort_schema") != "historical_v5":
                    rev_map = (cached_surv or {}).get("reverts") if cached_surv else scan_repo_reverts(rroot, commits_grouped_by_repo[rroot])
                    lsurv = (
                        measure_30d_line_survival(rroot, recent_ai, snapshot_oid=head_oid)
                        if recent_ai
                        else {"added_lines": 0, "surviving_lines": 0, "unobserved_lines": 0}
                    )
                    cohorts_r = measure_cohort_line_survival(
                        rroot, all_ai_repo, as_of_epoch=eff_as_of_ep, ref=head_oid
                    )
                    cached_surv = {"cohort_schema": "historical_v5", "as_of_day": as_of_day, "reverts": rev_map, "line_survival": lsurv, "cohorts": cohorts_r}
                    if scache is not None:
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
        if not s.linked_oids:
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

    ai_reverted_cnt = sum(1 for oid in ai_oids_all if oid in global_reverts)
    durability_summary = {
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
    _record_linked_diff_bytes(sessions, commits_by_oid)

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
        "EXACT_HOOK_OID": 0,
        "GIT_SHA_META": 0,
        "TIME_WINDOW_HEURISTIC": 0,
        "EPISODE_DAY_MATCH": 0,
        "RESULT_FILE": 0,
        "NONE": 0,
    }
    sqlite_only_sessions = 0
    sqlite_only_cumulative = 0

    attr_cats: dict[str, dict[str, Any]] = {
        cat: {"sessions": 0, "buckets": TokenBuckets(), "cost_usd": 0.0, "has_cost": False}
        for cat in (
            "VERIFIED_OUTCOME", "SHA_META_OUTCOME", "WINDOW_OUTCOME", "RESULT_FILE_OUTCOME",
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
            continue

        causality_counts[s.causality_tier if s.causality_tier in causality_counts else "NONE"] += 1

        total_buckets.add(s.buckets)
        scost = s.buckets.estimate_cost_usd(s.model, speed_tier=s.speed_tier)
        if scost is None and s.imported_cost_usd is not None:
            scost = s.imported_cost_usd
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
        scost = s.buckets.estimate_cost_usd(s.model, speed_tier=s.speed_tier)
        if scost is None and s.imported_cost_usd is not None:
            scost = s.imported_cost_usd
        if s.attribution == "VERIFIED_OUTCOME":
            rrec["verified_sessions"] += 1
            if scost is not None:
                rrec["verified_cost_usd"] += scost
                rrec["verified_has_cost"] = True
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
    commit_stage_counts = {"EXACT": 0, "SHA_META": 0, "WINDOW": 0, "UNLINKED": 0}
    for c in all_commits:
        commit_stage_counts[commit_stage.get(c["oid"], "UNLINKED")] += 1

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
            "codex_sqlite_cumulative_tokens_unbucketed": sqlite_only_cumulative,
            "attribution_breakdown": attribution_summary,
            "commit_stage_counts": commit_stage_counts,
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
