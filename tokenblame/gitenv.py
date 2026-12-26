"""Environment for read-only child `git` processes."""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any, Mapping, Optional

#: A full commit id. Anything else from a file (a ledger) could be an option to git, such as `--output=<file>`.
FULL_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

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
    # A repository's own config can name programs to run. These stay off; what else could start one is closed by
    # `clean_git_env` and by `--no-textconv` / `--no-ext-diff` where a patch is printed.
    "log.showSignature=false",
    "core.fsmonitor=",  # empty, not `false`: before git 2.36 the value is the name of a command
    "diff.submodule=short",  # `diff` runs a second git in the submodule, under the submodule's own config
    "fetch.bundleURI=",
)

#: A partial clone must not fetch what it lacks (that runs the transport its config names, and is not offline).
#: Git before 2.45 does not know the first one; there no protocol is allowed.
_NO_FETCH = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_TERMINAL_PROMPT": "0"}


def pin_diff_config(cmd: list[str]) -> list[str]:
    """Return `cmd` with `-c key=value` diff/blame settings inserted right after a leading `git`."""
    if not cmd or cmd[0] != "git":
        return list(cmd)
    pins: list[str] = []
    for kv in _PINNED_CONFIG:
        pins += ["-c", kv]
    return [cmd[0], *pins, *cmd[1:]]


class NoAnswer(subprocess.SubprocessError):
    """Git waits for ever in this repository. No caller remembers anything about it: it is not a slow commit."""


#: The repositories that were given up in this build.
given_up: set[str] = set()


def run_git(cmd: list[str], **kw: Any) -> "subprocess.CompletedProcess[Any]":
    """`subprocess.run` for a git child with the settings above. When a time limit ends a call, the repository gets two
    small questions, which read its settings, HEAD, object folders and attributes. If one of them stays without an answer
    too, the repository is not asked again in this build."""
    repo = cmd[cmd.index("-C") + 1] if "-C" in cmd else ""
    if repo in given_up:
        raise NoAnswer(repo)
    try:
        return subprocess.run(pin_diff_config(cmd), **utf8_text(kw))
    except subprocess.TimeoutExpired:
        try:
            for ask in (["rev-parse", "-q", "--verify", "HEAD^{commit}"], ["check-attr", "diff", "--", "x"]) if repo else ():
                subprocess.run(pin_diff_config(["git", "--no-optional-locks", "-C", repo, *ask]), capture_output=True,
                               timeout=3, env=clean_git_env())
        except subprocess.TimeoutExpired:
            given_up.add(repo)
            raise NoAnswer(repo) from None
        raise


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
    """Copy of the environment without any inherited `GIT_*` variable, plus the ones that forbid a fetch.

    Hooks run inside a git process that exports GIT_DIR / GIT_INDEX_FILE / GIT_WORK_TREE etc.
    A child `git -C <repo>` that inherits them reads the *parent's* repository, so provenance
    and survival would be computed against the wrong repo.
    """
    src = os.environ if base is None else base
    return {**{k: v for k, v in src.items() if not k.startswith("GIT_")}, **_NO_FETCH}
