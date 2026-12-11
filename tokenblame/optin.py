"""Doctor guidance for opt-in settings: what each one turns on, whether it is set, and, when it is not, an
export line derived from TokenBlame's own harvest cache (read-only). No evidence means no guess."""
from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path, PurePath, PurePosixPath
import re
import shlex
import sqlite3
from typing import Any, Iterable, Optional

from tokenblame.config import path_flavour, path_within, pure_path
from tokenblame.fsutil import sqlite_uri
from tokenblame.harvesters import harvest_cache_path

ENABLES = {
    "TOKENBLAME_RESULT_ROOTS": "RESULT_FILE_OUTCOME: a session with no commit link that wrote a report "
                               "(REPORT.md, *_REPORT.md, READOUT*.json, AUTOPSY.md, REVIEW_*.md) under one of these "
                               "directories counts as finished work instead of high-burn or exploration",
    "TOKENBLAME_REPORT_COMMAND": "also counts a report named by `<command> --report-path <file>` (with "
                                 "TOKENBLAME_RESULT_ROOTS), not only files the session wrote itself",
    "TOKENBLAME_CONTROL_PLANE_PATHS": "the CONTROL_PLANE bucket (sessions under these paths with no outcome leave "
                                      "the high-burn queue) and the control_plane summary column: share of "
                                      "API-equivalent spend in sessions under these paths (agent config, "
                                      "orchestration, tooling repos)",
}
EXAMPLES = {
    "TOKENBLAME_RESULT_ROOTS": "export TOKENBLAME_RESULT_ROOTS='~/work/results-*'",
    "TOKENBLAME_REPORT_COMMAND": "export TOKENBLAME_REPORT_COMMAND='mytool send --type done'",
    "TOKENBLAME_CONTROL_PLANE_PATHS": "export TOKENBLAME_CONTROL_PLANE_PATHS='<your agent-config or tooling dirs>'",
}
_DATE_RUN = re.compile(r"\d{6,}")
_MAX_HOLDER_DEPTH = 4  # a dated holder counts only within 3 levels above the file's folder


def _candidates(out_dir: Path) -> list[dict[str, Any]]:
    db = harvest_cache_path(out_dir)
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(sqlite_uri(db, "mode=ro"), uri=True)
        try:
            rows = conn.execute("SELECT records_json FROM file_cache").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out: list[dict[str, Any]] = []
    for (rj,) in rows:
        if "result_candidates" not in rj or '"path"' not in rj:
            continue
        try:
            recs = json.loads(rj)
        except ValueError:
            continue
        for r in recs if isinstance(recs, list) else []:
            for c in (r.get("result_candidates") or []) if isinstance(r, dict) else []:
                if isinstance(c, dict) and isinstance(c.get("path"), str):
                    out.append(c)
    return out


def _scratch_roots() -> list[PurePath]:
    """System temp roots: deliverables written there are scratch, never a results directory. The POSIX roots
    stay POSIX on any host (transcripts keep the paths of the OS that wrote them); the host's own temp
    directories are added in the host's rules."""
    import tempfile

    roots: set[PurePath] = {PurePosixPath(p) for p in ("/tmp", "/var/tmp", "/private/tmp", "/private/var/tmp",
                                                       "/var/folders", "/private/var/folders")}
    for p in (tempfile.gettempdir(), os.environ.get("TMPDIR") or ""):
        if p:
            roots.add(pure_path(str(Path(p).resolve())))
    return sorted(roots, key=str)


def _under_any(path: str, roots: list[PurePath]) -> bool:
    return any(path_within(path, str(r)) for r in roots)


def _display(path: str, home: str) -> str:
    """`path` with a leading home directory shown as `~` (in the path's own rules)."""
    if not path_within(path, home):
        return path
    rel = pure_path(path).relative_to(pure_path(home))
    sep = path_flavour(path).sep
    return "~" if not rel.parts else "~" + sep + str(rel)


def _holder(p: PurePath, home: PurePath) -> Optional[PurePath]:
    """The directory a deliverable's per-task folder sits in: the shallowest ancestor whose name carries a date
    stamp (`results-20261209/282/x/REPORT.md` -> `results-20261209`), else the grandparent. None when that is
    too broad (home, or one level below home or the filesystem root) or lies under a hidden directory.
    `p` and `home` are pure paths; a `home` of another flavour than `p` is never its ancestor."""
    base = home if type(home) is type(p) and home in p.parents else type(p)(p.anchor)
    rel = p.relative_to(base).parts
    if any(part.startswith(".") for part in rel[:-1]):
        return None
    near = list(p.parents)[1:_MAX_HOLDER_DEPTH]  # grandparent .. great-great-grandparent of the file
    holder = next((anc for anc in reversed(near) if base in anc.parents and _DATE_RUN.search(anc.name)),
                  p.parent.parent)
    if holder == base or base not in holder.parents or len(holder.relative_to(base).parts) < 2:
        return None
    return holder


def _suggest_result_roots(cands: Iterable[dict[str, Any]], home: Path) -> tuple[Optional[str], int, list]:
    """Directories that hold per-task result folders, date stamps generalised to `*`, from written deliverables
    and `--report-path` claims. Scratch (system temp) and tool state (hidden directories) are left out; a pattern
    needs at least two files behind it. Returns (value, files behind it, [[pattern, files], ...])."""
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    scratch = _scratch_roots()
    for c in cands:
        if c.get("via") not in ("write", "report") or c["path"] in seen:
            continue
        seen.add(c["path"])
        if _under_any(c["path"], scratch):
            continue
        p = pure_path(c["path"])  # the transcript's own path rules, never the host's
        holder = _holder(p, pure_path(str(home)))
        if holder is not None:
            counts[str(holder.parent / _DATE_RUN.sub("*", holder.name))] += 1
    picked = [(pat, n) for pat, n in counts.most_common(3) if n >= 2]
    if not picked:
        return None, 0, []
    shown = [[_display(pat, str(home)), n] for pat, n in picked]
    return os.pathsep.join(s for s, _ in shown), sum(n for _, n in picked), shown


def _suggest_report_command(cands: Iterable[dict[str, Any]]) -> tuple[Optional[str], int]:
    """The most common `--report-path` command shape, keeping only options whose value never varies."""
    shapes: dict[tuple[str, ...], list[dict[str, str]]] = {}
    for c in cands:
        if c.get("via") == "report" and c.get("words"):
            shapes.setdefault(tuple(str(w) for w in c["words"]), []).append(dict(c.get("opts") or {}))
    if not shapes:
        return None, 0
    words, opts_list = max(shapes.items(), key=lambda kv: len(kv[1]))
    if len(opts_list) < 2:
        return None, len(opts_list)
    stable = {k: v for k, v in opts_list[0].items() if all(o.get(k) == v for o in opts_list[1:])}
    toks = list(words) + [t for k in sorted(stable) for t in (k, stable[k])]
    return " ".join(toks), len(opts_list)


def optional_settings(out_dir: Path) -> dict[str, dict[str, Any]]:
    home = Path(os.path.expanduser("~"))
    cands: Optional[list[dict[str, Any]]] = None
    report: dict[str, dict[str, Any]] = {}
    for name in ENABLES:
        val = os.environ.get(name, "").strip()
        row: dict[str, Any] = {"set": bool(val), "value": val or None, "enables": ENABLES[name],
                               "export": None, "evidence_files": 0, "example": EXAMPLES[name]}
        if not val and name != "TOKENBLAME_CONTROL_PLANE_PATHS":
            if cands is None:
                cands = _candidates(out_dir)
            if name == "TOKENBLAME_RESULT_ROOTS":
                sugg, n, row["patterns"] = _suggest_result_roots(cands, home)
            else:
                sugg, n = _suggest_report_command(cands)
            row["evidence_files"] = n
            if sugg:
                row["export"] = f"export {name}={shlex.quote(sugg)}"
        report[name] = row
    return report


def optional_settings_lines(report: dict[str, dict[str, Any]]) -> list[str]:
    lines = ["- Optional settings (off until set; see docs/advanced.md):"]
    for name, r in report.items():
        if r["set"]:
            lines.append(f"  - {name}: set ({r['value']})")
            continue
        lines.append(f"  - {name}: not set. Turns on {r['enables']}.")
        if r["export"]:
            per = "; ".join(f"{pat}: {n} files" for pat, n in r.get("patterns") or [])
            lines.append(f"    From {r['evidence_files']} cached deliverable records{f' ({per})' if per else ''}:")
            lines.append(f"    {r['export']}")
        else:
            lines.append(f"    No evidence in the harvest cache to derive a value; for example: {r['example']}")
    return lines
