"""What a repository, a link or a ledger may make TokenBlame do: start no program, fetch nothing, change no file outside
its output folder, and always end. The ordinary kinds of repositories and links must go on giving the same numbers.

Every home, repository, log and program here is made up. A made-up program only writes a line into a marker file. The
real command line runs in an empty environment, so nothing of this computer is read.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from test_integrity import FENCE, PINS, assert_git_call_is_closed
from tokenblame import fsutil, gitenv, gitmemo, joiner, ledger, patch_match, quota, redact, store, survival
from tokenblame.harvesters import harvest_cache_path
from tokenblame.schema import SessionRecord

ROOT = Path(__file__).resolve().parent.parent
ME = "me@example.invalid"
NOW = int(time.time())
KEEP = "KEEP THIS TEXT\n"
POSIX = "shell programs, FIFOs and links are made the POSIX way"

SIGNATURES = {
    "openpgp": ("-----BEGIN PGP SIGNATURE-----", "", "iQEz", "-----END PGP SIGNATURE-----"),
    "ssh": ("-----BEGIN SSH SIGNATURE-----", "U1NIU0lH", "-----END SSH SIGNATURE-----"),
    "x509": ("-----BEGIN SIGNED MESSAGE-----", "MIIB", "-----END SIGNED MESSAGE-----"),
}
#: name: (signature of the last commit, .gitattributes, the repository's own settings)
PROGRAMS = {
    "openpgp": ("openpgp", "", '[log]\n\tshowSignature = true\n[gpg]\n\tprogram = {h}\n'),
    "ssh": ("ssh", "", '[log]\n\tshowSignature = true\n[gpg]\n\tformat = ssh\n[gpg "ssh"]\n\tprogram = {h}\n'
                       '\tallowedSignersFile = {root}/signers\n'),
    "x509": ("x509", "", '[log]\n\tshowSignature = true\n[gpg "x509"]\n\tprogram = {h}\n'),
    "textconv": (None, "*.py diff=x\n", '[diff "x"]\n\ttextconv = {h}\n'),
    "fsmonitor": (None, "", '[core]\n\tfsmonitor = {h}\n'),
}
PARTIAL = '[extensions]\n\tpartialClone = origin\n[remote "origin"]\n\tpromisor = true\n'
#: how a missing object could be fetched
TRANSPORTS = {
    "ext": '\turl = ext::{h}\n[protocol "ext"]\n\tallow = always\n',
    "sshCommand": '\turl = ssh://host.invalid/r\n[core]\n\tsshCommand = {h}\n',
    "uploadpack": '\turl = {root}/sibling\n\tuploadpack = {h}\n',
    "insteadOf": '\turl = zz:r\n[url "ext::{h} "]\n\tinsteadOf = zz:\n[protocol "ext"]\n\tallow = always\n',
}
DAYS = (80, 55, 40, 20, 10, 3)


def _iso(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _lines(n: int, tag: str) -> str:
    return "".join(f"def {tag}_function_{i}(value):\n    return value + {i}  # {tag} line {i}\n" for i in range(n))


class World:
    """A made-up home in a folder of its own."""

    def __init__(self, tc: unittest.TestCase):
        self.root = Path(tempfile.mkdtemp(prefix="tb312-")).resolve()
        tc.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home, self.code, self.out = self.root / "home", self.root / "home" / "code", self.root / "out"
        self.marker = self.root / "marker"
        self.path = os.environ.get("PATH", "")
        self.calls_dir = self.root / "calls"
        for d in (self.code, self.root / "tmp"):
            d.mkdir(parents=True)
        (self.root / "signers").write_text(f"{ME} ssh-ed25519 AAAA\n", encoding="utf-8")

    def env(self) -> dict[str, str]:
        return {"PATH": self.path, "HOME": str(self.home), "USERPROFILE": str(self.home),  # the home folder on Windows
                "TMPDIR": str(self.root / "tmp"), "PYTHONPATH": str(ROOT),
                "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_SYSTEM": os.devnull,
                # Windows programs need these to start; absent elsewhere
                **{k: os.environ[k] for k in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP") if k in os.environ}}

    def here(self):
        """The same environment for a function called in this process."""
        return mock.patch.dict(os.environ, self.env(), clear=True)

    # ---- repositories
    def git(self, cwd: Path, *args: str, when: float | None = None, data: bytes | None = None) -> str:
        env = self.env()
        if when is not None:
            env.update(GIT_AUTHOR_DATE=f"{int(when)} +0000", GIT_COMMITTER_DATE=f"{int(when)} +0000")
        p = subprocess.run(["git", "-C", str(cwd), "-c", "user.name=Me", "-c", f"user.email={ME}", "-c",
                            "core.fsmonitor=false", "-c", "protocol.file.allow=always", *args],
                           env=env, input=data, capture_output=True)
        if p.returncode:
            raise AssertionError(f"git {args}: {p.stderr.decode('utf-8', 'replace')}")
        return p.stdout.decode("utf-8").strip()

    def init(self, path: Path, *options: str) -> Path:
        path.mkdir(parents=True)
        self.git(path, "init", "-q", "-b", "main", *options)
        self.settings(path / ".git", f"[user]\n\temail = {ME}\n")
        return path

    @staticmethod
    def settings(gitdir: Path, text: str) -> None:
        with (gitdir / "config").open("a", encoding="utf-8") as f:
            f.write(text)

    def commit(self, repo: Path, subject: str, when: float) -> tuple[str, float, str]:
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", subject, when=when)
        return self.git(repo, "rev-parse", "HEAD"), when, subject

    def two_commits(self, path: Path, *, signature: str | None = None, attributes: str = "",
                    ages: tuple[float, ...] = (50 * 86400, 3 * 86400)) -> list[tuple[str, float, str]]:
        self.init(path)
        if attributes:
            (path / ".gitattributes").write_text(attributes, encoding="utf-8")
        done = []
        for n, age in enumerate(ages):
            (path / "app.py").write_text(_lines(4 + 3 * n, "app"), encoding="utf-8")
            done.append(self.commit(path, f"Step {n}", time.time() - age))  # the hook looks at the last two minutes
        if signature:
            oid, when, subject = done.pop()
            header, _, message = self.git(path, "cat-file", "commit", oid).partition("\n\n")
            signed = f"{header}\ngpgsig " + "\n ".join(SIGNATURES[signature]) + f"\n\n{message}\n"
            oid = self.git(path, "hash-object", "-t", "commit", "-w", "--stdin", data=signed.encode())
            self.git(path, "update-ref", "refs/heads/main", oid)
            done.append((oid, when, subject))
        return done

    def six_commits(self, repo: Path, extra=lambda i: None) -> list[tuple[str, float, str]]:
        done = []
        for i, days in enumerate(DAYS):
            (repo / "app.py").write_text(_lines(9 if i == 4 else 5 + 3 * i, "app"), encoding="utf-8")
            (repo / f"mod{i}.py").write_text(_lines(4, f"mod{i}"), encoding="utf-8")
            extra(i)
            done.append(self.commit(repo, f"Change number {i}" if i != 5 else 'Revert "Change number 4"',
                                    NOW - days * 86400))
        return done

    def with_submodule(self, path: Path) -> str:
        """The id of a commit that changes a file and moves the submodule `sub` on."""
        self.init(path)
        sub = self.init(path / "sub")
        (sub / ".gitattributes").write_text("*.py diff=x\n", encoding="utf-8")
        for n in (1, 2):
            (sub / "part.py").write_text(_lines(2 * n, "part"), encoding="utf-8")
            self.commit(sub, f"Part {n}", NOW - 9 * 86400)
            (path / "app.py").write_text(_lines(3 * n, "app"), encoding="utf-8")
            oid, _, _ = self.commit(path, f"Whole {n}", NOW - 8 * 86400)
        return oid

    # ---- made-up programs
    def program(self, then: str = "exit 0") -> str:
        p = self.root / "program.sh"
        p.write_text(f"#!/bin/sh\necho started >> '{self.marker}'\n{then}\n", encoding="utf-8")
        p.chmod(0o755)
        return str(p)

    def started(self) -> int:
        n = len(self.marker.read_text(encoding="utf-8").splitlines()) if self.marker.exists() else 0
        self.marker.unlink(missing_ok=True)
        return n

    # ---- logs
    def log(self, cwd: Path, commits=(), sid: str = "s1", base: Path | None = None) -> Path:
        folder = (base or self.home / ".claude" / "projects") / f"p-{sid}"
        folder.mkdir(parents=True, exist_ok=True)
        rows, common = [], {"cwd": str(cwd), "sessionId": sid, "gitBranch": "main", "version": "2.1.0"}
        for n, (oid, when, subject) in enumerate(commits or [("", NOW - 600, "")]):
            use = {"type": "tool_use", "id": f"t{sid}{n}", "name": "Bash",
                   "input": {"command": f"git commit -m '{subject}'" if oid else "ls"}}
            text = f"[main {oid[:7]}] {subject}\n 2 files changed, 6 insertions(+)" if oid else "app.py"
            rows.append({**common, "type": "assistant", "timestamp": _iso(when - 20), "requestId": f"r{sid}{n}",
                         "uuid": f"a{sid}{n}", "message": {
                             "id": f"m{sid}{n}", "role": "assistant", "model": "claude-opus-4-6", "content": [use],
                             "usage": {"input_tokens": 1000 + n, "output_tokens": 500 + n,
                                       "cache_creation_input_tokens": 200, "cache_read_input_tokens": 3000}}})
            rows.append({**common, "type": "user", "timestamp": _iso(when + 2), "uuid": f"u{sid}{n}",
                         "message": {"role": "user", "content": [
                             {"type": "tool_result", "tool_use_id": f"t{sid}{n}", "content": text}]},
                         "toolUseResult": {"stdout": text, "stderr": "", "interrupted": False}})
        path = folder / f"{sid}.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return path

    def codex_log(self, cwd: Path) -> None:
        sid, t = "11111111-1111-4111-8111-111111111111", NOW - 6 * 86400
        folder = self.home / ".codex" / "sessions" / "2026" / "12" / "20"
        folder.mkdir(parents=True)
        use = {"input_tokens": 900, "cached_input_tokens": 300, "output_tokens": 77, "reasoning_output_tokens": 7,
               "total_tokens": 977}
        rows = [{"timestamp": _iso(t), "type": "session_meta",
                 "payload": {"id": sid, "cwd": str(cwd), "cli_version": "0.100.0"}},
                {"timestamp": _iso(t + 1), "type": "turn_context", "payload": {"model": "gpt-5.4", "cwd": str(cwd)}},
                {"timestamp": _iso(t + 5), "type": "event_msg", "payload": {
                    "type": "token_count", "info": {"total_token_usage": use, "last_token_usage": use}}}]
        (folder / f"rollout-2026-12-20T00-00-00-{sid}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    # ---- the real command line
    def run(self, *args: str, stdin: str = "", cwd: Path | None = None, timeout: float = 120):
        return subprocess.run([sys.executable, "-B", "-m", "tokenblame.cli", *args], env=self.env(), input=stdin,
                              cwd=str(cwd or self.root), capture_output=True, text=True, encoding="utf-8",
                              timeout=timeout)

    def build(self, *args: str, timeout: float = 120):
        return self.run("build", "--out-dir", str(self.out), "--scan-root", str(self.code), *args, timeout=timeout)

    def ir(self) -> dict:
        return json.loads((self.out / "observatory-ir.json").read_text(encoding="utf-8"))

    def figures(self) -> dict:
        t = self.ir()["totals"]
        d, b = t["durability"], t["measured_buckets"]
        return {"tokens": (b["generated_output"], b["fresh_input"], b["cached_read"]),
                "cost": round(t["api_equiv_cost_usd"], 6), "commits": t["commits"],
                "linked": (d["ai_attributed_commits"], d["ai_reverted_commits"]), "now": d["line_survival_30d_pct"],
                "later": {k: (c["added_lines"], c["surviving_lines"], c["unobserved_lines"] + c["unobserved_commits"])
                          for k, c in d["cohorts"].items()}}

    def hook(self, cwd: Path, spool: Path):
        payload = {"session_id": "s1", "cwd": str(cwd), "tool_name": "Bash",
                   "tool_input": {"command": "git commit -m x"},
                   "tool_response": {"stdout": "", "stderr": "", "exit_code": 0}}
        return self.run("record-hook", "--provider", "claude", "--spool-file", str(spool), stdin=json.dumps(payload),
                        cwd=cwd)

    # ---- every git process, by a `git` earlier in PATH that writes down its arguments and its GIT_* variables
    def record_git(self) -> None:
        real, folder = shutil.which("git", path=self.path), self.root / "bin"
        self.calls_dir.mkdir()
        folder.mkdir()
        (folder / "git").write_text(
            f"#!/bin/sh\nf=$(mktemp '{self.calls_dir}/XXXXXXXX')\nenv | grep '^GIT_' > \"$f.env\"\n"
            f"printf '%s\\0' \"$@\" > \"$f\"\nmv \"$f\" \"$f.call\"\nexec '{real}' \"$@\"\n", encoding="utf-8")
        (folder / "git").chmod(0o755)
        self.path = f"{folder}{os.pathsep}{self.path}"

    def git_calls(self) -> list[tuple[list[str], dict[str, str]]]:
        """The calls since the last look (not one that TokenBlame's time limit ended before it was written down)."""
        calls = []
        for f in sorted(self.calls_dir.glob("*.call")):
            env = dict(x.split("=", 1) for x in f.with_suffix(".env").read_text(encoding="utf-8").splitlines())
            calls.append((["git", *f.read_text(encoding="utf-8").split("\0")[:-1]], env))
        for f in list(self.calls_dir.iterdir()):
            f.unlink()
        return calls


def _tree(folder: Path) -> dict[str, bytes]:
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def _subcommand(cmd: list[str]) -> str:
    i = 1
    while cmd[i].startswith("-"):
        i += 2 if cmd[i] in ("-C", "-c") else 1
        if i >= len(cmd):
            return cmd[-1]
    return cmd[i]


@unittest.skipIf(os.name == "nt", POSIX)
class ProgramsNamedInARepository(unittest.TestCase):
    def test_a_build_starts_none(self):
        for name, (signature, attributes, settings) in PROGRAMS.items():
            for logged in (False, True):
                with self.subTest(setting=name, log=logged):
                    w = World(self)
                    commits = w.two_commits(w.code / "r", signature=signature, attributes=attributes)
                    w.settings(w.code / "r" / ".git", settings.format(h=w.program('cat "$1"'), root=w.root))
                    if logged:
                        w.log(w.code / "r", commits)
                    p = w.build()
                    self.assertEqual((p.returncode, w.ir()["totals"]["commits"]), (0, 2), p.stderr)
                    self.assertEqual(w.started(), 0)

    def test_a_missing_object_is_not_fetched(self):
        for name, transport in TRANSPORTS.items():
            for logged in (False, True):
                with self.subTest(transport=name, log=logged):
                    w = World(self)
                    repo = w.code / "r"
                    commits = w.two_commits(repo)
                    (w.root / "sibling").mkdir()
                    # without a log only the history is asked: the last commit is missing; with one, an old file is
                    gone = w.git(repo, "rev-parse", "HEAD~1:app.py") if logged else commits[-1][0]
                    (repo / ".git" / "objects" / gone[:2] / gone[2:]).unlink()
                    w.git(repo, "config", "core.repositoryFormatVersion", "1")
                    w.settings(repo / ".git", PARTIAL + transport.format(h=w.program("exit 1"), root=w.root))
                    if logged:
                        w.log(repo, commits)
                    before = _tree(repo / ".git")
                    p = w.build()
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(w.started(), 0)
                    self.assertEqual(_tree(repo / ".git"), before)

    def _places(self, w: World, repo: Path, oid: str) -> dict:
        s = SessionRecord(session_id="s", provider="claude", model="claude-opus-4-6", status="MEASURED",
                          bucket_fidelity="4_bucket", day="2026-12-20", timestamp="2026-12-20T00:00:00Z",
                          linked_oids=[oid])
        return {
            "patch id": lambda: self.assertIsNotNone(patch_match.compute_commit_patch_id(repo, oid)),
            "added lines": lambda: survival._extract_commit_added_lines(str(repo), oid, "sub"),
            "patch size": lambda: joiner._record_linked_diff_bytes([s], {oid: {"oid": oid, "repo_root": str(repo)}}),
            "survival": lambda: self.assertGreater(survival.measure_30d_line_survival(
                str(repo), [oid], snapshot_oid=oid)["added_lines"], 0),
            "tracked files": lambda: self.assertIsNotNone(joiner._doc_share(str(repo))),
        }

    def test_a_changed_submodule_starts_none_of_its_own(self):
        for setting in ("[diff]\n\texternal = {h}\n", '[diff "x"]\n\tcommand = {h}\n'):
            w = World(self)
            repo = w.code / "whole"
            oid = w.with_submodule(repo)
            w.settings(repo / ".git", "[diff]\n\tsubmodule = diff\n")
            w.settings(repo / "sub" / ".git", setting.format(h=w.program()))
            for place, call in self._places(w, repo, oid).items():
                if place in ("patch id", "added lines", "patch size"):
                    with self.subTest(setting=setting, place=place), w.here():
                        call()
                        self.assertEqual(w.started(), 0)

    def test_a_changed_submodule_does_not_start_the_file_watcher(self):
        w = World(self)
        repo = w.code / "whole"
        oid = w.with_submodule(repo)
        w.settings(repo / ".git", f"[core]\n\tfsmonitor = {w.program()}\n")
        for place, call in self._places(w, repo, oid).items():
            if place != "patch id":  # that one already switched it off
                with self.subTest(place=place), w.here():
                    call()
                    self.assertEqual(w.started(), 0)

    def test_the_hook_in_a_committed_folder_that_is_itself_a_repository(self):
        for name in ("openpgp", "ssh", "x509"):
            with self.subTest(signature=name):
                w = World(self)
                w.two_commits(w.root / "source", signature=name, ages=(30, 5))
                origin = w.init(w.root / "origin")
                inner = origin / "inner"
                shutil.copytree(w.root / "source" / ".git", inner,
                                ignore=shutil.ignore_patterns("hooks", "logs", "info"))
                w.git(inner, "config", "core.worktree", ".")
                w.settings(inner, PROGRAMS[name][2].format(h=w.program(), root=w.root))
                (inner / "refs" / "heads" / ".keep").touch()
                w.git(origin, "add", "-f", ".")
                w.git(origin, "commit", "-q", "-m", "All")
                w.git(w.root, "clone", "-q", str(origin), str(w.code / "clone"))
                w.started()
                p = w.hook(w.code / "clone" / "inner", w.out / "commit_provenance.jsonl")
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
                self.assertEqual(w.started(), 0)
                rows = (w.out / "commit_provenance.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(rows), 1)  # the hook did read that repository


@unittest.skipIf(os.name == "nt", POSIX)
class EveryGitCall(unittest.TestCase):
    def test_build_hook_guard_and_author_lookup(self):
        w = World(self)
        repo = w.code / "r"
        w.init(repo)
        commits = w.six_commits(repo)
        w.git(repo, "switch", "-q", "-c", "side", "HEAD~2")
        (repo / "side.py").write_text(_lines(5, "side"), encoding="utf-8")
        side = w.commit(repo, "Side work", NOW - 5 * 86400)
        w.git(repo, "switch", "-q", "main")
        (repo / "side.py").write_text(_lines(5, "side"), encoding="utf-8")
        w.commit(repo, "Side work, squashed", NOW - 4 * 86400)
        (repo / "last.py").write_text(_lines(2, "last"), encoding="utf-8")
        w.commit(repo, "Just now", time.time())
        w.log(repo, [*commits, side])
        w.record_git()
        seen = set()
        inherited = {"GIT_DIR": "/nonexistent", "GIT_ALLOW_PROTOCOL": "ext", "GIT_CONFIG_COUNT": "0"}
        real_env = w.env

        def short_id():  # a build looks one up only for a repository that does not lie in a temporary folder
            with w.here():
                self.assertEqual(joiner._git_prefix_resolve(str(repo), [side[0][:9]]), {side[0][:9]: side[0]})

        with mock.patch.object(w, "env", lambda: {**real_env(), **inherited}):
            for name, run in (("build", lambda: w.build()), ("build", short_id),
                              ("record-hook", lambda: w.hook(repo, w.out / "commit_provenance.jsonl")),
                              ("guard", lambda: w.run("guard", "--repo", str(repo)))):
                p = run()
                calls = w.git_calls()
                self.assertTrue(calls, f"{name}: {p}")
                for cmd, env in calls:
                    sub = _subcommand(cmd)
                    seen.add((name, sub))
                    if {"--format=", "--unified=0"} <= set(cmd):
                        seen.add((name, "show: a squashed commit"))
                    # the patch id also reads the commit itself, not what a replace ref puts in its place
                    patch_id = name == "record-hook" and sub in ("cat-file", "show", "patch-id")
                    assert_git_call_is_closed(self, cmd, env, {"GIT_NO_REPLACE_OBJECTS": "1"} if patch_id else {})
                    if sub == "blame":
                        self.assertIn("--no-textconv", cmd)
                    if sub in ("show", "log", "diff") and {"-p", "--unified=0", "--no-notes"} & set(cmd):
                        self.assertLessEqual({"--no-ext-diff", "--no-textconv"}, set(cmd))
                    self.assertNotIn("--no-lazy-fetch", cmd)  # unknown to git before 2.45
        self.assertLessEqual({  # every module that asks git had its turn
            ("build", "config"), ("build", "log"), ("build", "for-each-ref"), ("build", "show"), ("build", "blame"),
            ("build", "ls-files"), ("build", "ls-tree"), ("build", "rev-list"), ("build", "merge-base"),
            ("build", "cat-file"), ("build", "--version"), ("build", "show: a squashed commit"),
            ("record-hook", "rev-parse"), ("record-hook", "log"), ("record-hook", "cat-file"), ("record-hook", "show"),
            ("record-hook", "patch-id"), ("guard", "ls-files")}, seen)

    def test_the_values(self):
        self.assertEqual(PINS, {"log.showsignature": "false", "core.fsmonitor": "", "diff.submodule": "short",
                                "fetch.bundleuri": ""})
        self.assertEqual(FENCE, {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_TERMINAL_PROMPT": "0"})


class CommitIdsFromALedger(unittest.TestCase):
    def _worklog(self, folder: Path, repo: Path, oid: object) -> Path:
        (folder / "shareable").mkdir(parents=True)
        (folder / "private").mkdir()
        (folder / "shareable" / "ledger.json").write_text(json.dumps({
            "occurrences": [{"source_id": "x"}],
            "logical_commits": [{"full_oid": oid, "subject": "Made up", "occurrence_idx": [0],
                                 "clock_ts": _iso(NOW - 590)}]}), encoding="utf-8")
        (folder / "private" / "receipt.json").write_text(json.dumps({
            "sources_locator": [{"source_id": "x", "path": str(repo), "lane": "Projects"}]}), encoding="utf-8")
        return folder

    @unittest.skipIf(os.name == "nt", POSIX)
    def test_anything_but_a_full_id_is_left_out(self):
        for kind in ("option", "short", "upper case", "null", "number", "absent"):
            with self.subTest(kind=kind):
                w = World(self)
                commits = w.two_commits(w.code / "r")
                w.log(w.code / "r", commits)
                w.log(w.code / "r", sid="s2")  # beside the ledger's commit in time, so git is asked about its id
                written = w.root / "written"
                oid = {"option": f"--output={written}", "short": commits[0][0][:12], "upper case": "A" * 40,
                       "null": None, "number": 1234567890123, "absent": None}[kind]
                worklog = self._worklog(w.root / "worklog", w.code / "r", oid)
                if kind == "absent":
                    f = worklog / "shareable" / "ledger.json"
                    f.write_text(f.read_text(encoding="utf-8").replace('"full_oid": null, ', ""), encoding="utf-8")
                before = _tree(w.code / "r")
                p = w.build("--gwl-dir", str(worklog))
                self.assertEqual((p.returncode, p.stderr), (0, ""))
                self.assertFalse(written.exists())
                self.assertEqual(_tree(w.code / "r"), before)
                self.assertEqual(w.figures()["commits"], 2)
                self.assertEqual(w.figures()["now"], 100.0)

    def test_full_ids_of_both_lengths_are_read(self):
        with tempfile.TemporaryDirectory() as td:
            for n in (40, 64):
                folder = self._worklog(Path(td) / str(n), Path(td), "0a" * (n // 2))
                self.assertEqual([c["oid"] for c in joiner.load_git_worklog(folder)[0]], ["0a" * (n // 2)])

    def test_survival_asks_git_only_about_full_ids(self):
        odd, full = {"--output=x", "abc1234", "A" * 40}, "0a" * 20
        with tempfile.TemporaryDirectory() as td, mock.patch.object(survival, "_git_run") as run, \
                mock.patch.object(survival, "_resolve_ref_oid", return_value=full):
            found = survival.measure_30d_line_survival(td, [*sorted(odd), full])
        asked = {word for c in run.call_args_list for word in c.args[0]}
        self.assertIn(full, asked)
        self.assertFalse(asked & odd)
        self.assertEqual(found["eligible_commits"], 1)

    def test_cohorts_ask_git_only_about_full_ids(self):
        odd, full = {"--output=x", "abc1234", "A" * 40}, "0a" * 20
        rows = [{"oid": o, "committer_epoch": NOW - 45 * 86400} for o in (*sorted(odd), full)]
        with tempfile.TemporaryDirectory() as td, mock.patch.object(survival, "_git_run") as run, \
                mock.patch.object(survival, "_resolve_ref_oid", return_value="0b" * 20):
            run.return_value = subprocess.CompletedProcess([], 0, "0b" * 20 + "\n", "")
            found = survival.measure_cohort_line_survival(td, rows, as_of_epoch=float(NOW))
        asked = {word for c in run.call_args_list for word in c.args[0]}
        self.assertIn(full, asked)
        self.assertFalse(asked & odd)
        self.assertEqual(found["t30d"]["matured_commits"], 1)

    def test_the_patch_size_asks_git_only_about_full_ids(self):
        s = SessionRecord(session_id="s", provider="claude", model="claude-opus-4-6", status="MEASURED",
                          bucket_fidelity="4_bucket", day="2026-12-20", timestamp="2026-12-20T00:00:00Z",
                          linked_oids=["--output=x", "abc1234", "A" * 40])
        with tempfile.TemporaryDirectory() as td, mock.patch.object(joiner, "_git_run") as run:
            joiner._record_linked_diff_bytes([s], {o: {"oid": o, "repo_root": td} for o in s.linked_oids})
        self.assertFalse(run.called)


@unittest.skipIf(os.name == "nt", POSIX)
class OutputFilesThatAreLinks(unittest.TestCase):
    """The file outside keeps its text and its mode; the command ends with 2 and one plain line."""

    def _link(self, w: World, name: str, kind: str, text: str = KEEP) -> Path:
        outside = w.root / "outside.txt"
        outside.write_text(text, encoding="utf-8")
        outside.chmod(0o644)
        w.out.mkdir(mode=0o700, exist_ok=True)
        if kind == "symlink":
            (w.out / name).symlink_to(outside)
        else:
            os.link(outside, w.out / name)
        return outside

    def _refused(self, p, outside: Path, name: str, text: str = KEEP) -> None:
        self.assertEqual(outside.read_text(encoding="utf-8"), text)
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)
        self.assertEqual((p.returncode, p.stdout, len(p.stderr.splitlines())), (2, "", 1), p.stderr[-600:])
        self.assertTrue(p.stderr.startswith("tokenblame: "), p.stderr)
        self.assertIn(name, p.stderr)

    def test_build(self):
        for name in ("observatory.html", "observatory-ir.json", "last_build.json", "observatory.sqlite",
                     "shareable-ir.json", "shareable-observatory.html", harvest_cache_path(Path()).name):
            for kind in ("symlink", "hard link"):
                with self.subTest(file=name, kind=kind):
                    w = World(self)
                    outside = self._link(w, name, kind)
                    p = w.build(*(("--shareable",) if name.startswith("shareable") else ()))
                    self._refused(p, outside, name)
                    self.assertEqual(os.listdir(w.out), [name])

    def test_a_damaged_cache_stays_where_it_is(self):
        w = World(self)
        outside = self._link(w, "observatory.html", "symlink")
        (w.out / harvest_cache_path(Path()).name).write_bytes(b"not a database " * 400)
        before = _tree(w.out)
        self._refused(w.build(), outside, "observatory.html")
        self.assertEqual(_tree(w.out), before)

    def test_attribution(self):
        for name in ("exact_v3.jsonl", "attribution_v3_diagnostics.json"):
            for kind in ("symlink", "hard link"):
                with self.subTest(file=name, kind=kind):
                    w = World(self)
                    outside = self._link(w, name, kind)
                    self._refused(w.run("attribution-v3", "--out-dir", str(w.out)), outside, name)
                    self.assertEqual(os.listdir(w.out), [name])

    def test_burn_alert(self):
        ir = json.dumps({"feed": [{"day": dt.date.today().isoformat(), "session_list": [
            {"attribution": "HIGH_BURN_NO_COMMIT", "provider": "claude", "session_id": "s", "model": "m",
             "day": dt.date.today().isoformat(), "api_equiv_cost_usd": 99.0,
             "buckets": {"generated_output": 900_000, "fresh_input": 5}}]}]})
        text = '{"alerted_keys": ["old"], "candidate_keys": ["new"]}'
        for name in ("burn_alert_state.json", "pending_burn_alert.json", "precheck_health.json"):
            for kind in ("symlink", "hard link"):
                for command in (("precheck-burn", "--no-refresh"), ("ack-burn-alert",)):
                    if name == "precheck_health.json" and command[0] == "ack-burn-alert":
                        continue  # not one of its files
                    with self.subTest(file=name, kind=kind, command=command[0]):
                        w = World(self)
                        outside = self._link(w, name, kind, text)
                        (w.out / "observatory-ir.json").write_text(ir, encoding="utf-8")
                        if command[0] == "ack-burn-alert" and name != "pending_burn_alert.json":
                            (w.out / "pending_burn_alert.json").write_text(text, encoding="utf-8")
                        before = _tree(w.out)
                        self._refused(w.run(*command, "--out-dir", str(w.out)), outside, name, text)
                        self.assertEqual(_tree(w.out), before)

    def test_burn_alert_with_a_link_that_the_build_refuses(self):
        for name in ("observatory.html", "observatory.sqlite", harvest_cache_path(Path()).name):
            with self.subTest(file=name):
                w = World(self)
                outside = self._link(w, name, "symlink")
                self._refused(w.run("precheck-burn", "--out-dir", str(w.out)), outside, name)
                self.assertEqual(os.listdir(w.out), [name])

    def test_quota_save(self):
        for kind in ("symlink", "hard link"):
            for text in (KEEP, '{"plan": "pro"}\n'):
                with self.subTest(kind=kind, text=text):
                    w = World(self)
                    outside = self._link(w, "quota_calibration.json", kind, text)
                    p = w.run("quota", "--out-dir", str(w.out), "--reset-anchor", _iso(NOW - 3 * 86400),
                              "--used-pct", "25", "--save")
                    self._refused(p, outside, "quota_calibration.json", text)
                    self.assertEqual(os.listdir(w.out), ["quota_calibration.json"])

    def test_a_broken_quota_file(self):
        w = World(self)
        self.assertEqual(w.build().returncode, 0)
        for text in (b"not JSON", b"[]", b"\xff\xfe", b"[" * 100_000, b'{"reset_anchor": 5}', b'{"reset_anchor": "x"}',
                     b'{"usd_per_1pct": "x"}', b'{"usd_per_1pct": []}', b'{"filters": []}', b'{"filters": {"model": 5}}'):
            for save in ((), ("--save",)):
                with self.subTest(text=text[:30], save=save):
                    (w.out / "quota_calibration.json").write_bytes(text)
                    given = () if b"reset_anchor" in text else ("--reset-anchor", _iso(NOW - 3 * 86400))
                    p = w.run("quota", "--out-dir", str(w.out), "--no-refresh", *given, *save)
                    self.assertNotIn("Traceback", p.stderr)
                    if p.returncode:
                        self.assertEqual((p.returncode, p.stdout, len(p.stderr.splitlines())), (2, "", 1), p.stderr[-600:])
                        self.assertEqual((w.out / "quota_calibration.json").read_bytes(), text)
                    if b"{" not in text:
                        self.assertEqual(p.returncode, 2)
                        self.assertIn("quota_calibration.json", p.stderr)

    def test_exported_ledger(self):
        for more in ((), ("--with-commits",), ("--no-refresh",)):
            for kind in ("symlink", "hard link", "linked folder", "folder"):
                with self.subTest(options=more, kind=kind):
                    w = World(self)
                    outside, target = w.root / "outside.txt", w.root / "ledger.jsonl"
                    outside.write_text(KEEP, encoding="utf-8")
                    if kind == "symlink":
                        target.symlink_to(outside)
                    elif kind == "hard link":
                        os.link(outside, target)
                    elif kind == "folder":
                        target.mkdir()
                    else:
                        (w.root / "there").mkdir()
                        (w.root / "way").symlink_to(w.root / "there")
                        target = w.root / "way" / "ledger.jsonl"
                    p = w.run("export-ledger", "--out-dir", str(w.out), "--output", str(target), *more)
                    self.assertEqual((p.returncode, p.stdout, len(p.stderr.splitlines())), (2, "", 1), p.stderr[-600:])
                    self.assertIn(f"cannot write {target}", p.stderr)
                    self.assertEqual(outside.read_text(encoding="utf-8"), KEEP)
                    self.assertFalse(w.out.exists())
                    self.assertFalse((w.root / "there" / "ledger.jsonl").exists())

    def test_ledger_and_quota_file_with_a_second_name(self):
        for write in (lambda p: ledger.write_ledger_jsonl(p, []), lambda p: quota.save_quota_file(p, {"plan": "x"})):
            w = World(self)
            outside = self._link(w, "file.json", "hard link")
            with self.assertRaises(OSError):
                write(w.out / "file.json")
            self.assertEqual(outside.read_text(encoding="utf-8"), KEEP)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)
            # a second name that appears after the first look: the opened file is looked at before it is emptied
            with mock.patch.object(fsutil, "refuse_link", create=True), self.assertRaises(OSError):
                write(w.out / "file.json")
            self.assertEqual(outside.read_text(encoding="utf-8"), KEEP)

    def test_the_folder_itself(self):
        for command in (("build",), ("attribution-v3",), ("export-ledger",), ("precheck-burn", "--no-refresh")):
            for there in (True, False):
                with self.subTest(command=command[0], target_exists=there):
                    w = World(self)
                    target = w.root / "target"
                    if there:
                        target.mkdir()
                        target.chmod(0o755)
                    w.out.symlink_to(target)
                    p = w.run(*command, "--out-dir", str(w.out))
                    self.assertEqual((p.returncode, p.stdout, len(p.stderr.splitlines())), (2, "", 1), p.stderr[-600:])
                    self.assertIn(str(w.out), p.stderr)
                    self.assertEqual(target.exists(), there)
                    if there:
                        self.assertEqual((stat.S_IMODE(target.stat().st_mode), os.listdir(target)), (0o755, []))

    def test_the_hook_never_stops_the_agent(self):
        for kind in ("file", "folder"):
            with self.subTest(link=kind):
                w = World(self)
                w.two_commits(w.code / "r", ages=(30, 5))
                if kind == "file":
                    outside = self._link(w, "commit_provenance.jsonl", "hard link")
                else:
                    (w.root / "target").mkdir()
                    w.out.symlink_to(w.root / "target")
                p = w.hook(w.code / "r", w.out / "commit_provenance.jsonl")
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
                if kind == "file":
                    self.assertEqual(outside.read_text(encoding="utf-8"), KEEP)
                else:
                    self.assertEqual(os.listdir(w.root / "target"), [])


@unittest.skipIf(os.name == "nt", POSIX)
class SideFilesOfADatabase(unittest.TestCase):
    """SQLite keeps `-wal`, `-shm` and `-journal` beside a database, and writes into what stands there."""

    CACHE = harvest_cache_path(Path()).name

    def _world(self) -> World:
        w = World(self)
        repo = w.code / "r"
        w.log(repo, w.two_commits(repo))
        return w

    def _link(self, w: World, name: str, kind: str) -> Path:
        outside = w.root / "outside.txt"
        outside.unlink(missing_ok=True)
        outside.write_text(KEEP, encoding="utf-8")
        outside.chmod(0o644)
        w.out.mkdir(mode=0o700, exist_ok=True)
        for side in ("-wal", "-shm", "-journal"):
            for db in ("observatory.sqlite", self.CACHE):
                (w.out / (db + side)).unlink(missing_ok=True)
        (os.link if kind == "hard link" else os.symlink)(outside, w.out / name)
        return outside

    def _refused(self, w: World, p, outside: Path, name: str, before: dict) -> None:
        self.assertEqual(outside.read_bytes(), KEEP.encode())
        self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o644)
        self.assertEqual((p.returncode, p.stdout, len(p.stderr.splitlines())), (2, "", 1), p.stderr[-600:])
        self.assertIn(name, p.stderr)
        self.assertEqual(_tree(w.out), before)

    def test_build(self):
        for built in (False, True):
            w = self._world()
            if built:
                self.assertEqual(w.build().returncode, 0)
            for db in ("observatory.sqlite", self.CACHE):
                for side in ("-wal", "-shm", "-journal"):
                    for kind in ("symlink", "hard link"):
                        with self.subTest(second_build=built, file=db + side, kind=kind):
                            outside = self._link(w, db + side, kind)
                            before = _tree(w.out)
                            self._refused(w, w.build(), outside, db + side, before)

    def test_commands_that_only_read(self):
        """SQLite writes into `-shm` even when a database is opened for reading."""
        w = self._world()
        self.assertEqual(w.build().returncode, 0)
        out = ("--out-dir", str(w.out))
        quota_args = ("quota", *out, "--no-refresh", "--reset-anchor", _iso(NOW - 3 * 86400), "--used-pct", "25")
        for command in (("prescribe", *out), ("roi", *out), ("roi", "--store", str(w.out / "observatory.sqlite")),
                        ("observations", *out), ("summary", *out), ("bloat", *out, "--no-refresh"), quota_args,
                        ("export-ledger", *out, "--no-refresh")):
            with self.subTest(command=command):
                (w.out / "observatory.sqlite-shm").unlink(missing_ok=True)
                self.assertEqual(w.run(*command).returncode, 0)
                outside = self._link(w, "observatory.sqlite-shm", "hard link")
                before = _tree(w.out)
                self._refused(w, w.run(*command), outside, "observatory.sqlite-shm", before)

    def test_each_reader_of_the_store(self):
        """One command calls several of them, so the first would hide that a later one does not look."""
        w = self._world()
        self.assertEqual(w.build().returncode, 0)
        db = w.out / "observatory.sqlite"
        outside = self._link(w, "observatory.sqlite-shm", "hard link")
        for read, *more in ((store.query_observations, False), (store.query_summary_from_store, w.out / "x.html"),
                            (store.query_window_rows,), (store.query_commit_columns,)):
            with self.subTest(read=read.__name__), self.assertRaises(fsutil.LinkRefused):
                read(db, *more)
            self.assertEqual(outside.read_bytes(), KEEP.encode())

    def test_a_store_that_is_itself_a_link_can_be_read(self):
        w = self._world()
        self.assertEqual(w.build().returncode, 0)
        (w.root / "store.sqlite").symlink_to(w.out / "observatory.sqlite")
        self.assertEqual(w.run("roi", "--store", str(w.root / "store.sqlite")).returncode, 0)
        outside = self._link(w, "observatory.sqlite-shm", "hard link")  # SQLite looks beside the real file
        self._refused(w, w.run("roi", "--store", str(w.root / "store.sqlite")), outside, "observatory.sqlite-shm",
                      _tree(w.out))

    def test_real_ones_left_by_a_crash(self):
        """A program that ends in the middle of its work leaves plain files there: the next build takes them up."""
        crash = ("import os, sqlite3, sys\nc = sqlite3.connect(sys.argv[1])\nc.execute('PRAGMA journal_mode=' + sys.argv[2])\n"
                 "c.execute('PRAGMA cache_size=1')\nc.execute('CREATE TABLE left_over (x)')\nc.commit()\n"
                 "c.executemany('INSERT INTO left_over VALUES (?)', [('x' * 900,)] * 2000)\nos._exit(0)\n")
        for db, mode, sides in (("observatory.sqlite", "WAL", ("-wal", "-shm")), (self.CACHE, "WAL", ("-wal", "-shm")),
                                (self.CACHE, "DELETE", ("-journal",))):
            with self.subTest(file=db, mode=mode):
                w = self._world()
                self.assertEqual(w.build().returncode, 0)
                figures = w.figures()
                subprocess.run([sys.executable, "-c", crash, str(w.out / db), mode], env=w.env(), check=True)
                for side in sides:
                    self.assertGreater((w.out / (db + side)).stat().st_size, 0)
                for _ in range(2):
                    p = w.build()
                    self.assertEqual((p.returncode, p.stderr), (0, ""))
                    self.assertEqual(w.figures(), figures)
                self.assertEqual(w.run("roi", "--out-dir", str(w.out)).returncode, 0)


#: The real command line with a fifth of each time limit for Git. It writes down each call that used its limit up, and lets
#: `git show` of the commits in the last argument use it up although the repository answers.
QUICK = """\
import subprocess, sys
from tokenblame import cli
run, (log, slow) = subprocess.run, sys.argv[1:3]
def quick(cmd, **kw):
    if cmd[0] != "git" or not kw.get("timeout"):
        return run(cmd, **kw)
    kw["timeout"] /= 5
    try:
        if "show" in cmd and any(o in cmd for o in slow.split(",")):
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])
        return run(cmd, **kw)
    except subprocess.TimeoutExpired:
        with open(log, "a") as f:
            f.write(" ".join(cmd) + "\\n")
        raise
subprocess.run = quick
sys.exit(cli.main(sys.argv[3:]))
"""


@unittest.skipIf(os.name == "nt", POSIX)
class ARepositoryThatHangs(unittest.TestCase):
    """Git waits for ever in it. It is given up for this build, named, and measured again when it answers."""

    COMMITS = 8

    def _world(self) -> tuple[World, Path, list[str]]:
        w = World(self)
        repo, env = w.code / "r", w.env()
        w.env = lambda: {**env, "GIT_AUTHOR_EMAIL": ME}  # the commits are known although Git cannot read the settings
        commits = w.two_commits(repo, ages=tuple((50 - 6 * n) * 86400 for n in range(self.COMMITS)))
        w.log(repo, commits)
        return w, repo, [c[0] for c in commits]

    def _quick_build(self, w: World, slow: str = "-") -> tuple[str, list[str]]:
        """What the build printed, and the calls that used up their time limit."""
        log = w.root / "waited"
        log.write_text("", encoding="utf-8")
        p = subprocess.run([sys.executable, "-B", "-c", QUICK, str(log), slow, "build", "--out-dir", str(w.out),
                            "--scan-root", str(w.code)], env=w.env(), cwd=str(w.root), capture_output=True, text=True,
                           encoding="utf-8", timeout=120)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        return p.stdout, log.read_text(encoding="utf-8").splitlines()

    def _commits(self, w: World) -> dict[str, tuple]:
        return {c["oid"]: (c["surviving_lines"], c.get("diff_bytes")) for d in w.ir()["feed"] for c in d["commit_list"]}

    def _hang(self, w: World, repo: Path, place: str) -> Path:
        if place == "include":
            fifo = w.root / "waiting"
            w.settings(repo / ".git", f"[include]\n\tpath = {fifo}\n")
        else:
            fifo = repo / ".git" / place
        os.mkfifo(fifo)
        return fifo

    def _given_up_and_measured_again(self, place: str) -> None:
        w, repo, oids = self._world()
        self.assertEqual(w.build().returncode, 0)
        figures, commits = w.figures(), self._commits(w)
        self.assertEqual(set(commits), set(oids))
        self.assertTrue(all(None not in c for c in commits.values()), commits)
        fifo = self._hang(w, repo, place)
        for n in range(3):
            with contextlib.closing(sqlite3.connect(w.out / harvest_cache_path(Path()).name)) as conn:
                conn.execute("DELETE FROM git_memo WHERE kind NOT IN ('probe', 'git_dirs')")
                if n:  # nothing to fall back on
                    conn.execute("DELETE FROM repo_survival_cache")
                conn.commit()
            printed, waited = self._quick_build(w)
            # six at once, and a small question after each: no more with more commits
            self.assertLessEqual(len(waited), 12, "\n".join(waited))
            now = w.figures()
            self.assertEqual({k: now[k] for k in ("tokens", "cost", "commits", "linked")},
                             {k: figures[k] for k in ("tokens", "cost", "commits", "linked")})
            self.assertEqual(self._commits(w), {o: (None, None) for o in oids})
            if n:
                self.assertIsNone(now["now"])
                self.assertEqual([c[:2] for c in now["later"].values()], [(0, 0)] * 3)
            else:
                self.assertEqual((now["now"], now["later"]), (figures["now"], figures["later"]))
            self.assertIn(str(repo), printed)
            self.assertEqual(w.ir()["totals"]["author_filter"]["status"], "PARTIAL")
            for text in (w.ir()["totals"]["author_filter"]["warning"],
                         (w.out / "observatory.html").read_text(encoding="utf-8")):
                self.assertIn("not measured in this build", text)
        fifo.unlink()
        p = w.build()
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertNotIn("not measured in this build", p.stdout)
        self.assertEqual((w.figures(), self._commits(w)), (figures, commits))

    def test_the_error_is_not_the_one_of_a_slow_commit(self):
        """Callers remember a commit that used its time limit up as slow, but nothing about a repository given up."""
        asked = []

        def waits(cmd, **kw):
            asked.append(cmd)
            raise subprocess.TimeoutExpired(cmd, kw["timeout"])

        with mock.patch.object(gitenv, "given_up", set()), mock.patch.object(subprocess, "run", waits):
            for calls in (2, 2):  # the call and one small question; then none
                with self.assertRaises(gitenv.NoAnswer) as e:
                    gitenv.run_git(["git", "-C", "somewhere", "show", "x"], timeout=1)
                self.assertNotIsInstance(e.exception, subprocess.TimeoutExpired)
                self.assertEqual(len(asked), calls)
            for run in (joiner._git_run, survival._git_run):
                self.assertRaises(gitenv.NoAnswer, run, ["git", "-C", "somewhere", "show", "x"], timeout=1)
            self.assertIsNone(patch_match.compute_commit_patch_id("somewhere", "a" * 40))
            self.assertEqual(len(asked), 2)

    def test_behind_an_included_file(self):
        self._given_up_and_measured_again("include")

    def test_at_the_attributes(self):
        self._given_up_and_measured_again("info/attributes")

    def test_at_the_list_of_other_object_folders(self):
        self._given_up_and_measured_again("objects/info/alternates")

    def test_it_is_not_given_up_for_a_few_slow_commits(self):
        """Two commits whose patch takes too long in a repository that answers: the others are measured."""
        w, _, oids = self._world()
        for _ in range(3):
            printed, _ = self._quick_build(w, slow=",".join(oids[:3]))
            self.assertNotIn("not measured in this build", printed)
            got = self._commits(w)
            self.assertEqual([o for o in oids if got[o][0] is None], oids[:3])

    def test_the_next_build_in_the_same_process_asks_again(self):
        with mock.patch.object(gitenv, "given_up", {"/made/up"}) as given_up, mock.patch.object(joiner, "given_up", given_up):
            joiner.build_observatory_ir(sessions=[], commits=[], episodes=[], repo_map={}, harvest_stats={},
                                        provenance_records=[], discover_repos=False)
            self.assertEqual(given_up, set())

    def test_in_a_first_build(self):
        w, repo, _ = self._world()
        self._hang(w, repo, "include")
        printed, waited = self._quick_build(w)
        self.assertLessEqual(len(waited), 4, "\n".join(waited))
        self.assertIn("1 repos could not be enumerated", printed)
        self.assertIn(str(repo), printed)


@unittest.skipIf(os.name == "nt", POSIX)
class FilesThatNeverEnd(unittest.TestCase):
    #: git itself waits at such a file until TokenBlame's own time limits end it: once, not once for each commit
    LIMIT = 40

    def _second_build_with(self, place: str) -> None:
        w = World(self)
        repo, env = w.code / "r", w.env()
        # with the address given here the commits are known although git cannot read the settings
        w.env = lambda: {**env, "GIT_AUTHOR_EMAIL": ME}
        w.log(repo, w.two_commits(repo, ages=(3 * 86400,)))
        self.assertEqual(w.build().returncode, 0)
        if place == "refs":
            os.mkfifo(repo / ".git" / "refs" / "waiting")
        else:
            os.mkfifo(w.root / "waiting")
            w.settings(repo / ".git", f"[include]\n\tpath = {w.root}/waiting\n")
        try:
            p = w.build(timeout=self.LIMIT)
        except subprocess.TimeoutExpired:
            self.fail("the build did not end")
        self.assertEqual(p.returncode, 0, p.stderr[-600:])
        self.assertEqual((w.figures()["tokens"][0], w.figures()["commits"]), (500, 1))

    def test_a_build_ends_beside_one_among_the_refs(self):
        self._second_build_with("refs")

    def test_a_build_ends_beside_one_that_the_settings_include(self):
        self._second_build_with("include")

    def test_a_folder_in_place_of_a_file_leaves_no_descriptor_open(self):
        fds = "/proc/self/fd" if os.path.isdir("/proc/self/fd") else "/dev/fd"
        with tempfile.TemporaryDirectory() as td:
            before = len(os.listdir(fds))
            self.assertEqual({gitmemo._read(td) for _ in range(200)}, {b"\0absent"})
            self.assertEqual(gitmemo._read(os.devnull), b"\0absent")  # nor is a device read: some never end
            self.assertEqual(len(os.listdir(fds)), before)
            Path(td, "plain").write_bytes(b"text\n")
            self.assertEqual({gitmemo._read(str(Path(td, "plain"))) for _ in range(200)}, {b"text\n"})
            self.assertEqual(len(os.listdir(fds)), before)


class NamesInTheShareableFile(unittest.TestCase):
    def test_a_private_model_name_without_a_rollout(self):
        row = {"threads": 1, "tokens": 5, "first_day": "2026-12-20", "last_day": "2026-12-20"}
        ir = joiner.build_observatory_ir(sessions=[], commits=[], episodes=[], repo_map={}, harvest_stats={},
                                         provenance_records=[], discover_repos=False)
        ir["totals"]["codex_sqlite_only_by_model"] = {"example/private-name": row, "gpt-5.4": dict(row, tokens=6)}
        shared = redact.build_shareable_ir(ir)
        self.assertNotIn("example/private-name", json.dumps(shared))
        self.assertEqual(sorted(r["tokens"] for r in shared["totals"]["codex_sqlite_only_by_model"].values()), [5, 6])
        self.assertIn("gpt-5.4", shared["totals"]["codex_sqlite_only_by_model"])

    def test_the_help_does_not_say_any_more_that_a_plain_name_stays(self):
        p = World(self).run("build", "--help")
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertIn("--shareable", p.stdout)
        self.assertNotIn("without a slash", " ".join(p.stdout.split()))


def _figures(tokens: tuple, now: float, t30: tuple, t60: tuple, *, cost=0.12, commits=6, linked=(6, 1)) -> dict:
    return {"tokens": tokens, "cost": cost, "commits": commits, "linked": linked, "now": now,
            "later": {"t30d": t30, "t60d": t60, "t90d": (0, 0, 0)}}


_ONE_LOG = (3015, 7215, 18000)
_ORDINARY = _figures((3092, 7815, 18300), 88.46, (46, 42, 0), (18, 18, 0))
#: What 3.1.1 gives for each kind, and how many git processes its second build starts.
EXPECTED: dict[str, tuple[dict, int]] = {
    "ordinary": (_ORDINARY, 2),
    "shallow": (_figures(_ONE_LOG, 89.8, (0, 0, 0), (0, 0, 0), commits=3, linked=(3, 1)), 2),
    "shallow_with_an_old_branch": (_figures((3521, 8421, 21000), 100.0, (0, 0, 2), (0, 0, 0), cost=0.14, commits=4,
                                            linked=(4, 1)), 2),
    "linked_worktree": (_figures((3515, 8415, 21000), 88.46, (46, 42, 0), (18, 18, 0), cost=0.14, commits=7,
                                 linked=(7, 1)), 2),
    "bare_with_worktrees": (_figures((3006, 7206, 18000), 88.46, (46, 42, 0), (18, 18, 0)), 4),
    "submodule": (_figures(_ONE_LOG, 86.79, (51, 45, 0), (22, 21, 0)), 2),
    "sha256": (_figures(_ONE_LOG, 0.0, (46, 0, 0), (18, 0, 0)), 2),
    "log_folders_moved_and_linked_back": (_ORDINARY, 2),
    "one_linked_log": (_ORDINARY, 2),
    "link_above_the_output_folder": (_ORDINARY, 2),
}


@unittest.skipIf(os.name == "nt", POSIX)
class OrdinaryKinds(unittest.TestCase):
    """Nothing changes for the repositories and links that people have."""

    # ---- one method per kind: it fills the world
    def _ordinary(self, w: World) -> None:
        repo = w.init(w.code / "r")
        w.log(repo, w.six_commits(repo))
        w.codex_log(repo)

    def _server(self, w: World) -> tuple[Path, list]:
        server = w.init(w.root / "server")
        commits = w.six_commits(server)
        w.git(server, "config", "uploadpack.allowFilter", "true")
        w.git(server, "config", "uploadpack.allowAnySHA1InWant", "true")
        return server, commits

    def _shallow(self, w: World) -> None:
        server, commits = self._server(w)
        w.git(w.root, "clone", "-q", "--depth", "3", f"file://{server}", str(w.code / "r"))
        w.settings(w.code / "r" / ".git", f"[user]\n\temail = {ME}\n")
        w.log(w.code / "r", commits)

    def _shallow_with_an_old_branch(self, w: World) -> None:
        """What the main branch looked like 30 days after the old commit lies behind the cut: never to be known."""
        server, commits = self._server(w)
        w.git(server, "switch", "-q", "-c", "old", "HEAD~4")
        (server / "old.py").write_text(_lines(5, "old"), encoding="utf-8")
        old = w.commit(server, "Old work", NOW - 52 * 86400)
        w.git(server, "switch", "-q", "main")
        w.git(w.root, "clone", "-q", "--depth", "2", "--no-single-branch", f"file://{server}", str(w.code / "r"))
        w.settings(w.code / "r" / ".git", f"[user]\n\temail = {ME}\n")
        w.log(w.code / "r", [*commits, old])

    def _linked_worktree(self, w: World) -> None:
        repo, other = w.init(w.code / "r"), w.code / "feature"
        w.log(repo, w.six_commits(repo))
        w.git(repo, "worktree", "add", "-q", "-b", "feature", str(other))
        (other / "feature.py").write_text(_lines(6, "feature"), encoding="utf-8")
        w.log(other, [w.commit(other, "Feature work", NOW - 2 * 86400)], "s2")

    def _bare_with_worktrees(self, w: World) -> None:
        server, commits = self._server(w)
        dotted, plain = w.code / "dotted", w.code / "plain.git"
        dotted.mkdir()
        w.git(w.root, "clone", "-q", "--bare", str(server), str(dotted / ".bare"))
        (dotted / ".git").write_text("gitdir: ./.bare\n", encoding="utf-8")
        w.git(w.root, "clone", "-q", "--bare", str(server), str(plain))
        for bare, tree in ((dotted, dotted / "main"), (plain, plain / "tree")):
            w.settings(dotted / ".bare" if bare is dotted else plain, f"[user]\n\temail = {ME}\n")
            w.git(bare, "worktree", "add", "-q", str(tree), "main")
        w.log(dotted / "main", commits[:3], "s1")
        w.log(dotted, commits[3:], "s2")

    def _submodule(self, w: World) -> None:
        server, _ = self._server(w)
        repo = w.init(w.code / "r")
        w.git(repo, "submodule", "add", "-q", str(server), "part")
        w.log(repo, w.six_commits(
            repo, lambda i: w.git(repo / "part", "checkout", "-q", "HEAD~1") if i in (2, 4) else None))

    def _sha256(self, w: World) -> None:
        repo = w.init(w.code / "r", "--object-format=sha256")
        w.log(repo, w.six_commits(repo))

    def _log_folders_moved_and_linked_back(self, w: World) -> None:
        self._ordinary(w)
        for name in (".claude", ".codex/sessions"):
            there = w.root / "disk" / name.replace("/", "-")
            there.parent.mkdir(exist_ok=True)
            shutil.move(w.home / name, there)
            (w.home / name).symlink_to(there)

    def _one_linked_log(self, w: World) -> None:
        self._ordinary(w)
        log = w.home / ".claude" / "projects" / "p-s1" / "s1.jsonl"
        shutil.move(log, w.root / "s1.jsonl")
        log.symlink_to(w.root / "s1.jsonl")

    def _link_above_the_output_folder(self, w: World) -> None:
        self._ordinary(w)
        (w.root / "disk").mkdir()
        (w.root / "way").symlink_to(w.root / "disk")
        w.out = w.root / "way" / "out"

    def test_same_numbers_and_no_more_git_processes(self):
        for kind, (figures, processes) in EXPECTED.items():
            with self.subTest(kind=kind):
                w = World(self)
                getattr(self, "_" + kind)(w)
                w.record_git()
                repos = [p for p in w.code.rglob("objects") if p.is_dir()]
                before = [_tree(p) for p in repos]
                for n in (1, 2):
                    p = w.build()
                    calls = len(w.git_calls())
                    self.assertEqual((p.returncode, p.stderr), (0, ""))
                    self.assertEqual(w.figures(), figures, f"build {n}")
                self.assertLessEqual(calls, processes)
                self.assertEqual([_tree(p) for p in repos], before)

    def test_a_link_from_elsewhere_to_the_page(self):
        w = World(self)
        self._ordinary(w)
        w.out.mkdir()
        (w.root / "page.html").symlink_to(w.out / "observatory.html")
        (w.root / "folder").symlink_to(w.out)
        for _ in range(2):
            self.assertEqual(w.build().returncode, 0)
            page = (w.out / "observatory.html").read_bytes()
            self.assertGreater(len(page), 1000)
            self.assertEqual((w.root / "page.html").read_bytes(), page)
            self.assertEqual((w.root / "folder" / "observatory.html").read_bytes(), page)

    def test_a_partial_clone(self):
        w = World(self)
        server, commits = self._server(w)
        repo = w.code / "r"
        w.git(w.root, "clone", "-q", "--filter=blob:none", f"file://{server}", str(repo))
        w.settings(repo / ".git", f"[user]\n\temail = {ME}\n")
        w.log(repo, commits)
        w.codex_log(repo)
        before = _tree(repo / ".git")
        whole = EXPECTED["ordinary"][0]
        for _ in range(2):
            p = w.build()
            self.assertEqual((p.returncode, p.stderr), (0, ""))
            self.assertEqual(_tree(repo / ".git"), before)
            f = w.figures()
            self.assertEqual({k: f[k] for k in ("tokens", "cost", "commits", "linked")},
                             {k: whole[k] for k in ("tokens", "cost", "commits", "linked")})
            self.assertIsNone(f["now"])  # not measured, which is not 0 %
            self.assertEqual([(added, kept) for added, kept, _ in f["later"].values()], [(0, 0)] * 3)
            self.assertEqual([k for k, (_, _, missing) in f["later"].items() if missing], ["t30d", "t60d"])
        ids = w.git(repo, "rev-list", "--objects", "--all", "--no-object-names")
        w.git(repo, "cat-file", "--batch-check", data=ids.encode())  # the owner of the clone fetches what is missing
        self.assertNotEqual(_tree(repo / ".git"), before)
        self.assertEqual(w.build().returncode, 0)
        self.assertEqual(w.figures(), whole)


if __name__ == "__main__":
    unittest.main()
