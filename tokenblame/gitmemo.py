"""Remembered answers of read-only Git questions, keyed by everything the answer depends on.

An answer is stored only when Git gave one: a timeout or a Git error is asked again on the next build.
Repository state is read from Git's own files (HEAD, loose and packed refs, worktree HEADs, object directories),
so an unchanged repository costs a few file reads instead of several child processes. Anything this module cannot
read with confidence returns None and the caller asks Git.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from typing import Any, Iterable, Optional

#: Bump when a stored value changes its meaning. Never bump the harvest cache's schema for this: that would drop
#: the archive of transcripts that no longer exist on disk.
MEMO_REVISION = "1"
_HEX2 = re.compile(r"[0-9a-f]{2}")
_INCLUDE_PATH = re.compile(rb"(?i)^\s*(?:path|attributesfile)\s*=\s*\"?([^\"\r\n#;]+)", re.MULTILINE)

_SECTION = re.compile(rb"^\s*\[\s*([A-Za-z0-9.-]+)")
_NO_DIFF_SECTIONS = {b"branch", b"remote", b"user", b"commit", b"gpg", b"credential", b"push", b"fetch", b"pull",
                     b"init", b"alias", b"gc", b"maintenance", b"url", b"http", b"color", b"advice"}


def digest(*parts: Any) -> str:
    h = hashlib.sha256()
    for p in parts:
        b = p if isinstance(p, bytes) else str(p).encode("utf-8", "surrogateescape")
        h.update(b"%d:" % len(b) + b)
    return h.hexdigest()[:32]


class GitMemo:
    """Key/value rows beside the harvest cache. Writes are buffered: `flush` stores them in one transaction."""

    def __init__(self, db_path: Optional[Path]):
        self.db_path = db_path
        self.new: dict[tuple[str, str, str], str] = {}
        self.current: dict[tuple[str, str], str] = {}
        self.conn: Optional[sqlite3.Connection] = None
        if db_path is not None:
            self.conn = sqlite3.connect(str(db_path))
            self.conn.execute("CREATE TABLE IF NOT EXISTS git_memo (repo TEXT NOT NULL, kind TEXT NOT NULL, "
                              "key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (repo, kind, key)) WITHOUT ROWID")
            rev = self.conn.execute("SELECT value FROM meta WHERE key = 'git_memo_rev'").fetchone()
            if (rev[0] if rev else "") != MEMO_REVISION:
                self.conn.execute("DELETE FROM git_memo")
                self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('git_memo_rev', ?)",
                                  (MEMO_REVISION,))
            self.conn.commit()

    def get(self, repo: str, kind: str, key: str = "") -> Any:
        hit = self.new.get((repo, kind, key))
        if hit is None and self.conn is not None:
            row = self.conn.execute("SELECT value FROM git_memo WHERE repo = ? AND kind = ? AND key = ?",
                                    (repo, kind, key)).fetchone()
            hit = row[0] if row else None
        return json.loads(hit) if hit is not None else None

    def all(self, repo: str, kind: str) -> dict[str, Any]:
        rows = dict(self.conn.execute("SELECT key, value FROM git_memo WHERE repo = ? AND kind = ?",
                                      (repo, kind))) if self.conn is not None else {}
        rows.update({k[2]: v for k, v in self.new.items() if k[:2] == (repo, kind)})
        return {k: json.loads(v) for k, v in rows.items()}

    def put(self, repo: str, kind: str, key: str, value: Any) -> None:
        self.new[(repo, kind, key)] = json.dumps(value, separators=(",", ":"))

    def kind(self, repo: str, name: str, version: str) -> str:
        """The kind for answers that hold for one `version` (a HEAD, a Git configuration). `flush` drops the
        repository's rows of the same name for any other version, so the table does not grow with history."""
        self.current[(repo, name)] = version
        return f"{name}:{version}"

    def flush(self) -> None:
        if self.conn is not None and (self.new or self.current):
            with self.conn:
                self.conn.executemany(
                    "DELETE FROM git_memo WHERE repo = ? AND kind >= ? AND kind < ? AND kind != ?",
                    [(r, f"{n}:", f"{n};", f"{n}:{v}") for (r, n), v in self.current.items()])
                self.conn.executemany("INSERT OR REPLACE INTO git_memo (repo, kind, key, value) VALUES (?, ?, ?, ?)",
                                      [(*k, v) for k, v in self.new.items()])
            self.new.clear()
            self.current.clear()

    def close(self) -> None:
        if self.conn is not None:
            self.flush()
            self.conn.close()
            self.conn = None


def _read(path: str) -> bytes:
    # A repository can name any path here (a link, an include): only a plain file is read. A FIFO would block for ever.
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
                     | getattr(os, "O_CLOEXEC", 0))
        try:
            if stat.S_ISREG(os.fstat(fd).st_mode):
                with open(fd, "rb", closefd=False) as f:
                    return f.read()
        finally:
            os.close(fd)
    except OSError:
        pass
    return b"\0absent"


def git_dirs_from_files(root: str) -> Optional[tuple[str, str]]:
    """(git dir, common dir) of a checkout whose `.git` is at `root`, or None when it is not plainly one."""
    dot = os.path.join(root, ".git")
    if os.path.isdir(dot):
        gitdir = dot
    else:
        raw = _read(dot)
        if not raw.startswith(b"gitdir:"):
            return None
        gitdir = os.path.normpath(os.path.join(root, os.fsdecode(raw[7:].strip())))
    common = _read(os.path.join(gitdir, "commondir"))
    common_dir = gitdir if common == b"\0absent" else os.path.normpath(
        os.path.join(gitdir, os.fsdecode(common.strip())))
    if not (os.path.isfile(os.path.join(gitdir, "HEAD")) and os.path.isdir(os.path.join(common_dir, "objects"))):
        return None
    return gitdir, common_dir


def _tree_bytes(h: "hashlib._Hash", top: str) -> None:
    stack = [top]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                stack.append(e.path)
            else:
                h.update(os.fsencode(e.path) + b"\0" + _read(e.path) + b"\0")


def refs_state(root: str) -> Optional[str]:
    """Digest of every HEAD and ref (bytes, not times): equal digests mean equal refs and worktree HEADs."""
    dirs = git_dirs_from_files(root)
    if dirs is None:
        return None
    gitdir, common = dirs
    h = hashlib.sha256()
    for name in ("HEAD", "packed-refs", "shallow", os.path.join("reftable", "tables.list")):
        h.update(_read(os.path.join(common, name)) + b"\0")
    h.update(_read(os.path.join(gitdir, "HEAD")) + b"\0")
    _tree_bytes(h, os.path.join(common, "refs"))
    worktrees = os.path.join(common, "worktrees")
    try:
        names = sorted(os.listdir(worktrees))
    except OSError:
        names = []
    for n in names:
        for f in ("HEAD", "gitdir", os.path.join("reftable", "tables.list")):
            h.update(os.fsencode(n) + b"\0" + _read(os.path.join(worktrees, n, f)) + b"\0")
    return h.hexdigest()[:32]


def objects_state(root: str) -> Optional[str]:
    """Digest of the object database's directories: a new loose object or pack changes a directory entry."""
    dirs = git_dirs_from_files(root)
    if dirs is None:
        return None
    h = hashlib.sha256()
    todo, seen = [os.path.join(dirs[1], "objects")], set()
    while todo:
        top = todo.pop()
        if top in seen:
            continue
        seen.add(top)
        try:
            for name in sorted(os.listdir(top)):
                if _HEX2.fullmatch(name):
                    h.update(f"{name}:{os.stat(os.path.join(top, name)).st_mtime_ns};".encode())
            h.update("\0".join(sorted(os.listdir(os.path.join(top, "pack")))).encode("utf-8", "surrogateescape"))
        except OSError:
            return None
        alt = _read(os.path.join(top, "info", "alternates"))
        h.update(alt)
        if alt != b"\0absent":
            todo += [os.path.normpath(os.path.join(top, os.fsdecode(a))) for a in alt.splitlines()
                     if a and not a.startswith(b"#")]
    return h.hexdigest()[:32]


def _config_bytes(path: str, depth: int = 0) -> bytes:
    raw = _read(path)
    if depth < 3 and (b"[include" in raw.lower() or b"attributesfile" in raw.lower()):
        for m in _INCLUDE_PATH.findall(raw):
            p = os.path.expanduser(os.fsdecode(m.strip()))
            raw += _config_bytes(os.path.join(os.path.dirname(path), p), depth + 1)
    return raw


def is_partial_clone(root: str) -> bool:
    """Git left objects out on purpose (`git clone --filter`): what is missing now may be there tomorrow."""
    common = (git_dirs_from_files(root) or (root, root))[1]
    return re.search(rb"(?i)promisor|partialclone", _config_bytes(os.path.join(common, "config"))) is not None


def _diff_settings(raw: bytes) -> bytes:
    """`raw` without the sections that cannot change a diff (a new branch or remote must not forget every answer)."""
    keep, out = True, []
    for line in raw.splitlines():
        m = _SECTION.match(line)
        if m:
            keep = m.group(1).lower() not in _NO_DIFF_SECTIONS
        if keep:
            out.append(line)
    return b"\n".join(out)


def user_config_state(git_version: str) -> str:
    """Digest of the Git version and the machine's and user's Git settings (attributes and config files)."""
    xdg = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "git")
    files = [os.path.expanduser("~/.gitconfig"), os.path.join(xdg, "config"), "/etc/gitconfig",
             "/opt/homebrew/etc/gitconfig", "/usr/local/etc/gitconfig"]
    return digest(git_version, *(_diff_settings(_config_bytes(f)) for f in files), _read(os.path.join(xdg, "attributes")),
                  _read("/etc/gitattributes"))


def repo_config_state(root: str, user_state: str) -> Optional[str]:
    """Digest of the settings that can change a diff: config, attributes, grafts and replace refs' presence."""
    dirs = git_dirs_from_files(root)
    if dirs is None:
        return None
    gitdir, common = dirs
    h = hashlib.sha256()
    _tree_bytes(h, os.path.join(common, "refs", "replace"))
    return digest(user_state, _diff_settings(_config_bytes(os.path.join(common, "config"))),
                  _diff_settings(_config_bytes(os.path.join(gitdir, "config.worktree"))),
                  *(_read(os.path.join(common, "info", n)) for n in ("attributes", "grafts")),
                  _read(os.path.join(common, "shallow")), _read(os.path.join(root, ".gitattributes")), h.hexdigest())


def worktree_anchor(path: str) -> Optional[str]:
    """Identity of the `.git` that Git would find from `path`, or None when there is none (ask Git)."""
    seen: list[str] = []
    cur = path
    while True:
        dot = os.path.join(cur, ".git")
        bare = os.path.isfile(os.path.join(cur, "HEAD")) and os.path.isdir(os.path.join(cur, "objects"))
        seen.append("b" if bare else "-")
        try:
            st = os.stat(dot)
        except OSError:
            parent = os.path.dirname(cur)
            if parent == cur:
                return None
            cur = parent
            continue
        body = b"" if os.path.isdir(dot) else _read(dot)
        found = git_dirs_from_files(cur)
        return digest(os.path.realpath(path), "".join(seen), cur, st.st_dev, st.st_ino, body, found)


def touches(touched: Iterable[str], paths: Iterable[str]) -> bool:
    """Whether a changed path is one of `paths` or lies below one (a file can become a directory)."""
    changed = touched if isinstance(touched, (set, frozenset)) else set(touched)
    below = {t[:i] for t in changed for i in range(len(t)) if t[i] == "/"}
    return any(p in changed or p in below for p in paths)
