"""TB-1: an incremental build gives the same answer as `build --full` on a copy of the same store.

Everything here is made up. "Same" is the whole IR and HTML text, `last_build.json` and every table row in order;
only the counters that say how the build was done (`cache_hits` / `cache_misses`) and the internal `idx` differ."""
from __future__ import annotations

import datetime as real_dt
import gc
import json
import os
from pathlib import Path
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import types
import unittest
from unittest import mock

from tokenblame import cli, gitmemo, harvesters, joiner, store, survival
from tokenblame.harvesters import IncrementalCache, harvest_all, harvest_cache_path

T0 = 1_790_000_000.0


def _clock(epoch: float):
    class Fixed(real_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return real_dt.datetime.fromtimestamp(epoch, tz)
    return types.SimpleNamespace(datetime=Fixed, timezone=real_dt.timezone, timedelta=real_dt.timedelta,
                                 date=real_dt.date)


def _iso(epoch: float) -> str:
    return real_dt.datetime.fromtimestamp(epoch, real_dt.timezone.utc).isoformat().replace("+00:00", "Z")


class World:
    """A home directory with Claude and Codex transcripts and Git repositories."""

    def __init__(self, case: unittest.TestCase, seed: int = 1):
        td = tempfile.TemporaryDirectory()
        case.addCleanup(td.cleanup)
        self.rng = random.Random(seed)
        self.home = Path(td.name).resolve() / "home"
        self.claude = self.home / ".claude" / "projects" / "p"
        self.codex = self.home / ".codex" / "sessions" / "2026"
        self.out = self.home / "out"
        for d in (self.claude, self.codex, self.home / "projects", self.out):
            d.mkdir(parents=True)
        self.now = T0
        self.n = 0
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENBLAME_", "GIT_", "XDG_"))}
        env.update(HOME=str(self.home), USERPROFILE=str(self.home), TOKENBLAME_TZ="UTC", TOKENBLAME_AUTHOR_ALLOW="none")
        for p in (mock.patch.dict(os.environ, env, clear=True), mock.patch.object(harvesters, "CURSOR_MIN_BYTES", 0),
                  mock.patch.object(joiner, "TEMP_PATH_PREFIXES", ("/nonexistent",))):
            p.start()
            case.addCleanup(p.stop)
        self.repos = [self.new_repo("alpha"), self.new_repo("beta")]

    def git(self, repo: Path, *args: str, at: float = 0.0) -> str:
        stamp = f"{int(at or self.now)} +0000"
        env = {**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp, "GIT_AUTHOR_NAME": "u",
               "GIT_AUTHOR_EMAIL": "u@example.org", "GIT_COMMITTER_NAME": "u", "GIT_COMMITTER_EMAIL": "u@example.org"}
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def new_repo(self, name: str) -> Path:
        repo = self.home / "projects" / name
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        self.commit(repo)
        return repo

    def commit(self, repo: Path, amend: bool = False) -> str:
        self.n += 1
        f = repo / f"f{self.rng.randrange(3)}.py"
        old = f.read_text().splitlines() if f.exists() else []
        new = [ln for ln in old if self.rng.random() > .2] + [f"value_{self.n}_{i} = {i}" for i in range(4)]
        f.write_text("\n".join(new) + "\n")
        self.git(repo, "add", ".")
        self.git(repo, "commit", "-q", *(["--amend"] if amend else []), "-m", f"change {self.n}")
        return self.git(repo, "rev-parse", "HEAD")

    def claude_lines(self, sid: str, repo: Path) -> str:
        self.n += 1
        tid, ts = f"t{self.n}", _iso(self.now)
        oid = self.git(repo, "rev-parse", "HEAD")
        base = {"sessionId": sid, "cwd": str(repo), "gitBranch": "main", "timestamp": ts}
        call = {**base, "requestId": f"r{self.n}", "uuid": f"u{self.n}", "message": {
            "model": "claude-opus-5-5", "usage": {"input_tokens": 10 + self.n, "output_tokens": 7,
                                                  "cache_creation_input_tokens": 3, "cache_read_input_tokens": 5},
            "content": [{"type": "tool_use", "id": tid, "name": "Bash",
                         "input": {"command": f"git -C {repo} commit -m 'change'"}}]}}
        text = f"[main {oid[:7]}] change\n 1 file changed"
        result = {**base, "toolUseResult": {"stdout": text, "stderr": "", "interrupted": False}, "message": {
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}}
        return json.dumps(call) + "\n" + json.dumps(result) + "\n"

    def codex_lines(self, sid: str, repo: Path, first: bool) -> str:
        self.n += 1
        ts, cid = _iso(self.now), f"c{self.n}"
        rows = [{"type": "session_meta", "payload": {"id": sid, "cwd": str(repo)}},
                {"type": "turn_context", "payload": {"model": self.rng.choice(("gpt-5.5", "gpt-6-astra")),
                                                     "cwd": str(repo)}}] if first else []
        total = {"input_tokens": 100 * self.n, "cached_input_tokens": 10 * self.n, "output_tokens": 5 * self.n,
                 "reasoning_output_tokens": self.n, "total_tokens": 105 * self.n}
        last = {"input_tokens": 100, "cached_input_tokens": 10, "output_tokens": 5, "reasoning_output_tokens": 1,
                "total_tokens": 105}
        rows += [
            {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": cid,
             "arguments": json.dumps({"cmd": "git commit -m change", "workdir": str(repo)})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": cid,
             "output": f"[main {self.git(repo, 'rev-parse', 'HEAD')[:7]}] change\nProcess exited with code 0"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": total,
                                                                              "last_token_usage": last}}}]
        # sometimes the turn's token_count comes only with the next append
        if not first and self.rng.random() < .3:
            rows.pop()
        return "".join(json.dumps({"timestamp": ts, **r}) + "\n" for r in rows)

    def files(self) -> list[Path]:
        return sorted(self.claude.glob("*.jsonl")) + sorted(self.codex.glob("*.jsonl"))

    def text_for(self, f: Path, first: bool = False) -> str:
        repo = self.rng.choice(self.repos)
        return (self.claude_lines(f.stem, repo) if f.parent == self.claude else self.codex_lines(f.stem, repo, first))

    def new_session(self) -> Path:
        self.n += 1
        f = self.rng.choice((self.claude, self.codex)) / f"s{self.rng.randrange(10**6)}-{self.n}.jsonl"
        f.write_text(self.text_for(f, True))
        return f

    def append(self, f: Path, text: str) -> None:
        with f.open("a") as h:
            h.write(text)

    def build(self, out: Path, full: bool = False) -> dict:
        with mock.patch.object(joiner, "dt", _clock(self.now)):
            return cli.build_command(None, None, out, None, None, full=full)

    def outputs(self, out: Path) -> dict:
        got = {n: re.sub(r'"cache_(hits|misses)":\d+', "", (out / n).read_text(encoding="utf-8"))
               for n in ("observatory-ir.json", "observatory.html", "last_build.json")}
        conn = sqlite3.connect(out / "observatory.sqlite")
        try:
            for t in ("meta_kv", "sessions_fact", "commits_fact", "outcomes_fact", "model_mapping"):
                cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})") if r[1] != "idx"]
                order = "idx" if t == "sessions_fact" else "1"
                got[t] = conn.execute(f"SELECT {', '.join(cols)} FROM {t} ORDER BY {order}").fetchall()
        finally:
            conn.close()
        return got

    def check(self, case: unittest.TestCase, why: str = "") -> dict:
        """Build incrementally here and fully in a copy of the store as it was; both must say the same."""
        twin = self.home / "twin"
        shutil.rmtree(twin, ignore_errors=True)
        shutil.copytree(self.out, twin)
        self.build(self.out)
        self.build(twin, full=True)
        a, b = self.outputs(self.out), self.outputs(twin)
        for name in a:
            case.assertEqual(a[name], b[name], f"{name} after {why}")
        return a


def _spy_resumes():
    """Counts how often a cursor really continued instead of starting over."""
    seen = []
    init = harvesters.JsonlCursor.__init__

    def wrapped(self, path, saved=None):
        init(self, path, saved)
        seen.append(self.state is not None)
    return seen, mock.patch.object(harvesters.JsonlCursor, "__init__", wrapped)


class RandomChanges(unittest.TestCase):
    SEED = 11

    def test_random_sequences(self):
        w = World(self, self.SEED)
        for _ in range(4):
            w.new_session()
        w.check(self, "first build")
        torn: dict[Path, str] = {}
        ops = ["append"] * 4 + ["half", "truncate", "replace", "same_size", "delete", "rename", "session", "commit",
                                "commit", "amend", "branch", "later", "killed", "gc"]
        w.rng.shuffle(ops)
        seen, spy = _spy_resumes()
        with spy:
            for op in ops:
                w.now += 600
                f = w.rng.choice(w.files())
                repo = w.rng.choice(w.repos)
                if f in torn and op in ("append", "half"):
                    w.append(f, torn.pop(f))
                if op == "append":
                    w.append(f, w.text_for(f))
                elif op == "half":
                    text = w.text_for(f)
                    cut = w.rng.randrange(1, len(text) - 1)
                    w.append(f, text[:cut])
                    torn[f] = text[cut:]
                elif op == "truncate":
                    os.truncate(f, f.stat().st_size // 2)
                elif op == "replace":
                    tmp = f.with_suffix(".tmp")
                    tmp.write_text(f.read_text() + w.text_for(f))
                    os.replace(tmp, f)
                elif op == "same_size":
                    st = f.stat()
                    f.write_text(f.read_text().replace('"output_tokens": 7', '"output_tokens": 8')
                                 .replace('"output_tokens": 5,', '"output_tokens": 6,'))
                    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
                elif op == "delete":
                    f.unlink()
                elif op == "rename":
                    f.rename(f.with_name("moved-" + f.name))
                elif op == "session":
                    w.new_session()
                elif op in ("commit", "amend"):
                    w.commit(repo, amend=op == "amend")
                elif op == "branch":
                    w.git(repo, "checkout", "-q", "-B", f"b{w.n}", "HEAD~0")
                    w.commit(repo)
                    w.git(repo, "checkout", "-q", "main")
                elif op == "later":
                    w.now += w.rng.choice((10, 31, 45)) * 86400
                elif op == "gc":
                    w.git(repo, "gc", "-q")
                elif op == "killed":
                    w.append(f, w.text_for(f))
                    with mock.patch.object(IncrementalCache, "put_cursor", side_effect=KeyboardInterrupt):
                        with self.assertRaises(KeyboardInterrupt):
                            w.build(w.out)
                    gc.collect()  # a killed process drops its connection; here the frame has to go first
                w.check(self, op)
        self.assertIn(True, seen, "no build continued from a stored offset: the test would prove nothing")


class RandomChanges2(RandomChanges):
    SEED = 12


class RandomChanges3(RandomChanges):
    SEED = 13


class Fallbacks(unittest.TestCase):
    """One changed transcript, and whether the cursor may continue."""

    def setUp(self):
        self.w = World(self)
        self.f = self.w.claude / "s.jsonl"
        self.f.write_text(self.w.claude_lines("s", self.w.repos[0]) * 1 + self.w.claude_lines("s", self.w.repos[0]))
        self.w.build(self.w.out)

    def after(self, resumed: bool) -> None:
        seen, spy = _spy_resumes()
        with spy:
            harvest_all(harvest_cache_path(self._copy()))
        self.assertEqual(seen, [resumed])
        self.w.check(self)

    def _copy(self) -> Path:
        out = self.w.home / "probe"
        shutil.rmtree(out, ignore_errors=True)
        shutil.copytree(self.w.out, out)
        return out

    def test_grown_file_continues(self):
        self.w.append(self.f, self.w.claude_lines("s", self.w.repos[1]))
        self.after(True)

    def test_shrunk_file_is_read_whole(self):
        os.truncate(self.f, self.f.read_bytes().index(b"\n") + 1)
        self.after(False)

    def test_replaced_file_is_read_whole(self):
        tmp = self.f.with_suffix(".tmp")
        tmp.write_text(self.f.read_text() + self.w.claude_lines("s", self.w.repos[1]))
        os.replace(tmp, self.f)
        self.after(False)

    def test_rewrite_in_the_middle_of_a_grown_file_is_seen(self):
        text = self.f.read_text().replace('"output_tokens": 7', '"output_tokens": 9', 1)
        with self.f.open("r+") as h:  # same inode
            h.write(text + self.w.claude_lines("s", self.w.repos[1]))
        self.after(False)

    def test_same_size_rewrite_with_the_old_mtime_is_seen(self):
        st = self.f.stat()
        text = self.f.read_text().replace('"output_tokens": 7', '"output_tokens": 9', 1)
        with self.f.open("r+") as h:
            h.write(text)
        os.utime(self.f, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual((self.f.stat().st_size, self.f.stat().st_mtime_ns), (st.st_size, st.st_mtime_ns))
        self.after(False)

    def test_half_a_line_is_read_again_when_it_is_finished(self):
        text = self.w.claude_lines("s", self.w.repos[1])
        self.w.append(self.f, text[:200])
        self.w.check(self, "half a line")
        self.w.append(self.f, text[200:])
        self.after(True)

    def test_half_a_line_with_a_commit_leaves_no_trace_once_finished(self):
        text = self.w.claude_lines("s", self.w.repos[0])
        call, result = text.splitlines(keepends=True)
        cut = result.index("] change") + 9
        self.w.append(self.f, call + result[:cut])
        self.w.build(self.w.out)
        self.w.append(self.f, result[cut:])
        self.w.check(self, "the half line named a commit")

    def test_other_parser_version_reads_whole(self):
        self.w.append(self.f, self.w.claude_lines("s", self.w.repos[1]))
        with mock.patch.object(harvesters, "CURSOR_REVISION", "other"):
            self.after(False)

    def test_append_during_the_read_is_not_marked_as_read(self):
        parse = harvesters.parse_claude_jsonl
        late = self.w.claude_lines("s", self.w.repos[1])

        def parse_then_grow(p, **kw):
            recs = parse(p, **kw)
            self.w.append(p, late)
            return recs
        self.w.append(self.f, self.w.claude_lines("s", self.w.repos[1]))
        for min_bytes in (0, 1 << 30):  # with and without a cursor
            with mock.patch.object(harvesters, "CURSOR_MIN_BYTES", min_bytes):
                with mock.patch.object(harvesters, "parse_claude_jsonl", parse_then_grow):
                    self.w.build(self.w.out)
                self.w.check(self, "append during the read")
                self.w.append(self.f, self.w.claude_lines("s", self.w.repos[1]))
            late = self.w.claude_lines("s", self.w.repos[1])

    def test_state_goes_away_with_the_transcript_and_with_age(self):
        def rows():
            conn = sqlite3.connect(harvest_cache_path(self.w.out))
            self.addCleanup(conn.close)
            return conn.execute("SELECT COUNT(*) FROM file_cursor").fetchone()[0]
        self.assertEqual(rows(), 1)
        with mock.patch.object(harvesters.time, "time", return_value=self.f.stat().st_mtime + 3 * 86400):
            self.w.build(self.w.out)
        self.assertEqual(rows(), 0)
        self.w.append(self.f, self.w.claude_lines("s", self.w.repos[1]))
        self.w.build(self.w.out)
        self.assertEqual(rows(), 1)
        self.f.unlink()
        self.w.build(self.w.out)
        self.assertEqual(rows(), 0)

    def test_full_keeps_the_archive_of_a_deleted_transcript(self):
        self.f.unlink()
        res = self.w.build(self.w.out, full=True)
        self.assertEqual(res["harvest_stats"]["retained_purged_files"], 1)


class GitAnswers(unittest.TestCase):
    def test_a_commit_that_matures_later_the_same_day_is_counted(self):
        w = World(self)
        w.new_session()
        w.now = T0 - T0 % 86400 + 30 * 86400 + 3600
        w.commit(w.repos[0])
        f = w.claude / "m.jsonl"
        f.write_text(w.claude_lines("m", w.repos[0]))
        w.now += 60 * 86400 - 1800
        before = json.loads(w.check(self, "half an hour before")["observatory-ir.json"].replace("{,,", "{"))
        w.now += 3600
        after = json.loads(w.check(self, "half an hour after")["observatory-ir.json"].replace("{,,", "{"))
        n = [x["totals"]["durability"]["cohorts"]["t60d"]["matured_commits"] for x in (before, after)]
        self.assertEqual(n[1], n[0] + 1)

    def test_surviving_lines_follow_head_and_only_touched_commits_are_asked(self):
        w = World(self)
        repo = w.repos[0]
        oids = []
        for name in ("one.py", "two.py"):
            w.now += 60
            (repo / name).write_text("".join(f"{name[:3]}_{i} = {i}\n" for i in range(6)))
            w.git(repo, "add", ".")
            w.git(repo, "commit", "-q", "-m", name)
            oids.append(w.git(repo, "rev-parse", "HEAD"))
            with (w.claude / "s.jsonl").open("a") as h:
                h.write(w.claude_lines("s", repo))

        def lines():
            ir = json.loads(w.check(self)["observatory-ir.json"].replace("{,,", "{"))
            c = {c["oid"]: c.get("surviving_lines") for d in ir["feed"] for c in d["commit_list"]}
            return [c[o] for o in oids]
        self.assertEqual(lines(), [6, 6])
        w.now += 60
        (repo / "one.py").write_text("one_0 = 0\n")
        w.git(repo, "commit", "-qam", "shorter")
        asked = []
        observe = joiner._observe_commit
        with mock.patch.object(joiner, "_observe_commit", lambda *a: asked.append(a[1]) or observe(*a)):
            w.build(w.out)
        self.assertIn(oids[0], asked)
        self.assertNotIn(oids[1], asked)
        self.assertEqual(lines(), [1, 6])
        w.git(repo, "checkout", "-q", "--orphan", "fresh")
        w.git(repo, "commit", "-qm", "unrelated history")
        self.assertEqual(lines(), [None, None])

    def test_a_timeout_is_not_remembered_as_an_answer_at_once(self):
        w = World(self)
        f = w.claude / "s.jsonl"
        f.write_text(w.claude_lines("s", w.repos[0]))
        run = joiner._git_run

        def slow(cmd, **kw):
            if "show" in cmd or "-p" in cmd:
                raise subprocess.TimeoutExpired(cmd, 1, output=b"COMMIT:" + w.git(w.repos[0], "rev-parse", "HEAD").encode())
            return run(cmd, **kw)
        with mock.patch.object(joiner, "_git_run", slow):
            w.build(w.out)
        w.check(self, "one timeout")  # asked again, and answered
        ir = json.loads((w.out / "observatory-ir.json").read_text())
        self.assertTrue(any(c.get("surviving_lines") is not None and c.get("diff_bytes")
                            for d in ir["feed"] for c in d["commit_list"]))

    def test_a_commit_that_timed_out_beside_others_is_asked_again_alone(self):
        w = World(self)
        for _ in range(4):
            w.now += 60
            w.commit(w.repos[0])
            with (w.claude / "s.jsonl").open("a") as h:
                h.write(w.claude_lines("s", w.repos[0]))
        run, busy, lock = joiner._git_run, set(), threading.Lock()

        def crowded(cmd, **kw):
            if "show" in cmd:
                with lock:
                    first = cmd[-2] not in busy
                    busy.add(cmd[-2])
                if first:
                    raise subprocess.TimeoutExpired(cmd, 1)
            return run(cmd, **kw)
        with mock.patch.object(joiner, "_git_run", crowded):
            w.build(w.out)
        self.assertEqual(len(busy), 4)
        ir = json.loads((w.out / "observatory-ir.json").read_text())
        rows = {c["oid"]: c for d in ir["feed"] for c in d["commit_list"]}
        self.assertTrue(all(rows[o]["surviving_lines"] is not None for o in busy))

    def test_two_timeouts_stop_the_asking_until_full(self):
        w = World(self)
        f = w.claude / "s.jsonl"
        f.write_text(w.claude_lines("s", w.repos[0]))
        asked = []

        def slow(cmd, **kw):
            if "show" in cmd or "-p" in cmd:
                asked.append(1)
                raise subprocess.TimeoutExpired(cmd, 1, output=b"COMMIT:" + w.git(w.repos[0], "rev-parse", "HEAD").encode())
            return run(cmd, **kw)
        run = joiner._git_run
        with mock.patch.object(joiner, "_git_run", slow):
            counts = []
            for full in (False, False, False, True):
                asked.clear()
                w.build(w.out, full=full)
                counts.append(len(asked))
        self.assertEqual(counts, [2, 2, 0, 2])

    def test_unchanged_repositories_start_one_git_process(self):
        w = World(self)
        for _ in range(3):
            w.new_session()
        w.build(w.out)
        calls = []
        run = subprocess.run
        with mock.patch.object(subprocess, "run", lambda cmd, *a, **k: calls.append(cmd) or run(cmd, *a, **k)):
            w.build(w.out)
        self.assertEqual([c[-1] for c in calls], ["--version"])

    def test_answers_survive_a_new_branch_entry_but_not_a_diff_setting(self):
        w = World(self)
        repo = w.repos[0]
        before = gitmemo.repo_config_state(str(repo), "x")
        w.git(repo, "config", "branch.main.remote", "origin")
        self.assertEqual(gitmemo.repo_config_state(str(repo), "x"), before)
        w.git(repo, "config", "diff.context", "9")
        self.assertNotEqual(gitmemo.repo_config_state(str(repo), "x"), before)

    def test_answers_for_an_old_head_or_setting_do_not_pile_up(self):
        w = World(self)
        f = w.claude / "s.jsonl"
        f.write_text(w.claude_lines("s", w.repos[0]))
        w.now += 100 * 86400  # old enough for every horizon
        sizes = []
        for i in range(3):
            w.commit(w.repos[0])
            w.git(w.repos[0], "config", "diff.context", str(i + 4))
            w.build(w.out)
            conn = sqlite3.connect(harvest_cache_path(w.out))
            sizes.append(dict(conn.execute("SELECT substr(kind, 1, instr(kind, ':')), COUNT(DISTINCT kind) FROM git_memo "
                                           "WHERE repo = ? AND instr(kind, ':') GROUP BY 1", (str(w.repos[0]),))))
            conn.close()
        self.assertTrue(sizes[0])
        self.assertEqual({n for s in sizes for n in s.values()}, {1})

    def test_touches_counts_a_path_below_a_changed_or_former_file(self):
        self.assertTrue(gitmemo.touches({"a/b.py"}, ["a/b.py"]))
        self.assertTrue(gitmemo.touches({"a/b.py"}, ["a"]))
        self.assertFalse(gitmemo.touches({"ab/c.py", "a.py"}, ["a", "b"]))


class StoreRows(unittest.TestCase):
    def test_rows_keep_their_order_and_only_changed_rows_are_written(self):
        rng = random.Random(5)
        old: list[tuple[int, bytes]] = []
        cur = [bytes([i]) for i in range(40)]
        for _ in range(60):
            for _ in range(rng.randrange(4)):
                k = rng.randrange(3)
                if k == 0 and cur:
                    cur.pop(rng.randrange(len(cur)))
                elif k == 1:
                    cur.insert(rng.randrange(len(cur) + 1), bytes([rng.randrange(256)]))
                elif cur:
                    cur.insert(rng.randrange(len(cur)), cur.pop(rng.randrange(len(cur))))
            placed = store._place_rows(old, cur)
            self.assertIsNotNone(placed)
            idx = [i for i, _same in placed]
            self.assertEqual(idx, sorted(set(idx)))
            had = dict(old)
            for (i, same), d in zip(placed, cur):
                if same:
                    self.assertEqual(had[i], d)
            old = list(zip(idx, cur))
        self.assertTrue(all(same for _i, same in store._place_rows(old, cur)))
        self.assertIsNone(store._place_rows([(1, b"a"), (2, b"b")], [b"a", b"x", b"b"]))


if __name__ == "__main__":
    unittest.main()
