"""Optional, environment-driven settings. Every integration is OFF unless its variable is set."""
from __future__ import annotations

import fnmatch
import json
import ntpath
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import posixpath
import shlex
from typing import Any, Optional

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
    """Shell-style path patterns from env var `name` (os.pathsep-separated, `~` expanded); [] when unset.

    Each pattern is normalized in its own path rules (`path_flavour`), never the host's: a POSIX pattern such
    as `/srv/agents/*` matches POSIX transcript paths on a Windows host too, and `C:/x` becomes `C:\\x`."""
    out: list[str] = []
    for part in os.environ.get(name, "").split(os.pathsep):
        part = part.strip()
        if part:
            if part.startswith("~"):
                part = os.path.expanduser(part)
            out.append(path_flavour(part).normpath(part))
    return out


def looks_absolute(path: Any) -> bool:
    """True for a POSIX absolute path, a Windows drive path (`C:\\x`, `C:/x`) or a UNC path. Pure string test."""
    s = str(path or "")
    if s.startswith("/") or s.startswith("\\\\"):
        return True
    return len(s) >= 3 and s[0].isalpha() and s[1] == ":" and s[2] in "\\/"


def is_windows_path(path: Any) -> bool:
    """True for a Windows drive (`C:...`) or UNC (`\\\\host\\share`) path. Pure string test, host-independent."""
    s = str(path or "")
    return s.startswith("\\\\") or (len(s) >= 2 and s[0].isalpha() and s[1] == ":")


def path_flavour(path: Any):
    """`ntpath` for a Windows-shaped path, else `posixpath`. A path recorded in a transcript keeps the rules
    of the OS that wrote it, whatever OS reads it: `os.path` would turn `/home/x` into `\\home\\x` on Windows."""
    return ntpath if is_windows_path(path) else posixpath


def path_key(path: Any) -> str:
    """Comparison key: normalized in the path's own flavour; a Windows path is also case- and slash-folded."""
    mod = path_flavour(path)
    return mod.normcase(mod.normpath(str(path)))


def pure_path(path: Any):
    """`PureWindowsPath` or `PurePosixPath` of `path`, chosen by `path_flavour` (no filesystem access)."""
    return (PureWindowsPath if path_flavour(path) is ntpath else PurePosixPath)(str(path))


def path_within(path: Any, root: Any, strictly: bool = False) -> bool:
    """True when `path` is `root` or lies below it (with `strictly`, only below it). Both are read in their own
    path rules, so a Windows pair compares case- and slash-insensitively; paths of different flavours never match."""
    if not path or not root:
        return False
    mod = path_flavour(path)
    if path_flavour(root) is not mod:
        return False
    pk, rk = path_key(path), path_key(root)
    if pk == rk:
        return not strictly
    return pk.startswith(rk if rk.endswith(mod.sep) else rk + mod.sep)


def matches_path_pattern(path: Optional[str], patterns: list[str], strictly_below: bool = False) -> bool:
    """True when `path` (or one of its ancestors) matches one of `patterns` (fnmatch; `*` may span `/`).

    With `strictly_below`, only proper ancestors count, so the matching directory itself is excluded.
    A Windows-shaped path is compared case-insensitively and with `/` and `\\` as equals, as Windows does.
    """
    if not path or not patterns or not looks_absolute(path):
        return False
    mod = path_flavour(path)
    pure = PureWindowsPath if mod is ntpath else PurePosixPath
    p = pure(mod.normpath(str(path)))
    pats = [ntpath.normcase(pat) for pat in patterns] if mod is ntpath else patterns
    cands = list(p.parents) if strictly_below else [p, *p.parents]
    for anc in cands:
        a = mod.normcase(str(anc))
        if anc.parent == anc:  # filesystem root ("/" or "C:\\")
            break
        if any(fnmatch.fnmatchcase(a, pat) for pat in pats):
            return True
    return False


# The value `none` (any case) turns a setting off, the same as leaving it unset; it is never read as a path.
_OFF = "none"


def _env_off(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() == _OFF


def board_root(path: Optional[Path]) -> Optional[Path]:
    """A board root; a path that names `<root>/board/handoff` itself is read as `<root>`."""
    if path is None:
        return None
    p = Path(path).expanduser()
    return p.parent.parent if p.name == "handoff" and p.parent.name == "board" else p


# Opt-in settings with no default value. Each is read at call time, so a change applies to the next build.
def wb_root() -> Optional[Path]:
    """`TOKENBLAME_WB_ROOT`: the handoff board root (its `board/handoff` directory may be given instead);
    None when unset or `none`."""
    if _env_off("TOKENBLAME_WB_ROOT"):
        return None
    return board_root(env_path("TOKENBLAME_WB_ROOT"))


def protective_paths() -> list[str]:
    """`TOKENBLAME_PROTECTIVE_PATHS`: high-burn sessions under these paths are PROTECTIVE_VERDICT."""
    return path_patterns("TOKENBLAME_PROTECTIVE_PATHS")


def protective_tokens() -> list[str]:
    """`TOKENBLAME_PROTECTIVE_TOKENS`: comma-separated path-component words (for example `audit,review`)."""
    return [t.lower() for t in env_list("TOKENBLAME_PROTECTIVE_TOKENS")]


def control_plane_paths() -> list[str]:
    """`TOKENBLAME_CONTROL_PLANE_PATHS`: sessions under these paths count as control-plane spend (the
    CONTROL_PLANE bucket); [] when unset or `none`."""
    if _env_off("TOKENBLAME_CONTROL_PLANE_PATHS"):
        return []
    return path_patterns("TOKENBLAME_CONTROL_PLANE_PATHS")


def result_roots() -> list[str]:
    """`TOKENBLAME_RESULT_ROOTS`: directories (patterns) whose deliverable files count as linked work;
    [] when unset or `none`."""
    if _env_off("TOKENBLAME_RESULT_ROOTS"):
        return []
    return path_patterns("TOKENBLAME_RESULT_ROOTS")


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
