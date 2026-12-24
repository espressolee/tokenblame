"""Windows logs read in the Linux container (docs/advanced.md, "Windows (Docker)"). Every path and log is made up."""
from __future__ import annotations

import contextlib
import io
import json
import ntpath
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from test_agy_sessions_review_r1_378 import _db as summaries_db
from test_tb1_incremental import World
from test_tb2 import AntigravityModelNames
from test_v24 import _make_opencode_db
from tokenblame import cli, config, guard_route, harvesters, joiner, observations, prescribe, provenance, store

WIN = r"C:\Users\me\code"


class _WinOs:
    """`os` as on Windows: ntpath, backslash, no POSIX-only flags."""

    name, sep, altsep, pathsep, path = "nt", "\\", "/", ";", ntpath

    def __getattr__(self, item: str):
        if item in ("O_NOFOLLOW", "O_DIRECTORY"):
            raise AttributeError(item)
        return getattr(os, item)


class PathMap(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.alpha = self.w.repos[0]
        self.set_map(f"{WIN}={self.w.home / 'projects'}")

    def set_map(self, value: str) -> None:
        p = mock.patch.dict(os.environ, {"TOKENBLAME_PATH_MAP": value})
        p.start()
        self.addCleanup(p.stop)

    def log(self, sid: str, cwd: str, command_dir: str = "", codex: bool = False) -> None:
        """A session that commits in `alpha`, with every path spelled as Windows would."""
        folder, make = (self.w.codex, lambda: self.w.codex_lines(sid, self.alpha, True)) if codex else (
            self.w.claude, lambda: self.w.claude_lines(sid, self.alpha))

        def respell(v):
            if isinstance(v, dict):
                return {k: respell(x) for k, x in v.items()}
            if isinstance(v, list):
                return [respell(x) for x in v]
            if not isinstance(v, str):
                return v
            if v.startswith("{"):  # Codex arguments: JSON inside JSON
                return json.dumps(respell(json.loads(v)))
            return v.replace(f"git -C {self.alpha} ", f"git -C {command_dir or cwd} ").replace(str(self.alpha), cwd)

        text = "".join(json.dumps(respell(json.loads(line))) + "\n" for line in make().splitlines())
        self.assertNotIn(str(self.w.home), text)
        (folder / f"{sid}.jsonl").write_text(text)

    def build(self) -> dict[str, dict]:
        cli.build_command(None, None, self.w.out, None, None)
        return {r["session_id"]: r for r in store.query_window_rows(self.w.out / "observatory.sqlite")}

    def test_every_spelling_of_a_mapped_path_finds_its_commit(self):
        for sid, cwd, codex in (("back", WIN + r"\alpha", False), ("slash", "C:/Users/me/code/alpha", False),
                                ("drive", r"c:\users\Me\code\alpha", False), ("gitbash", "/c/Users/me/code/alpha", False),
                                ("wsl", "/mnt/c/Users/me/code/alpha", False), ("codex", WIN + r"\alpha", True)):
            with self.subTest(sid):
                for f in self.w.files():
                    f.unlink()
                shutil.rmtree(self.w.out)
                self.w.commit(self.alpha)
                self.log(sid, cwd, codex=codex)
                row = self.build()[sid]
                self.assertEqual(row["repo_name"], "alpha")
                self.assertEqual(row["causality_tier"], "EXACT_TRANSCRIPT_OID", row)

    def test_command_dir_and_cwd_may_be_spelled_differently(self):
        self.w.commit(self.alpha)
        self.log("mixed", "C:\\Users\\me", command_dir="/c/Users/me/code/alpha")
        self.assertEqual(self.build()["mixed"]["causality_tier"], "EXACT_TRANSCRIPT_OID")

    def test_a_repository_outside_the_map_is_never_linked(self):
        """The folder names and even the commit text match a mapped repository; the place does not."""
        for n, cwd in enumerate((r"D:\other\alpha", WIN + r"2\alpha", r"D:\workspaces\alpha",
                                 r"D:\x\alpha\.claude\worktrees\t", "/d/other/alpha")):
            self.log(f"out{n}", cwd)
        self.log("outcodex", r"D:\other\alpha", codex=True)
        rows = self.build()
        self.assertEqual(len(rows), 6)
        for sid, r in rows.items():
            self.assertNotEqual(r["causality_tier"], "EXACT_TRANSCRIPT_OID", sid)
            self.assertNotIn(r["attribution"], ("VERIFIED_OUTCOME", "WINDOW_OUTCOME", "SHA_META_OUTCOME"), sid)
            self.assertIsNone(r["canonical_repo_root"], (sid, r["repo_name"]))

    def test_origin_name_does_not_link_an_unmapped_path(self):
        repos = {"/repos/app": ("Projects", "app")}
        for cwd in (r"D:\other\app", "/d/other/app"):
            self.assertEqual(joiner.resolve_cwd_to_repo(cwd, "https://example.org/x/app.git", repos), (None,) * 3)

    def test_longest_prefix_wins_and_the_rest_keeps_its_case(self):
        self.set_map(r"C:\Users\me=/home;c:/users/me/code/=/repos; D:\ = /d-drive")
        pairs = config.path_map()
        for raw, want in ((r"C:\Users\me\code\App\Src", "/repos/App/Src"), (r"C:\Users\me\docs", "/home/docs"),
                          (WIN, "/repos"), (r"d:\x\..\y", "/d-drive/y"), ("/c:/Users/me/code/a", "/repos/a"),
                          (r"C:\Users\meg\x", r"C:\Users\meg\x"), ("/srv/x", "/srv/x"), ("", ""), (None, None)):
            self.assertEqual(config.map_path(raw, pairs), want, raw)

    def test_a_map_that_cannot_be_read_stops_with_one_sentence(self):
        for bad in (r"C:\code", "/code=/repos", r"C:\code=repos"):
            self.set_map(bad)
            with self.assertRaisesRegex(SystemExit, "TOKENBLAME_PATH_MAP"):
                config.path_map()

    def test_a_changed_map_works_on_logs_already_read(self):
        self.w.commit(self.alpha)
        self.log("s", WIN + r"\alpha")
        self.set_map(r"E:\none=/none")
        self.assertNotEqual(self.build()["s"]["repo_name"], "alpha")
        self.set_map(f"{WIN}={self.w.home / 'projects'}")
        self.assertEqual(self.build()["s"]["repo_name"], "alpha")

    def test_temp_folders_stay_out_after_mapping(self):
        for p in (r"C:\Users\me\AppData\Local\Temp\pytest-1\repo", r"C:\Windows\Temp\x\repo",
                  "/repos/AppData/Local/Temp/pytest-1/repo"):
            self.assertFalse(joiner.gate1_outside_temp([p], ("/tmp/",)), p)
        self.assertTrue(joiner.gate1_outside_temp(["/work/windows/temp/x", WIN], ("/tmp/",)))


class CanonicalPaths(unittest.TestCase):
    def test_drive_root_is_kept_without_allow_missing(self):
        fake = mock.Mock(wraps=ntpath)
        del fake.ALLOW_MISSING
        fake.sep = "\\"

        def realpath(p, *, strict=False):
            if p == "C:":
                return r"C:\Some\Other\Cwd"
            if strict and p not in (r"C:\Users", r"C:\Users\dev", r"C:\Users\dev\repo"):
                raise FileNotFoundError(p)
            return p

        fake.realpath.side_effect = realpath
        fake.islink.return_value = False
        win = _WinOs()
        win.path = fake
        with mock.patch.object(prescribe, "os", win):
            for raw in (r"C:\Users\dev\repo\a.py", "C:/Users/dev/repo/a.py"):
                self.assertEqual(prescribe._canonical(raw), r"C:\Users\dev\repo\a.py")

    def test_roots_compare_without_case_on_windows(self):
        fake = mock.Mock(wraps=ntpath)
        fake.ALLOW_MISSING = object()
        fake.realpath.side_effect = lambda p, **kw: ntpath.normpath(p)
        win = _WinOs()
        win.path = fake
        with mock.patch.object(prescribe, "os", win):
            res = prescribe.infer_cross_cwd_repos(r"C:\Users\dev", [r"c:\users\dev\repo\src\app.py"],
                                                  [r"C:\Users\dev\repo"])
        self.assertEqual(res["primary_inferred_root"], r"C:\Users\dev\repo")

    @unittest.skipIf(os.name == "nt", "the host reads Windows paths itself")
    def test_a_windows_path_is_not_a_relative_path_on_linux(self):
        self.assertIsNone(prescribe._canonical(r"D:\other\a.py", "/repos/app"))


class CommandWords(unittest.TestCase):
    def test_commit_command_with_windows_paths(self):
        for cmd, want in (
                (r'cd C:\Users\dev\repo && C:\Program Files\Git\cmd\git.exe commit -m "feat"', r"C:\Users\dev\repo"),
                (r'"C:\Program Files\Git\cmd\git.exe" -C D:\w\repo commit -m x', r"D:\w\repo"),
                (r"cd C:\Users\dev; git -C D:\w\repo commit -m x", r"D:\w\repo")):
            self.assertEqual(provenance.extract_git_commit_hint(cmd), ("git commit", want), cmd)

    def test_verbs(self):
        for cmd, want in ((r"C:\Users\dev\.venv\Scripts\python.exe -m pytest -q", "pytest"),
                          (r'"C:\Program Files\Git\cmd\git.exe" status', "git"), ("npm.cmd test", "npm")):
            self.assertEqual(harvesters._extract_safe_cmd_verb(cmd), want)
        self.assertTrue(observations.invokes_test(r".venv\Scripts\python.exe -m pytest"))
        ev = {"tool": "shell", "command": r'"C:\Program Files\Git\cmd\git.exe" commit --no-verify -m x'}
        self.assertIn("no_verify", guard_route.check_transcript_concealment([ev]))

    def test_git_dash_c_and_report_paths(self):
        self.assertEqual(harvesters._shell_paths(r"git.exe -C D:\w\repo status"), [r"D:\w\repo"])
        (claim,) = harvesters.report_path_claims(r"mytool send --report-path C:\w\out\REPORT.md")
        self.assertEqual(claim["path"], r"C:\w\out\REPORT.md")

    def test_posix_commands_are_split_as_before(self):
        import shlex
        for cmd in ("git commit -m 'a b'", r"cd /a\ b", r'printf "x:\n"', r'echo "say \"hi\"" c:\\n', "a=1 b"):
            self.assertEqual(config.shell_split(cmd), shlex.split(cmd), cmd)


class ClosedHandles(unittest.TestCase):
    def tracked(self, module):
        opened, closed, real = [], [], sqlite3.connect

        class Conn:
            def __init__(self, inner):
                self._inner = inner
                opened.append(self)

            def close(self):
                closed.append(self)
                self._inner.close()

            def __getattr__(self, name):
                return getattr(self._inner, name)

        p = mock.patch.object(module.sqlite3, "connect", side_effect=lambda *a, **kw: Conn(real(*a, **kw)))
        return p, opened, closed

    def test_a_database_without_our_tables_is_closed(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "other.sqlite"
            with contextlib.closing(sqlite3.connect(db)) as c:
                c.execute("CREATE TABLE other (x)")
            for module, call in (
                    (store, lambda: store.query_summary_from_store(db, db)),
                    (joiner, lambda: joiner.load_workspace_context(Path(td)))):
                p, opened, closed = self.tracked(module)
                with p, mock.patch.dict(os.environ, {"TOKENBLAME_TASK_DB_FILE": db.name}):
                    call()
                self.assertEqual(len(opened), 1, module.__name__)
                self.assertEqual(set(map(id, opened)), set(map(id, closed)), module.__name__)

    def test_cache_is_closed_when_a_parser_fails(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "claude"
            root.mkdir()
            (root / "s.jsonl").write_text("{}\n")
            closed = []
            real = harvesters.IncrementalCache.close
            with mock.patch.object(harvesters.IncrementalCache, "close",
                                   lambda c: (closed.append(1), real(c))), \
                    mock.patch.object(harvesters, "parse_claude_jsonl", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    harvesters.harvest_all(Path(td) / "c.sqlite", use_default_roots=False, claude_root=root)
            self.assertEqual(closed, [1])


class InitOnWindows(unittest.TestCase):
    def test_init_points_to_the_docker_section(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / ".claude").mkdir()
            for extra in ([], ["--dry-run"], ["--json"]):
                said = io.StringIO()
                with mock.patch.object(cli, "os", _WinOs()), contextlib.redirect_stderr(said):
                    self.assertEqual(cli.main(["init", "--claude", "--home-dir", td, *extra]), 2)
                text = said.getvalue().strip()
                self.assertEqual(text.count("\n"), 0, text)
                self.assertIn("Windows (Docker)", text)
            self.assertEqual(list((Path(td) / ".claude").iterdir()), [])
        doc = (Path(__file__).resolve().parents[1] / "docs" / "advanced.md").read_text(encoding="utf-8")
        self.assertIn("\n## Windows (Docker)\n", doc)


@unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "needs folder modes")
class ReadOnlyLogFolders(unittest.TestCase):
    """A mounted log folder cannot take the `-shm` file that SQLite wants beside a database in WAL mode."""

    def test_all_databases_are_read_and_nothing_is_written_beside_them(self):
        w = World(self)
        oc = w.home / ".local" / "share" / "opencode"
        agy = w.home / ".gemini" / "antigravity"
        oc.mkdir(parents=True)
        _make_opencode_db(oc / "opencode.db")
        AntigravityModelNames.session(self, w, "conv", [{}, {}], {343: "Gemini 2.5 Pro"}, [343, 343])
        summaries_db(agy / "conversation_summaries.db", [("conv", str(w.repos[1]), "")])
        codex = w.home / ".codex" / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(codex)) as c:
            c.execute("CREATE TABLE threads (id, model, tokens_used, created_at, cwd, git_sha, git_branch, git_origin_url)")
            c.commit()
        dbs = [oc / "opencode.db", agy / "conversations" / "conv.db", agy / "conversation_summaries.db", codex]
        for db in dbs:  # the newest rows are in a write-ahead log without its -shm, as after a copy or a crash
            c = sqlite3.connect(db)
            self.addCleanup(c.close)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA wal_autocheckpoint=0")
            if db is codex:
                c.execute("INSERT INTO threads VALUES ('pruned', 'gpt-5.5', 77, ?, ?, NULL, NULL, NULL)",
                          (int(w.now), str(w.repos[0])))
            else:
                c.execute("CREATE TABLE extra (x)")
            c.commit()
            for name in (db.name, db.name + "-wal"):
                shutil.copyfile(db.with_name(name), db.with_name("copy-" + name))
            c.close()
            for p in db.parent.glob(db.name + "*"):
                p.unlink()
            for name in (db.name, db.name + "-wal"):
                db.with_name("copy-" + name).rename(db.with_name(name))
            self.assertGreater(db.with_name(db.name + "-wal").stat().st_size, 0)
        folders = {db.parent for db in dbs}
        before = {f: sorted(p.name for p in f.iterdir()) for f in folders}
        for f in folders:
            os.chmod(f, 0o555)
            self.addCleanup(os.chmod, f, 0o755)
        recs, stats = harvesters.harvest_all(w.out / "c.sqlite")
        self.assertNotIn("codex_sqlite_error", stats)
        self.assertEqual([r.sqlite_reported_total for r in recs if r.session_id == "pruned"], [77])
        self.assertGreater(stats["opencode_sessions"], 0)
        (conv,) = [r for r in recs if r.session_id == "conv"]
        self.assertEqual((conv.model, conv.cwd), ("gemini-2.5-pro", str(w.repos[1])))
        self.assertEqual({f: sorted(p.name for p in f.iterdir()) for f in folders}, before)

    def test_compressed_codex_logs_without_a_reader_are_counted_on_both_screens(self):
        """The container has the zstd program; a machine without it and before Python 3.14 has no reader."""
        w = World(self)
        for n in range(2):
            (w.codex / f"rollout-{n}.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd made up")
        real = cli.build_command
        with mock.patch.object(harvesters, "_zstd_backend", return_value=None), \
                mock.patch.object(cli, "DEFAULT_OUT_DIR", w.out), \
                mock.patch.object(cli, "build_command", lambda *a, **k: real(None, None, w.out)):
            for argv in ([], ["build"]):
                said = io.StringIO()
                with contextlib.redirect_stdout(said):
                    self.assertEqual(cli.main(argv), 0)
                self.assertIn("2 compressed Codex logs (.jsonl.zst) were not read", said.getvalue(), argv)

    def test_an_unreadable_codex_database_is_named_on_the_build_screen(self):
        w = World(self)
        (w.home / ".codex" / "state_5.sqlite").write_bytes(b"not a database" * 100)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        self.assertIn("could not read the Codex thread database", said.getvalue())


if __name__ == "__main__":
    unittest.main()
