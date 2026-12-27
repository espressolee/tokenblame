"""Out-of-repo deterministic commit provenance spool for 1:1 session causality."""
from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any, Mapping, Optional

from tokenblame.config import command_name, looks_absolute, shell_split
from tokenblame.filelock import lock_exclusive, unlock
from tokenblame.patch_match import compute_commit_patch_id
from tokenblame.fsutil import open_private_file, same_file_as_name
from tokenblame.gitenv import clean_git_env, pin_diff_config, utf8_text

PROVENANCE_SCHEMA = "gwl-commit-provenance/1.0"


def resolve_default_observatory_dir() -> Path:
    """Resolve platform-appropriate Observatory data directory with zero hardcoded usernames."""
    env_dir = os.environ.get("TOKENBLAME_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "tokenblame"
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else (home / ".local" / "share")
    return base / "tokenblame"


DEFAULT_PROVENANCE_FILE = resolve_default_observatory_dir() / "commit_provenance.jsonl"

_COMMIT_SUBCOMMANDS = frozenset({"commit", "merge", "cherry-pick", "rebase", "am"})
_REJECT_FLAGS = frozenset({"--help", "-h", "--abort", "--quit", "--dry-run", "--status"})
_GIT_OPTS_WITH_ARG = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"})
_SHELL_SEP_RE = re.compile(r"\s*(?:&&|\|\||;|\n)\s*")
_COMMIT_STDOUT_RE = re.compile(
    r"\[(?:[\w./-]+(?:\s+\(root-commit\))?|detached HEAD)\s+([0-9a-f]{7,40})\]\s+\S"
)
_GIT_FAIL_RE = re.compile(
    r"(?i)(?:nothing to commit|nothing added to commit|aborting commit|fatal:|error:|pre-commit hook|commit failed)"
)


def resolve_main_from_git_file(git_file: Path) -> Optional[str]:
    """Parse `.git` file (`gitdir: /path/to/main/.git/worktrees/<name>`) -> canonical main repo root."""
    try:
        txt = git_file.read_text(encoding="utf-8", errors="replace").strip()
        if not txt.startswith("gitdir:"):
            return None
        gdir = Path(txt.split("gitdir:", 1)[1].strip())
        if not gdir.is_absolute():
            gdir = (git_file.parent / gdir).resolve()
        if "worktrees" in gdir.parts:
            idx = gdir.parts.index("worktrees")
            dot_git = Path(*gdir.parts[:idx])
            if dot_git.name == ".git":
                return str(dot_git.parent.resolve())
        return str(git_file.parent.resolve())
    except Exception:
        return None


def _split_tokens(segment: str) -> list[str]:
    try:
        return shell_split(segment)
    except ValueError:
        return segment.split()


def extract_git_commit_hint(command_str: str) -> Optional[tuple[str, Optional[str]]]:
    """Detect committing git commands in shell command strings and return (hint, target_dir)."""
    if not command_str or "git" not in command_str:
        return None

    tracked_cd: Optional[str] = None
    for segment in _SHELL_SEP_RE.split(command_str):
        tokens = _split_tokens(segment.strip())
        if not tokens:
            continue

        # Handle `cd <dir>` segments
        if tokens[0] == "cd" and len(tokens) >= 2 and tokens[1] not in ("-", "--"):
            tracked_cd = tokens[1]
            continue

        # Locate `git` or `*/git` invocation (optionally preceded by env VAR=VAL)
        git_idx = None
        for i, tok in enumerate(tokens):
            base = command_name(tok)
            if base == "git":
                git_idx = i
                break
            if "=" in tok and not tok.startswith("-"):
                continue
            if i == 0 and base in ("env", "command", "time"):
                continue
            break
        if git_idx is None:
            continue

        target_dir = tracked_cd
        subcmd: Optional[str] = None
        rest: list[str] = []
        i = git_idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "-C" and i + 1 < len(tokens):
                cdir = tokens[i + 1]
                if tracked_cd and not looks_absolute(cdir):
                    target_dir = str(Path(tracked_cd) / cdir)
                else:
                    target_dir = cdir
                i += 2
                continue
            if tok.startswith("-C") and len(tok) > 2:
                cdir = tok[2:]
                target_dir = str(Path(tracked_cd) / cdir) if (tracked_cd and not looks_absolute(cdir)) else cdir
                i += 1
                continue
            if tok in _GIT_OPTS_WITH_ARG and i + 1 < len(tokens):
                i += 2
                continue
            if tok.startswith("--git-dir=") or tok.startswith("--work-tree=") or tok.startswith("-c"):
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            subcmd = tok
            rest = tokens[i + 1 :]
            break

        if subcmd in _COMMIT_SUBCOMMANDS:
            if any(flag in _REJECT_FLAGS for flag in rest):
                continue
            if subcmd == "rebase" and any(f in ("--show-current-patch",) for f in rest):
                continue
            return (f"git {subcmd}", target_dir)

    return None


def capture_repo_provenance(
    cwd: Optional[str],
    dir_override: Optional[str] = None,
    now_epoch: Optional[float] = None,
    recency_window_sec: float = 120.0,
) -> list[dict[str, Any]]:
    """Inspect HEAD / recent commits read-only via `--no-optional-locks` without mutating .git."""
    probe: Optional[Path] = None
    if dir_override:
        cand = Path(os.path.expanduser(dir_override))
        if not cand.is_absolute() and cwd:
            cand = Path(cwd) / cand
        probe = cand
    elif cwd:
        probe = Path(cwd)

    if probe is None or not probe.is_dir():
        return []

    probe_str = str(probe)
    now = time.time() if now_epoch is None else float(now_epoch)

    try:
        rp = subprocess.run(
            pin_diff_config(["git", "--no-optional-locks", "-C", probe_str, "rev-parse", "--show-toplevel", "HEAD"]),
            capture_output=True,
            timeout=2,
            check=False,
            env=clean_git_env(),
            **utf8_text({"text": True}),
        )
        if rp.returncode != 0:
            return []
        rp_lines = [ln.strip() for ln in rp.stdout.splitlines() if ln.strip()]
        if len(rp_lines) < 2:
            return []
        top_path = Path(rp_lines[0]).resolve()
        worktree_path = str(top_path)
        repo_root = worktree_path
        git_entry = top_path / ".git"
        if git_entry.is_file():
            main_root = resolve_main_from_git_file(git_entry)
            if main_root:
                repo_root = main_root

        lg = subprocess.run(
            pin_diff_config([
                "git",
                "--no-optional-locks",
                "-C",
                probe_str,
                "log",
                "-n",
                "8",
                "--format=%H\x1f%at\x1f%ct\x1f%s",
            ]),
            capture_output=True,
            timeout=2,
            check=False,
            env=clean_git_env(),
            **utf8_text({"text": True}),
        )
        if lg.returncode != 0:
            return []
    except Exception:
        return []

    captured: list[dict[str, Any]] = []
    lo_epoch = now - recency_window_sec
    hi_epoch = now + 15.0

    for line in lg.stdout.splitlines():
        parts = line.split("\x1f", 3)
        if len(parts) != 4:
            continue
        oid, at_s, ct_s, subj = parts
        try:
            author_ep = int(float(at_s))
            committer_ep = int(float(ct_s))
        except ValueError:
            continue
        if not (lo_epoch <= committer_ep <= hi_epoch):
            continue
        subj_sha = hashlib.sha256(subj.encode("utf-8", errors="replace")).hexdigest()
        captured.append({
            "commit_oid": oid,
            "author_epoch": author_ep,
            "committer_epoch": committer_ep,
            "subject_sha256": subj_sha,
            "repo_root": repo_root,
            "worktree_path": worktree_path,
        })

    return captured


def _receipt_pane_key(d: Mapping[str, Any]) -> str:
    # `orca_pane_key` is the legacy field name written by older versions.
    return str(d.get("pane_key") or d.get("orca_pane_key") or "")


def _keys_from_ledger_bytes(data: bytes) -> set[tuple[str, str, str]]:
    """Dedup keys for EVERY line already in the ledger (not just a recent tail)."""
    keys: set[tuple[str, str, str]] = set()
    for raw in data.decode("utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        keys.add((
            str(d.get("commit_oid") or ""),
            str(d.get("session_id") or ""),
            _receipt_pane_key(d),
        ))
    return keys


def _open_ledger_fd(path: Path) -> Optional[int]:
    """Open the ledger for locked append, refusing symlinks, hardlinks and non-regular files."""
    try:
        return open_private_file(path, os.O_RDWR | os.O_APPEND)
    except OSError:
        return None


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("short write to provenance ledger")
        view = view[n:]
    os.fsync(fd)


def _read_all(fd: int) -> bytes:
    # lseek + read, not os.pread (absent on Windows). The fd is O_APPEND, so writes still go to the end.
    chunks: list[bytes] = []
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        chunks.append(chunk)
    return b"".join(chunks)


def record_hook_invocation(
    raw_stdin: str,
    provider: str,
    spool_path: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    now_epoch: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Parse PostToolUse / AfterTool JSON payload and append 1:1 commit receipts out-of-repo."""
    if not raw_stdin or not raw_stdin.strip():
        return []
    try:
        payload = json.loads(raw_stdin)
    except ValueError:
        return []
    if not isinstance(payload, dict):
        return []

    resp = payload.get("tool_response") or payload.get("output") or {}
    explicit_exit_zero = False
    resp_text_parts: list[str] = []
    if isinstance(resp, dict):
        if resp.get("interrupted") is True:
            return []
        for k in ("exit_code", "returncode", "exitCode"):
            if k in resp and resp[k] is not None:
                try:
                    code = int(resp[k])
                    if code != 0:
                        return []
                    explicit_exit_zero = True
                except (TypeError, ValueError):
                    return []
        for tk in ("stdout", "stderr", "output", "content", "text"):
            val = resp.get(tk)
            if isinstance(val, str) and val.strip():
                resp_text_parts.append(val)
    elif isinstance(resp, str) and resp.strip():
        resp_text_parts.append(resp)
    resp_text = "\n".join(resp_text_parts)

    tinput = payload.get("tool_input") or payload.get("input") or {}
    if isinstance(tinput, str):
        try:
            tinput = json.loads(tinput)
        except ValueError:
            tinput = {"command": tinput}
    if not isinstance(tinput, dict):
        return []

    cmd = tinput.get("command") or tinput.get("cmd") or ""
    if not isinstance(cmd, str):
        return []

    hint_res = extract_git_commit_hint(cmd)
    if hint_res is None:
        return []
    command_hint, target_dir = hint_res

    stdout_oids = list(dict.fromkeys(_COMMIT_STDOUT_RE.findall(resp_text))) if resp_text else []
    if not explicit_exit_zero and resp_text:
        if _GIT_FAIL_RE.search(resp_text):
            return []
        if command_hint == "git commit" and not stdout_oids:
            return []

    cwd = payload.get("cwd") or payload.get("working_directory")
    if isinstance(cwd, str) and not cwd.strip():
        cwd = None

    now = time.time() if now_epoch is None else float(now_epoch)
    commits = capture_repo_provenance(cwd=cwd, dir_override=target_dir, now_epoch=now)
    if not commits:
        return []
    oid_source = "recency_single"
    ambiguous = True
    if stdout_oids:
        matched = [
            c for c in commits
            if any(c["commit_oid"].startswith(pref) for pref in stdout_oids)
        ]
        if matched:
            commits = matched
            oid_source = "stdout_oid"
            ambiguous = False
        else:
            return []
    elif command_hint == "git commit" and len(commits) > 1:
        # Quiet `git commit -q` with multiple commits in recency window cannot prove 1:1 OID identity.
        commits = commits[:1]
        oid_source = "recency_ambiguous"
        ambiguous = True
    elif len(commits) > 1:
        commits = commits[:1]
        oid_source = "recency_ambiguous"
        ambiguous = True

    # Compute outside the ledger lock. An unavailable diff leaves the original receipt usable.
    commits = [dict(c, patch_id=compute_commit_patch_id(c["worktree_path"], c["commit_oid"]))
               for c in commits]
    env_map = os.environ if env is None else env
    session_id = str(payload.get("session_id") or payload.get("sessionId") or payload.get("thread_id") or "")
    # Which environment variables identify a pane/terminal/worktree is configuration, not code:
    # TOKENBLAME_PANE_ENV_KEYS / _TERMINAL_ENV_KEYS / _WORKTREE_ENV_KEYS (comma lists, unset = none).
    def _first_env(list_var: str) -> str:
        names = [n.strip() for n in str(env_map.get(list_var) or "").split(",") if n.strip()]
        for n in names:
            val = env_map.get(n)
            if val:
                return str(val)
        return ""

    pane_key = _first_env("TOKENBLAME_PANE_ENV_KEYS")
    term_id = _first_env("TOKENBLAME_TERMINAL_ENV_KEYS")
    wt_id = _first_env("TOKENBLAME_WORKTREE_ENV_KEYS")
    ts_iso = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    out_path = spool_path or DEFAULT_PROVENANCE_FILE
    fd = _open_ledger_fd(out_path)
    if fd is None:
        return []  # symlinked parent / symlink / hardlink / non-regular ledger: never write through it
    written: list[dict[str, Any]] = []
    locked = False

    try:
        lock_exclusive(fd)
        locked = True
        if not same_file_as_name(fd, out_path):
            return []  # replaced or hard-linked between open() and lock
        existing = _read_all(fd)
        recent = _keys_from_ledger_bytes(existing)
        records = _build_receipts(
            commits, recent, now, ts_iso, provider, session_id, pane_key, term_id, wt_id,
            command_hint, oid_source, ambiguous,
        )
        if records:
            prefix = b"" if (not existing or existing.endswith(b"\n")) else b"\n"
            payload = prefix + "".join(
                json.dumps(r, ensure_ascii=False) + "\n" for r in records
            ).encode("utf-8", "backslashreplace")  # a folder name that is not UTF-8: `\udcff` is what JSON writes too
            _write_all(fd, payload)
            written = records
    except OSError:
        return []
    finally:
        try:
            if locked:
                unlock(fd)
        except OSError:
            pass  # closing the fd below releases the lock anyway
        finally:
            os.close(fd)
    return written


def _build_receipts(
    commits: list[dict[str, Any]],
    recent: set[tuple[str, str, str]],
    now: float,
    ts_iso: str,
    provider: str,
    session_id: str,
    pane_key: str,
    term_id: str,
    wt_id: str,
    command_hint: str,
    oid_source: str,
    ambiguous: bool,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in commits:
        dedup_key = (c["commit_oid"], session_id, pane_key)
        if dedup_key in recent:
            continue
        recent.add(dedup_key)
        rec = {
            "schema": PROVENANCE_SCHEMA,
            "ts": ts_iso,
            "epoch_sec": round(now, 3),
            "commit_oid": c["commit_oid"],
            "patch_id": c.get("patch_id"),
            "author_epoch": c["author_epoch"],
            "committer_epoch": c["committer_epoch"],
            "subject_sha256": c["subject_sha256"],
            "repo_root": c["repo_root"],
            "worktree_path": c["worktree_path"],
            "provider": provider,
            "session_id": session_id,
            "pane_key": pane_key,
            "terminal_id": term_id,
            "worktree_id": wt_id,
            "command_hint": command_hint,
            "oid_source": oid_source,
            "ambiguous": ambiguous,
        }
        out.append(rec)
    return out


def load_commit_provenance(spool_path: Optional[Path] = None) -> list[dict[str, Any]]:
    """Load all valid out-of-repo provenance receipts read-only."""
    path = spool_path or DEFAULT_PROVENANCE_FILE
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    d = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("commit_oid"):
                    out.append(d)
    except OSError:
        pass
    return out
