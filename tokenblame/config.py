"""Optional, environment-driven settings. Every integration is OFF unless its variable is set, except the three
built-in fallbacks below (control plane, result roots, handoff board), which apply only when their directory exists."""
from __future__ import annotations

import fnmatch
import json
import os
from pathlib import Path
import shlex
from typing import Optional

# Generic scan directories under $HOME (documented in README).
DEFAULT_SCAN_DIRS = ("projects", "code", "dev", "src", "work", "repos", "GitHub")
DEFAULT_LANE_LABELS = {"projects": "Projects"}
WORKSPACE_LANE = "Workspace"


def env_path(name: str) -> Optional[Path]:
    """Return the path in env var `name`, or None when unset/empty."""
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.split(",") if p.strip()]


def scan_roots() -> list[Path]:
    """Default scan roots under $HOME plus `TOKENBLAME_SCAN_ROOTS` (os.pathsep-separated)."""
    roots = [Path.home() / d for d in DEFAULT_SCAN_DIRS]
    extra = os.environ.get("TOKENBLAME_SCAN_ROOTS", "")
    for part in extra.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser())
    return roots


def path_patterns(name: str) -> list[str]:
    """Shell-style path patterns from env var `name` (os.pathsep-separated, `~` expanded); [] when unset."""
    out: list[str] = []
    for part in os.environ.get(name, "").split(os.pathsep):
        part = part.strip()
        if part:
            out.append(os.path.normpath(os.path.expanduser(part)))
    return out


def matches_path_pattern(path: Optional[str], patterns: list[str], strictly_below: bool = False) -> bool:
    """True when `path` (or one of its ancestors) matches one of `patterns` (fnmatch; `*` may span `/`).

    With `strictly_below`, only proper ancestors count, so the matching directory itself is excluded.
    """
    if not path or not patterns or not str(path).startswith("/"):
        return False
    p = Path(os.path.normpath(str(path)))
    cands = list(p.parents) if strictly_below else [p, *p.parents]
    for anc in cands:
        a = str(anc)
        if a == "/":
            break
        if any(fnmatch.fnmatchcase(a, pat) for pat in patterns):
            return True
    return False


# Built-in fallbacks (v2.4), used only while the matching variable is unset and the directory exists. Each is a
# tuple of path parts below $HOME. A set variable always wins; `none` turns the fallback off.
DEFAULT_CONTROL_PLANE_PARTS = (".orca", "bots")  # each bot directory below it is control plane
DEFAULT_RESULT_ROOT_PARTS = ("lanes", "results-*")
DEFAULT_WB_HANDOFF_PARTS = ("projects", "research-workbench", "board", "handoff")
_OFF = "none"


def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _env_off(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() == _OFF


def default_control_plane_paths() -> list[str]:
    """Each directory below `~/<DEFAULT_CONTROL_PLANE_PARTS>` when that directory exists, else []."""
    base = _home().joinpath(*DEFAULT_CONTROL_PLANE_PARTS)
    return [str(base / "*")] if base.is_dir() else []


def default_result_roots() -> list[str]:
    """`~/lanes/results-*` when at least one such directory exists, else []."""
    pat = _home().joinpath(*DEFAULT_RESULT_ROOT_PARTS)
    return [str(pat)] if any(p.is_dir() for p in pat.parent.glob(pat.name)) else []


def default_wb_root() -> Optional[Path]:
    """The board root of `~/<DEFAULT_WB_HANDOFF_PARTS>` when that handoff directory exists, else None."""
    if _env_off("TOKENBLAME_WB_ROOT"):
        return None
    hdir = _home().joinpath(*DEFAULT_WB_HANDOFF_PARTS)
    return hdir.parent.parent if hdir.is_dir() else None


def board_root(path: Optional[Path]) -> Optional[Path]:
    """A board root; a path that names `<root>/board/handoff` itself is read as `<root>`."""
    if path is None:
        return None
    p = Path(path).expanduser()
    return p.parent.parent if p.name == "handoff" and p.parent.name == "board" else p


# Opt-in settings. Each is read at call time, so a change applies to the next build.
def protective_paths() -> list[str]:
    """`TOKENBLAME_PROTECTIVE_PATHS`: high-burn sessions under these paths are PROTECTIVE_VERDICT."""
    return path_patterns("TOKENBLAME_PROTECTIVE_PATHS")


def protective_tokens() -> list[str]:
    """`TOKENBLAME_PROTECTIVE_TOKENS`: comma-separated path-component words (for example `audit,review`)."""
    return [t.lower() for t in env_list("TOKENBLAME_PROTECTIVE_TOKENS")]


def control_plane_paths() -> list[str]:
    """`TOKENBLAME_CONTROL_PLANE_PATHS`: sessions under these paths count as control-plane spend (the
    CONTROL_PLANE bucket); unset -> `default_control_plane_paths()`."""
    if _env_off("TOKENBLAME_CONTROL_PLANE_PATHS"):
        return []
    return path_patterns("TOKENBLAME_CONTROL_PLANE_PATHS") or default_control_plane_paths()


def result_roots() -> list[str]:
    """`TOKENBLAME_RESULT_ROOTS`: directories (patterns) whose deliverable files count as linked work;
    unset -> `default_result_roots()`."""
    if _env_off("TOKENBLAME_RESULT_ROOTS"):
        return []
    return path_patterns("TOKENBLAME_RESULT_ROOTS") or default_result_roots()


def report_command() -> list[str]:
    """`TOKENBLAME_REPORT_COMMAND`: shell words of a command that names a session's own report with
    `--report-path`, for example `mytool send --type done`; [] when unset or unparsable."""
    raw = os.environ.get("TOKENBLAME_REPORT_COMMAND", "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return []


def lane_labels() -> dict[str, str]:
    """Directory name -> lane label; `TOKENBLAME_LANE_LABELS` is an optional JSON object."""
    labels = dict(DEFAULT_LANE_LABELS)
    raw = os.environ.get("TOKENBLAME_LANE_LABELS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
        except ValueError:
            extra = {}
        if isinstance(extra, dict):
            labels.update({str(k): str(v) for k, v in extra.items()})
    return labels
