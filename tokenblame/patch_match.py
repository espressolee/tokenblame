"""Read-only rewrite evidence and reversible, opt-in hook configuration.

Run the matcher on one repository window *after* exact attribution. Only the
fallback stage is returned. Never add its OIDs to the verified receipt set.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
import difflib
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import stat
import subprocess
from typing import Iterable, Mapping

from tokenblame.gitenv import clean_git_env, pin_diff_config


def _hex(value, *, patch=False):
    if isinstance(value, str) and len(value) in ((40,) if patch else (40, 64)):
        if re.fullmatch("[a-fA-F0-9]+", value) and int(value, 16):
            return value.lower()
    return None


def compute_commit_patch_id(repo_dir, oid) -> str | None:
    """Hash a single non-merge commit. Never resolve revision expressions."""
    oid = _hex(oid)
    if not oid or not repo_dir:
        return None
    git = pin_diff_config(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                           "-C", os.fspath(repo_dir)])
    env = clean_git_env()
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1",
               GIT_TERMINAL_PROMPT="0")

    def read(*args, data=b""):
        return subprocess.run([*git, *args], input=data, capture_output=True,
                              check=True, timeout=5, env=env).stdout

    try:
        # Inspect real parent headers even at shallow boundaries. Neither
        # combined merge diffs nor a blob containing diff text is evidence.
        if read("cat-file", "-t", oid) != b"commit\n":
            return None
        headers = read("cat-file", "commit", oid).partition(b"\n\n")[0]
        if headers.count(b"\nparent ") > 1:
            return None
        delta = read("show", "--format=", "--no-color", "--no-ext-diff", "--no-textconv",
                     "--no-notes", "--no-show-signature", oid, "--")
        if not delta:
            return None
        lines = read("patch-id", "--stable", data=delta).splitlines()
        if len(lines) == 1 and len(lines[0].split()) == 2:
            return _hex(lines[0].split()[0].decode("ascii"), patch=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _oid(row):
    return _hex(row.get("commit_oid", row.get("oid")))


def match_rewritten_receipts(receipts: Iterable[Mapping], live_commits: Iterable[Mapping],
                             exact_matched_sessions: Iterable[str]) -> dict:
    """Return matches and demotions, without modifying any exact result.

    Both inputs accept commit_oid or oid. Supply the entire live window,
    including rows without patch IDs. The caller scopes it to one repository.
    An exact session or ambiguous receipt can veto credit but never earn it here.
    """
    exact = set(exact_matched_sessions)
    live, occupied = set(), set()
    targets, claims = defaultdict(set), defaultdict(set)
    roots, live_ids = defaultdict(set), defaultdict(set)
    candidates = {}
    matches, demotions = [], []
    for row in live_commits:
        oid, pid = _oid(row), _hex(row.get("patch_id"), patch=True)
        if oid:
            live.add(oid)
            if pid:
                targets[pid].add(oid)
                live_ids[oid].add(pid)
            if row.get("repo_root"):
                roots[oid].add(row["repo_root"])
            if row.get("tier") == "EXACT_HOOK_OID" or row.get("causality_tier") == "EXACT_HOOK_OID":
                occupied.add(oid)

    for row in receipts:
        oid, pid = _oid(row), _hex(row.get("patch_id"), patch=True)
        sid, provider = row.get("session_id"), row.get("provider", "")
        if oid in live:
            occupied.add(oid)
        if not pid or not isinstance(sid, str) or not sid.strip() or not isinstance(provider, str):
            continue
        claims[pid].add((provider, sid))
        if not oid or oid in live or sid in exact or (provider, sid) in exact:
            continue
        if row.get("ambiguous", False) is not False or row.get("oid_source", "stdout_oid") != "stdout_oid":
            continue
        if provider == "git-hook" or provider != provider.strip():
            continue
        candidates.setdefault(pid, row)

    for pid, row in candidates.items():
        oids = targets.get(pid)
        if not oids:
            continue
        reasons = []
        if len(claims[pid]) > 1:
            reasons.append("ambiguous_patch_id_sessions")
        if len(oids) > 1:
            reasons.append("ambiguous_patch_id_commits")
        if any(len(live_ids[oid]) > 1 for oid in oids):
            reasons.append("conflicting_live_patch_ids")
        if reasons:
            demotions.extend({"patch_id": pid, "reason": r} for r in reasons)
            continue
        oid, = oids
        if oid in occupied:
            continue
        if roots[oid] and row.get("repo_root") and roots[oid] != {row["repo_root"]}:
            continue
        matches.append({"commit_oid": oid, "original_oid": _oid(row), "patch_id": pid,
                        "provider": row.get("provider"), "session_id": row["session_id"],
                        "tier": "PATCH_ID_HOOK", "outcome": "PATCH_ID_OUTCOME"})
    return {"matches": matches, "demotions": demotions}


HOOK_PATHS = {
    "claude": ".claude/settings.json",
    "gemini_cli": ".gemini/settings.json",
    "codex": ".codex/hooks.json",
    "antigravity": ".gemini/config/hooks.json",
}


def _entries(provider, command_bin="tokenblame"):
    executable = shlex.quote(command_bin)
    gemini = provider == "gemini_cli"
    command = f"{executable} record-hook --provider {provider}"
    if gemini:
        command += " --emit-empty-json"
    return {
        "AfterTool" if gemini else "PostToolUse": {
            "matcher": "run_shell_command" if gemini else "Bash",
            "hooks": [{"type": "command", "command": command}],
        },
        "AfterAgent" if gemini else "Stop": {
            "hooks": [{"type": "command", "command": f"{executable} guard --current"}],
        },
    }


def _present(hook, provider, guard):
    cmd = hook.get("command") if isinstance(hook, dict) else None
    if not isinstance(cmd, str):
        return False
    try:
        words = shlex.split(cmd)
    except ValueError:
        return False
    if len(words) < 2 or Path(words[0]).name not in ("tokenblame", "tokenblame.exe"):
        return False
    if guard:
        return words[1] == "guard" and "--current" in words
    if words[1] != "record-hook":
        return False
    for i, word in enumerate(words):
        if word == "--provider":
            return words[i+1:i+2] == [provider]
        if word.startswith("--provider="):
            return word == "--provider=" + provider
    return provider == "claude"


# Mask JSONC comments without altering character offsets or string literals.
_LEX = re.compile(r'"(?:[^"\\]|\\.)*"|//[^\r\n]*|/\*.*?\*/', re.S)


def _object(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("duplicate JSON key")
    return obj


def _invalid(value):
    raise ValueError(f"non-JSON constant {value}")


class _Document:
    """Keep source spans so inserts and deletions leave foreign text intact."""

    def __init__(self, data):
        self.text = data.decode("utf-8")
        masked = _LEX.sub(lambda m: m[0] if m[0][0] == '"' else " " * len(m[0]), self.text)
        self.root = json.loads(masked, object_pairs_hook=_object, parse_constant=_invalid)
        if not isinstance(self.root, dict) or not isinstance(self.root.get("hooks", {}), dict):
            raise ValueError("expected a settings object with an optional hooks object")
        self.spans = {}
        self.commas = {}
        decoder = json.JSONDecoder()

        def skip(pos):
            return re.compile(r"\s*").match(masked, pos).end()

        def visit(path, value, pos):
            start = pos
            if isinstance(value, (list, dict)):
                pos = skip(pos + 1)
                keys = value if isinstance(value, dict) else range(len(value))
                for key in keys:
                    child = path + (key,)
                    begin = pos
                    if isinstance(value, dict):
                        pos = skip(skip(decoder.raw_decode(masked, pos)[1]) + 1)
                    pos = visit(child, value[key], pos)
                    self.spans[child] = begin, pos
                    pos = skip(pos)
                    if masked[pos] == ",":
                        self.commas[child] = pos
                        pos = skip(pos + 1)
                pos += 1
            else:
                pos = decoder.raw_decode(masked, pos)[1]
            self.spans[path] = start, pos
            return pos

        visit((), self.root, skip(0))

    def groups(self, event):
        groups = self.root.get("hooks", {}).get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{event} must be an array")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks", []), list):
                raise ValueError(f"invalid {event} group")
        return groups

    def insert(self, event, group):
        hooks = self.root.get("hooks", {})
        if "hooks" not in self.root:
            path, container = (), self.root
            addition = '"hooks": ' + json.dumps({event: [group]})
        elif event not in hooks:
            path, container = ("hooks",), hooks
            addition = json.dumps(event) + ": " + json.dumps([group])
        else:
            path, container = ("hooks", event), hooks[event]
            addition = json.dumps(group)
        end = self.spans[path][1] - 1
        return (self.text[:end] + (", " if container else "") + addition + self.text[end:]).encode()

    def delete(self, path):
        start, end = self.spans[path]
        parent = path[:-1]
        comma = self.commas.get(path)
        if comma is None:
            comma = max((i for p, i in self.commas.items() if p[:-1] == parent), default=None)
        text = self.text
        if comma is not None:
            text = text[:comma] + " " + text[comma+1:]
        # Preserve local comments even when pruning an entire generated
        # container. Terminate line comments before the next JSON token.
        comments = []
        for token in _LEX.finditer(text, start, end):
            if token[0].startswith("//"):
                comments.append(token[0] + ("\r\n" if text.startswith("\r\n", token.end()) else "\n"))
            elif token[0].startswith("/*"):
                comments.append(token[0])
        return (text[:start] + "".join(comments) + text[end:]).encode()


def _strip(data, baseline, event, group):
    doc = _Document(data)
    groups = doc.groups(event)
    found = [(i, j) for i, g in enumerate(groups) for j, h in enumerate(g.get("hooks", []))
             if h == group["hooks"][0]]
    if len(found) != 1:
        return data  # missing, edited or indistinguishable commands are user-controlled
    i, j = found[0]
    path = ("hooks", event, i)
    if groups[i] != group:
        return doc.delete(path + ("hooks", j))
    if len(groups) == 1 and event not in baseline.get("hooks", {}):
        path = ("hooks", event)
        if len(doc.root["hooks"]) == 1 and "hooks" not in baseline:
            path = ("hooks",)
    return doc.delete(path)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _edit(provider, inputs, include_guard, uninstall, command_bin):
    current, backup, state = inputs
    entries = _entries(provider, command_bin)
    data = current if current is not None else b"{}\n"
    doc = _Document(data)
    for event in entries:
        doc.groups(event)
    if (backup is None) != (state is None):
        raise ValueError("unpaired backup or state file")
    if state is None:
        owned = []
        missing = current is None
        original = data
    else:
        meta = json.loads(state, object_pairs_hook=_object)
        if not isinstance(meta, dict) or meta.get("provider") != provider or meta.get("sha256") != _digest(backup):
            raise ValueError("backup identity mismatch")
        owned, missing = meta.get("events"), meta.get("missing")
        if (not isinstance(owned, list) or not owned or any(e not in entries for e in owned)
                or len(set(owned)) != len(owned) or not isinstance(missing, bool)):
            raise ValueError("invalid ownership state")
        if current is None:
            raise ValueError("settings disappeared after installation")
        original = backup
    if uninstall:
        if not owned:
            return inputs
        # Reconstruct only our edits. Never bless user edits by refreshing an
        # installed hash on a subsequent guard upgrade.
        pristine = original
        for event in owned:
            pristine = _Document(pristine).insert(event, entries[event])
        if pristine == current:
            return (None if missing else original), None, None
        baseline = _Document(original).root
        for event in reversed(owned):
            data = _strip(data, baseline, event, entries[event])
        _Document(data)
        return data, None, None

    changed = False
    for index, (event, group) in enumerate(entries.items()):
        if index and not include_guard:
            continue
        if any(_present(h, provider, bool(index)) for g in doc.groups(event) for h in g.get("hooks", [])):
            continue
        data = doc.insert(event, group)
        doc = _Document(data)
        if event not in owned:
            owned.append(event)
        changed = True
    if not changed:
        return inputs
    meta = {"provider": provider, "events": owned, "missing": missing, "sha256": _digest(original)}
    return data, original, json.dumps(meta, sort_keys=True).encode() + b"\n"


@contextmanager
def _parent(path, create=False):
    """Pin directories by descriptor, deferring inaccessible root-owned containers."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("hook editing requires POSIX no-follow directory opens")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
    fd = os.open(path.anchor, flags)
    prefix = Path(path.anchor)
    try:
        for component in path.parent.parts[1:]:
            prefix = prefix / component
            name = str(prefix) if fd is None else component
            relative = {} if fd is None else {"dir_fd": fd}
            try:
                sub = os.open(name, flags, **relative)
            except PermissionError:
                # Seatbelt can permit traversal but deny a directory descriptor.
                st = os.lstat(str(prefix))
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0:
                    raise
                if fd is not None:
                    os.close(fd)
                    fd = None
                continue
            except FileNotFoundError:
                if not create:
                    yield None
                    return
                os.mkdir(name, 0o700, **relative)
                sub = os.open(name, flags, **relative)
            if fd is not None:
                os.close(fd)
            fd = sub
            if not relative:
                st = os.lstat(str(prefix))
                if not stat.S_ISDIR(st.st_mode) or not os.path.samestat(os.fstat(fd), st):
                    raise OSError(f"unsafe settings directory at {prefix}")
        if fd is None:
            raise PermissionError(errno.EACCES, "cannot open target settings directory descriptor",
                                  str(path.parent))
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _names(path):
    return path.name, path.name + ".tokenblame.bak", path.name + ".tokenblame.state"


def _read(fd, name, private):
    if fd is None:
        return None
    try:
        before = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise OSError(f"unsafe settings or backup file {name}")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=fd), "rb") as f:
        st = os.fstat(f.fileno())
        if not os.path.samestat(before, st) or st.st_nlink != 1 or st.st_uid != os.geteuid():
            raise OSError(f"unsafe owner or file swap at {name}")
        if private and stat.S_IMODE(st.st_mode) != 0o600:
            raise OSError(f"non-private backup or state {name}")
        return f.read()


def _snapshot(fd, path):
    return tuple(_read(fd, name, i != 0) for i, name in enumerate(_names(path)))


def _write(fd, name, before, after, private):
    # Same private/single-link discipline as fsutil.open_private_file, using
    # dir_fd to avoid chmod of unrelated settings directories during planning.
    if before == after:
        return
    if _read(fd, name, private) != before:
        raise OSError(f"settings changed during apply at {name}")
    if after is None:
        os.unlink(name, dir_fd=fd)
        return
    tmp = ".tokenblame-" + secrets.token_hex(16)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    raw = os.open(tmp, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(raw, "wb") as f:
            os.fchmod(raw, 0o600)
            f.write(after)
        if _read(fd, tmp, True) != after or _read(fd, name, private) != before:
            raise OSError(f"file drift while preparing {name}")
        if before is None:
            os.link(tmp, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
        else:
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            tmp = None
    finally:
        if tmp is not None:
            os.unlink(tmp, dir_fd=fd)


def _apply(path, inputs, outputs, uninstall):
    names = _names(path)
    with _parent(path, create=not uninstall) as fd:
        if fd is None or _snapshot(fd, path) != inputs:
            raise OSError("settings changed since planning")
        # Preserve recovery material if a write fails. A partial pair blocks
        # further changes until inspected. Never replace a foreign backup.
        for i in ((0, 2, 1) if uninstall else (1, 2, 0)):
            _write(fd, names[i], inputs[i], outputs[i], i != 0)


def _select(providers, flags):
    if providers is not None and flags:
        raise ValueError("use providers or provider flags, not both")
    if flags:
        flags = dict(flags)
        if "gemini" in flags:
            flags["gemini_cli"] = flags.pop("gemini")
        if set(flags).difference(HOOK_PATHS) or any(type(v) is not bool for v in flags.values()):
            raise ValueError("invalid provider flags")
        return [name for name in HOOK_PATHS if flags.get(name)]
    if providers is None:
        return list(HOOK_PATHS)
    names = [providers] if isinstance(providers, str) else list(providers)
    if set(names).difference(HOOK_PATHS):
        raise ValueError("unknown provider")
    return list(dict.fromkeys(names))


def apply_4agent_hooks(home_dir, *, providers=None, include_guard=False, uninstall=False,
                       dry_run=False, command_bin="tokenblame", **flags) -> dict:
    """Select all four by default or pass providers / individual boolean flags.

    Guard is additive. Uninstall only owns entries recorded by this installer.
    The returned diff contains local settings, so keep the plan private.
    """
    home = Path(home_dir)
    if not home.is_absolute() or ".." in home.parts or home == Path(home.anchor):
        raise ValueError("supply an absolute, non-root home directory")
    home = _system_tmp_alias(home)
    selected = _select(providers, flags)
    results, changes = [], []
    for provider in selected:
        path = home / HOOK_PATHS[provider]
        with _parent(path) as fd:
            inputs = _snapshot(fd, path)
        outputs = _edit(provider, inputs, include_guard, uninstall, command_bin)
        changed = inputs != outputs
        status = "not_installed" if uninstall else "already_installed"
        if changed:
            changes.append((path, inputs, outputs))
            status = ("would_uninstall" if uninstall else "would_install") if dry_run else (
                "uninstalled" if uninstall else "installed")
        old, new = [(v[0] or b"").decode().splitlines(keepends=True) for v in (inputs, outputs)]
        results.append({"provider": provider, "settings_path": str(path), "status": status,
                        "backup_path": str(path.with_name(_names(path)[1])) if inputs[1] is not None
                        or outputs[1] is not None else None,
                        "diff": "".join(difflib.unified_diff(old, new, str(path), str(path)))})
    if not dry_run:
        for path, inputs, outputs in changes:
            _apply(path, inputs, outputs, uninstall)
    return {"mode": "uninstall" if uninstall else "install", "dry_run": dry_run,
            "home_dir": str(home), "providers_targeted": selected, "results": results}


def _system_tmp_alias(home):
    # Only translate the system alias. Keep nested links visible to O_NOFOLLOW.
    for alias in ("/tmp", "/var"):
        if home.is_relative_to(alias) and os.uname().sysname == "Darwin":
            target = "private" + alias
            if (os.path.islink(alias) and os.lstat(alias).st_uid == 0
                    and os.readlink(alias) in (target, "/" + target)):
                return Path("/") / target / home.relative_to(alias)
    return home


def plan_4agent_hooks(home_dir, **options) -> dict:
    """Validate every selected path and return the same plan as dry-run."""
    return apply_4agent_hooks(home_dir, **{**options, "dry_run": True})
