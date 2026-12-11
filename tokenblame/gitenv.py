"""Environment for read-only child `git` processes."""
from __future__ import annotations

import os
from typing import Mapping, Optional


#: Diff algorithm pinned for every read-only git child, so survival, blame and numstat counts never depend on
#: the user's `diff.algorithm` (recorded in the IR as `durability.diff_algorithm`).
DIFF_ALGORITHM = "myers"

_PINNED_CONFIG = (
    f"diff.algorithm={DIFF_ALGORITHM}",
    "diff.indentHeuristic=true",  # git's default; a user value changes which duplicate-line run a hunk takes
    "diff.renames=false",
    # (a user's blame.ignoreRevsFile is cleared at the blame call site with `--ignore-revs-file=`; `-c` cannot)
    "blame.markIgnoredLines=false",
    "blame.markUnblamableLines=false",
)


def pin_diff_config(cmd: list[str]) -> list[str]:
    """Return `cmd` with `-c key=value` diff/blame settings inserted right after a leading `git`."""
    if not cmd or cmd[0] != "git":
        return list(cmd)
    pins: list[str] = []
    for kv in _PINNED_CONFIG:
        pins += ["-c", kv]
    return [cmd[0], *pins, *cmd[1:]]


def utf8_text(kw: dict) -> dict:
    """`subprocess.run` keyword arguments that decode a text-mode git child's output as UTF-8.

    Git writes paths and messages as UTF-8 on every OS; Python's text mode would otherwise use the locale
    encoding, which on Windows is the ANSI code page (cp1252): `café` comes back as `cafÃ©`, and a path handed
    back to git no longer exists. `surrogateescape` keeps any non-UTF-8 byte round-trippable."""
    if kw.get("text") or kw.get("universal_newlines"):
        kw.setdefault("encoding", "utf-8")
        kw.setdefault("errors", "surrogateescape")
    return kw


def clean_git_env(base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Copy of the environment without any `GIT_*` variable.

    Hooks run inside a git process that exports GIT_DIR / GIT_INDEX_FILE / GIT_WORK_TREE etc.
    A child `git -C <repo>` that inherits them reads the *parent's* repository, so provenance
    and survival would be computed against the wrong repo.
    """
    src = os.environ if base is None else base
    return {k: v for k, v in src.items() if not k.startswith("GIT_")}
