"""Odd files, names, settings and copies: a build ends, says what it could not read, and counts nothing twice.

The rows R01 to R21 of a test of version 3.1.1 on another machine, each beside a good log with 100 output tokens. What one
odd value in a field does is in test_robust_fields.py. Everything is made up."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import unittest
from unittest import mock
import zoneinfo

from test_robust_fields import AGENTS, MS, TS, OddCase, insert, outputs, put
from tokenblame import cli, fsutil, gitmemo, harvesters, items, ledger, log_format, provenance, quota, redact, schema, store, survival
from tokenblame.schema import SessionRecord, TokenBuckets
from tokenblame.survival import measure_30d_line_survival

IN_FILES = ("Claude", "Codex", "Gemini", "Antigravity", "Copilot", "Qwen", "QwenChat", "Cline", "ClineTasks")
IN_DATABASES = ("Kilo", "OpenCode", "CopilotDatabase", "Goose")
LOG_NAMES = ("*.jsonl", "ui_messages.json", "*.messages.json", "session-*.json", "*.db")


def logs(home: Path) -> list[Path]:
    return sorted({p for n in LOG_NAMES for p in home.rglob(n) if not p.is_relative_to(home / "out")})


class RowCase(OddCase):
    def setUp(self):
        super().setUp()
        self.claude = AGENTS["Claude"]
        self.projects = self.home / ".claude/projects/p"

    def write(self, agent="Claude", **outs: int) -> dict[str, dict]:
        docs = {name: AGENTS[agent].document(name, out) for name, out in outs.items()}
        AGENTS[agent].write(self.home, docs)
        return docs

    def git(self, repo: Path, *args: str, **kw) -> str:
        repo.mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, **{f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER") for k, v in (
            ("NAME", "u"), ("EMAIL", "u@example.org"))}}
        return subprocess.run(["git", "-c", "commit.gpgsign=false", "-C", str(repo), *args], env=env, check=True,
                              capture_output=True, **kw).stdout.decode("utf-8", "replace").strip()

    def run_cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main([*args, "--out-dir", str(self.home / "out")])
        return rc, out.getvalue(), err.getvalue()

    @contextlib.contextmanager
    def seconds(self, n: int):
        """A build that never ends is an error of this test, not of whoever waits for it."""
        def stop(*_):
            raise AssertionError(f"not finished after {n} s")
        old = signal.signal(signal.SIGALRM, stop)
        signal.alarm(n)
        try:
            yield
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, old)

    def counted(self, *args: str) -> tuple[int, int]:
        """(output tokens, records named by warnings) of a build."""
        records, warnings, _ = self.build(*args)
        return sum(k * n for k, n in outputs(records).items()), sum(w["records"] for w in warnings)


class TestOneField(RowCase):
    """R01 to R05, R14, R15: the field, its value and what the warning calls it. All fields are in the other file."""

    def test_rows(self):
        rows = {
            "R01": ("Claude", "a.message.model", 5, "message.model", log_format.ODD),
            "R02": ("Claude", "a.requestId", ["x"], "requestId", log_format.ODD),
            "R03": ("Claude", "a.cwd", 5, "cwd", log_format.ODD),
            "R04": ("Claude", "a.message.usage.input_tokens", 2**53, "input_tokens", log_format.TOO_LARGE),
            "R05": ("Claude", "a.sessionId", "s\ud83d", "sessionId", log_format.ODD),
            "R14": ("Claude", "a.timestamp", "not-a-date", "timestamp", None),
            "R15": ("Codex", "c.payload.info.last_token_usage.cached_input_tokens", -500, "cached_input_tokens",
                    log_format.NEGATIVE)}
        from test_robust_fields import with_value
        for i, (row, (agent, path, value, field, problem)) in enumerate(rows.items()):
            with self.subTest(row=row):
                home = self.home / row
                AGENTS["Claude"].write(home, {"good": self.claude.document("good", 100)})
                AGENTS[agent].write(home, {"odd": with_value(AGENTS[agent].document("odd", 7), path, value)})
                shutil.rmtree(self.home / "out", ignore_errors=True)
                with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                    records, warnings, text = self.build()
                    if problem is None:
                        self.assertEqual(outputs(records), {100: 1, 7: 1})
                        self.assertEqual(warnings, [])
                        self.assertIn("WARNING records without a readable time: 1", text)
                    else:
                        self.assertEqual(outputs(records), {100: 1})
                        self.assertEqual([(w["field"], w["problem"], w["records"]) for w in warnings], [(field, problem, 1)])
                    self.assertEqual(text.count("WARNING"), 1)
                    self.assertNotIn("CacheRead -", text)
                    with contextlib.redirect_stdout(io.StringIO()):
                        rc = cli.main(["export-ledger", "--out-dir", str(home / "o"), "--output", str(home / "l")])
                    self.assertEqual(rc, 0)


class TestNesting(RowCase):
    def test_deep_lines(self):  # R06
        for depth, readable in ((100, True), (900, False), (5_000, False), (100_000, False)):
            for closed in (True, False):
                with self.subTest(depth=depth, closed=closed):
                    shutil.rmtree(self.projects, ignore_errors=True)
                    doc = self.claude.document("odd", 7)
                    line = json.dumps(doc["a"])[:-1] + ', "deep": ' + "[" * depth + "]" * depth * closed + "}"
                    self.write(good=100, second=9)
                    p = self.projects / "second.jsonl"
                    p.write_text(line + "\n" + p.read_text())
                    tokens, named = self.counted()
                    self.assertEqual(tokens, 109 + 7 * (readable and closed))
                    self.assertEqual(named, int(not (readable and closed)))

    def test_a_damaged_line_between_two_good_ones(self):
        for agent in ("Claude", "Codex", "Antigravity", "Copilot", "Qwen", "QwenChat"):
            with self.subTest(agent=agent):
                shutil.rmtree(self.home)
                self.home.mkdir()
                self.write(good=100)
                self.write(agent, odd=7)
                (p,) = {*logs(self.home)} - {self.projects / "good.jsonl"}
                lines = p.read_text().splitlines(keepends=True)
                at = next(i for i, x in enumerate(lines) if '"usage' in x or "utput" in x)
                cut = lines[at][:-20]
                p.write_text("".join([*lines, cut, "\n\n", *lines[:1]]))
                self.assertEqual(self.counted()[1], 1, "a line that has its end")
                p.write_text("".join([*lines, cut]))
                self.assertEqual(self.counted(), (107, 0), "perhaps still being written")

    def test_number_with_thousands_of_digits(self):
        self.write(good=100, odd=7)
        p = self.projects / "odd.jsonl"
        p.write_text(p.read_text().replace('"input_tokens": 10', '"input_tokens": 1' + "0" * 5000))
        self.assertEqual(self.counted(), (100, 1))


    def test_half_an_emoji_in_any_text(self):
        got = log_format.loads(r'{"a\ud83d": ["b\uDE00", "\ud83d\ude00", 1]}')
        self.assertEqual(got, {"a\ufffe": ["b\ufffe", "\U0001f600", 1]})
        json.dumps(got, ensure_ascii=False).encode("utf-8")


class TestOddFiles(RowCase):
    def test_gemini_file_without_messages(self):  # R07
        self.write(good=100)
        for i, text in enumerate(('{"messages": null}', '{"messages": 5}', '{"messages": [5, null]}', "[]", "null", '{"messa')):
            (self.home / ".gemini/tmp/x/chats").mkdir(parents=True, exist_ok=True)
            (self.home / f".gemini/tmp/x/chats/session-{i}.json").write_text(text)
        self.assertEqual(self.counted(), (100, 7), "one for each file, two for the third")

    def test_an_entry_that_is_no_message(self):
        self.write(good=100)
        for agent, field in (("Gemini", "messages"), ("Cline", "messages"), ("ClineTasks", None)):
            self.write(agent, odd=7)
            (p,) = {*logs(self.home)} - {self.projects / "good.jsonl"}
            doc = json.loads(p.read_text())
            (doc[field] if field else doc).extend([5, None])
            p.write_text(json.dumps(doc))
            with self.subTest(agent=agent):
                shutil.rmtree(self.home / "out", ignore_errors=True)
                self.assertEqual(self.counted(), (107, 2))
            p.unlink()

    def test_names_that_are_not_utf8(self):  # R08, R09
        self.write(good=100)
        try:
            os.rename(self.projects / "good.jsonl", os.fsencode(self.projects) + b"/od\xffd.jsonl")
            os.makedirs(os.fsencode(self.home) + b"/projects/od\xffd")
        except (OSError, UnicodeError) as exc:  # macOS, Windows
            self.skipTest(f"this system refuses such names: {exc}")
        repo = Path(os.fsdecode(os.fsencode(self.home) + b"/projects/od\xffd"))
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "x")
        for _ in range(2):
            self.assertEqual(self.counted(), (100, 0))

    def test_a_build_with_such_names(self):
        """From the record to every file, page and printed line: a build, the shared files and an export."""
        name, real = "od\udcffd", harvesters.harvest_all
        self.write(good=100)

        def harvest(*args, **kwargs):
            records, stats = real(*args, **kwargs)
            for r in records:
                r.session_id = r.git_branch = r.parent_session_id = name
                r.cwd = r.canonical_repo_root = f"/work/{name}"
                r.repo_name, r.tool_path_counts = name, {f"/work/{name}/a.py": 2}
            return records, stats
        with mock.patch.object(cli, "harvest_all", harvest), mock.patch.object(harvesters, "harvest_all", harvest):
            records, _, _ = self.build()
            self.assertEqual((records[0].session_id, outputs(records)), (name, {100: 1}))
            for args in (("export-ledger",), ("summary", "--days", "3000"), ("bloat", "--days", "3000")):
                rc, out, err = self.run_cli(*args)
                self.assertEqual(rc, 0, err)
                out.encode("utf-8")
        for file in ("shareable-ir.json", "shareable-observatory.html"):
            self.assertNotIn("udcffd", (self.home / "out" / file).read_text(encoding="utf-8"))

    def test_a_commit_receipt_with_such_a_name(self):
        repo, spool = self.home / "projects/app", self.home / "spool.jsonl"
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "x")
        got = provenance.record_hook_invocation(json.dumps(
            {"session_id": "s\udcff", "cwd": str(repo), "tool_name": "Bash", "tool_input": {"command": "git commit -m x"},
             "tool_response": {"stdout": f"[main {self.git(repo, 'rev-parse', '--short', 'HEAD')}] x"}}), "claude", spool_path=spool)
        self.assertEqual((len(got), json.loads(spool.read_text(encoding="utf-8"))["session_id"]), (1, "s\udcff"))

    def test_what_such_names_reach(self):
        """The same names where the system refuses them: every place that stores or writes one."""
        name = "od\udcffd"
        self.assertEqual(fsutil.utf8(name), "od\\udcffd")
        self.assertEqual(fsutil.printable(f"{name}\x1b[31m\r\n\tü"), "od\\udcffd[31m\n\tü")
        cache = harvesters.IncrementalCache(self.home / "c.sqlite")
        self.addCleanup(cache.close)
        rec = SessionRecord(session_id=name, provider="claude", model="claude-opus-5-5", day="2026-12-10", timestamp=TS,
                            status="MEASURED", bucket_fidelity="4_bucket", cwd=f"/{name}", repo_name=name,
                            canonical_repo_root=f"/{name}", buckets=TokenBuckets(visible_output=1))
        st = os.stat(self.home)
        cache.put(Path(f"/x/{name}.jsonl"), "claude", [rec], st=st)
        self.assertEqual(len(cache.get_if_fresh(Path(f"/x/{name}.jsonl"), st=st)), 1)
        cache.put_repo_commits(f"/{name}", "1", [])
        cache.commit()
        memo = gitmemo.GitMemo(self.home / "c.sqlite")
        memo.put(f"/{name}", memo.kind(f"/{name}", "k", "1"), "a", [1])
        memo.flush()
        self.assertEqual((memo.get(f"/{name}", "k:1", "a"), memo.all(f"/{name}", "k:1")), ([1], {"a": [1]}))
        memo.close()
        store.write_observatory_store(self.home / "o.sqlite", {"totals": {}}, [rec], [
            {"oid": "a" * 40, "subject": name, "repos": [name], "lanes": []}], [])

    def test_commit_subject_that_is_not_utf8(self):
        repo = self.home / "projects/app"
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "-q", "--allow-empty", "-F", "-", input=b"caf\xe9 \x1b[31mred\x07\n")
        self.write(good=100)
        self.assertEqual(self.counted(), (100, 0))
        page = (self.home / "out/observatory.html").read_text(encoding="utf-8")
        self.assertNotRegex(page, "[\0-\x08\x0b-\x1f\x7f-\x9f]")

    @unittest.skipUnless(hasattr(os, "mkfifo") and hasattr(signal, "SIGALRM"), "no named pipes here")
    def test_pipes_and_devices(self):  # R12, R13
        for agent in (*IN_FILES, *IN_DATABASES):
            for odd in ("pipe", "device"):
                with self.subTest(agent=agent, odd=odd):
                    shutil.rmtree(self.home)
                    self.home.mkdir()
                    self.write(agent, odd=7)
                    (p,) = logs(self.home)
                    p.unlink()
                    os.mkfifo(p) if odd == "pipe" else p.symlink_to("/dev/zero")
                    self.write(good=100)
                    with self.seconds(20):
                        self.assertEqual(self.counted(), (100, 0 if agent in IN_DATABASES else 1))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no named pipes here")
    def test_a_pipe_is_not_even_opened(self):
        pipe, log = self.home / "pipe", self.home / "log"
        os.mkfifo(pipe)
        log.write_text("x")
        with mock.patch.object(os, "open", side_effect=AssertionError("opened")), self.assertRaises(OSError):
            fsutil.open_log(pipe)
        with mock.patch.object(os, "stat", lambda p: os.lstat(log)), self.assertRaises(OSError):
            fsutil.open_log(pipe)  # a log when it was looked at, a pipe when it was opened

    def test_a_link_to_a_log_elsewhere_is_read(self):
        self.write(good=100)
        shutil.move(self.projects / "good.jsonl", self.home / "elsewhere")
        (self.projects / "good.jsonl").symlink_to(self.home / "elsewhere")
        self.assertEqual(self.counted(), (100, 0))

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "every file can be read here")
    def test_no_read_permission(self):  # R18
        for agent in IN_FILES:
            with self.subTest(agent=agent):
                shutil.rmtree(self.home)
                self.home.mkdir()
                self.write(agent, odd=7)
                (p,) = logs(self.home)
                self.write(good=100)
                p.chmod(0)
                try:
                    self.assertEqual([self.counted(), self.counted()], [(100, 1), (100, 1)], "named in every build")
                    p.chmod(0o600)
                    self.assertEqual(self.counted(), (107, 0))
                finally:
                    p.chmod(0o600)

    def test_a_read_error_that_happened_once_is_not_remembered(self):
        real = fsutil.open_log

        def failing(path):
            if "odd" in str(path) or "usage" in str(path):
                raise OSError(5, "made-up read error")
            return real(path)
        for agent in IN_FILES:
            with self.subTest(agent=agent):
                shutil.rmtree(self.home)
                self.home.mkdir()
                self.write(good=100)
                self.write(agent, odd=7)
                with mock.patch.object(harvesters, "open_log", failing):
                    self.assertEqual(self.counted(), (100, 1))
                self.assertEqual(self.counted(), (107, 0))

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "every file can be read here")
    def test_what_was_read_before_still_counts_when_the_log_is_closed(self):
        self.write(good=100, odd=7)
        self.assertEqual(self.counted(), (107, 0))
        p = self.projects / "odd.jsonl"
        os.utime(p, (1, 1))
        p.chmod(0)
        try:
            self.assertEqual(self.counted(), (107, 1))
        finally:
            p.chmod(0o600)


class TestOddTotalsAndImports(RowCase):
    def test_codex_goes_on_from_the_last_total_it_could_read(self):
        doc = AGENTS["Codex"].document("x", 10)

        def request(day: str, inp, out: int, own: bool) -> dict:
            total = {"input_tokens": inp, "cached_input_tokens": 0, "output_tokens": out}
            return {"timestamp": f"2026-12-{day}T02:00:00Z", "type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": total, **({"last_token_usage": {**total, "input_tokens": 100, "output_tokens": 10}} if own else {})}}}
        put(self.home / "x.jsonl", doc["a"], doc["b"], request("10", 100, 10, True), request("11", -5, 20, True),
            request("12", 300, 30, False))
        got = {r.day: (r.status, r.buckets.uncached_input, r.buckets.visible_output)
               for r in harvesters.parse_codex_rollout(self.home / "x.jsonl")}
        self.assertEqual((got["2026-12-10"], got["2026-12-11"][0]), (("MEASURED", 100, 10), log_format.NOT_READ))
        self.assertEqual(got["2026-12-12"], ("MEASURED", 200, 20))

    def test_a_cline_session_that_may_be_an_import(self):
        self.write(good=100)
        doc = AGENTS["Cline"].document("odd", 7)
        del doc["b"]["origin"]
        doc["a"]["cwd"] = 5
        AGENTS["Cline"].write(self.home, {"odd": doc})
        self.assertEqual(self.counted()[0], 100, "without its manifest nobody knows where the session comes from")


class TestTwice(RowCase):
    def test_a_log_under_two_names(self):  # R16
        for agent in IN_FILES:
            for how in ("link", "hard link"):
                with self.subTest(agent=agent, how=how):
                    shutil.rmtree(self.home)
                    self.home.mkdir()
                    self.write(agent, good=100)
                    (p,) = logs(self.home)
                    # The second name lies where the agent would have put another session.
                    q = Path(str(p).replace("good", "zz-good")) if "good" in str(p) else p.with_name("token-usage-2026-11.jsonl")
                    q.parent.mkdir(parents=True, exist_ok=True)
                    q.symlink_to(p) if how == "link" else os.link(p, q)
                    records, _, _ = self.build()
                    self.assertEqual(outputs(records), {100: 1})

    def test_a_session_folder_under_two_names(self):
        for agent in ("Copilot", "Cline", "ClineTasks", "Antigravity"):
            with self.subTest(agent=agent):
                shutil.rmtree(self.home)
                self.home.mkdir()
                self.write(agent, good=100)
                folder = next(p for p in logs(self.home)[0].parents if p.name == "good")
                folder.with_name("aa-link").symlink_to(folder)
                records, _, _ = self.build()
                self.assertEqual(outputs(records), {100: 1})

    def copy(self) -> None:
        """A second session file with the good request and one of its own."""
        text = (self.projects / "good.jsonl").read_text().replace('"sessionId": "good"', '"sessionId": "copy"')
        self.write(copy=7)
        p = self.projects / "copy.jsonl"
        p.write_text(text + p.read_text())

    def test_a_request_in_two_sessions(self):  # R17
        self.write(good=100)
        self.copy()
        for args in ((), (), ("--full",), ()):
            self.assertEqual(self.counted(*args), (107, 0))

    def test_either_copy_may_be_deleted(self):
        for gone in (["good"], ["copy"], ["good", "copy"], ["copy", "good"]):
            for again in ((), ("--full",)):
                with self.subTest(gone=gone, again=again):
                    shutil.rmtree(self.home)
                    self.home.mkdir()
                    self.write(good=100)
                    self.copy()
                    self.assertEqual(self.counted(), (107, 0))
                    for name in gone:
                        (self.projects / f"{name}.jsonl").unlink()
                        self.assertEqual([self.counted(*again), self.counted()], [(107, 0)] * 2)

    def test_the_copy_is_read_again_only_when_something_changed(self):
        self.write(good=100)
        self.copy()
        with mock.patch.object(harvesters, "parse_claude_jsonl", wraps=harvesters.parse_claude_jsonl) as parse:
            self.assertEqual((self.counted(), parse.call_count), ((107, 0), 3), "each once, and the copy without the request")
            self.assertEqual((self.counted(), parse.call_count), ((107, 0), 3))
            self.write(third=9)
            self.assertEqual((self.counted(), parse.call_count), ((116, 0), 4))

    def test_requests_without_an_id_are_not_the_same_one(self):
        docs = {n: self.claude.document(n, out) for n, out in (("good", 100), ("other", 7))}
        for doc in docs.values():
            del doc["a"]["requestId"], doc["a"]["message"]["id"]
        self.claude.write(self.home, docs)
        self.assertEqual(self.counted(), (107, 0))

    def test_same_request_id_of_different_answers_counts_twice(self):
        self.write(good=100)
        self.copy()
        p = self.projects / "copy.jsonl"
        p.write_text(p.read_text().replace('"id": "msg_good"', '"id": "msg_other"'))
        self.assertEqual(self.counted(), (207, 0))

    def test_a_link_to_a_repository(self):  # R21
        repo = self.home / "projects/app"
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "x")
        links = self.home / "projects/zlink", self.home / "elsewhere"
        for link in links:
            link.symlink_to(repo)
        docs = {n: self.claude.document(n, 10) for n in ("a", "b", "c")}
        for doc, cwd in zip(docs.values(), (repo, *links)):
            doc["a"]["cwd"] = doc["b"]["cwd"] = str(cwd)
        self.claude.write(self.home, docs)
        records, _, text = self.build()
        self.assertEqual({r.canonical_repo_root for r in records}, {str(repo)})
        self.assertIn("(1 repos", text)


class TestGrowingLog(RowCase):
    def test_odd_lines_in_a_log_that_is_read_on(self):
        """A log over 256 KB is read from where the last build stopped: the same answer as one read at once."""
        self.write(good=100)
        p = self.projects / "good.jsonl"
        filler = "".join(json.dumps({"type": "user", "sessionId": "good", "message": {"content": "x" * 900}}) + "\n"
                         for _ in range(400))
        odd = json.dumps({**self.claude.document("good", 7)["a"], "requestId": ["x"]}) + "\n"
        cut = odd[:-30] + "\n"
        live = json.dumps({**self.claude.document("good", 11)["a"], "requestId": "req_live", "uuid": "u-live"}).replace("msg_good", "msg_live")
        p.write_text(p.read_text() + odd + filler + live[:-40])  # the agent is writing its last line
        self.assertEqual(self.counted(), (100, 1))
        with open(p, "a") as f:
            f.write(live[-40:] + "\n" + cut + odd + odd[:-2] + ', "deep": ' + "[" * 100_000 + "\n" + json.dumps(self.claude.document("more", 9)["a"]).replace('"more"', '"good"') + "\n")
        grown = self.counted()
        self.assertEqual(grown, (120, 4))
        shutil.rmtree(self.home / "out")
        self.assertEqual(self.counted(), grown)


@unittest.skipUnless(hasattr(signal, "SIGALRM"), "no alarm here")
class TestSlowShapes(RowCase):
    """50,000 or 100,000 of one kind took 26 s and more when each new one was compared with all before it."""

    def read(self, *rows) -> None:
        put(self.projects / "slow.jsonl", *rows)
        with self.seconds(20):
            (rec,) = harvesters.parse_claude_jsonl(self.projects / "slow.jsonl")
        self.assertEqual(rec.buckets.visible_output, 7 * sum(r["type"] == "assistant" for r in rows))

    def answer(self, i: int, content: list) -> dict:
        d = self.claude.document("slow", 7)["a"]
        return {**d, "requestId": f"req_{i}", "message": {**d["message"], "id": f"msg_{i}", "content": content}}

    def test_results_that_look_like_commits(self):
        self.read(self.answer(0, []), *({"type": "user", "sessionId": "slow", "timestamp": TS, "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": f"[main {i:07x}] x"}]}} for i in range(100_000)))

    def test_tools_in_one_turn(self):
        self.read(self.answer(0, [{"type": "tool_use", "id": f"t{i}", "name": f"Tool{i}", "input": {}} for i in range(100_000)]))

    def test_compaction_marks(self):
        self.read(*(r for i in range(50_000) for r in (
            {"type": "system", "subtype": "compact_boundary", "sessionId": "slow", "timestamp": TS}, self.answer(i, []))))


class TestDamagedCache(RowCase):
    def damaged(self) -> list[str]:
        return sorted(p.name for p in (self.home / "out").glob("*.damaged-*"))

    def test_no_database_at_all(self):  # R10
        for name in ("harvest_cache*.sqlite", "observatory.sqlite"):
            for text in (b"this is no database at all" * 100, b"SQLite format 3\0" + b"\xff" * 5000):
                with self.subTest(name=name, text=text[:15]):
                    shutil.rmtree(self.home)
                    self.home.mkdir()
                    self.write(good=100)
                    self.counted()
                    (db,) = (self.home / "out").glob(name)
                    db.write_bytes(text)
                    for _ in range(2):
                        records, _, printed = self.build()
                        self.assertEqual(outputs(records), {100: 1})
                        self.assertIn(f"{db.name}.damaged-1", printed, "said for as long as the file is there")
                    self.assertEqual((db.parent / f"{db.name}.damaged-1").read_bytes(), text, "kept as it was")
                    rc, out, _ = self.run_cli("export-ledger")
                    self.assertEqual((rc, len(out.splitlines())), (0, 1))

    def test_export_alone(self):
        self.write(good=100)
        self.counted()
        (db,) = (self.home / "out").glob("harvest_cache*.sqlite")
        db.write_bytes(b"no database")
        self.assertEqual(self.run_cli("export-ledger")[0], 0)
        self.assertEqual(self.damaged(), [f"{db.name}.damaged-1"])

    def test_a_database_in_use_is_not_damaged(self):
        self.write(good=100)
        self.counted()
        (db,) = (self.home / "out").glob("harvest_cache*.sqlite")
        real = sqlite3.connect
        with contextlib.closing(real(db)) as other:
            other.execute("BEGIN EXCLUSIVE")
            with mock.patch.object(sqlite3, "connect", lambda *a, **kw: real(*a, **{"timeout": 0.1, **kw})), \
                    self.assertRaises(sqlite3.OperationalError):
                self.build()
            other.rollback()
        self.assertEqual(self.damaged(), [])
        self.assertEqual(self.counted(), (100, 0))


class TestTimeZone(RowCase):
    def test_wrong_setting(self):  # R11
        self.write(good=100)
        if schema._tz_database_missing():  # Windows: nothing there can tell a wrong name from a right one
            return self.check_without_a_database()
        with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Mars/Olympus"}):
            for command in ("build", "export-ledger", "bloat"):
                rc, out, err = self.run_cli(command)
                self.assertEqual((rc, out, err.count("\n")), (2, "", 1), err)
                self.assertIn("TOKENBLAME_TZ", err)
            self.assertEqual(self.run_cli("build", "--tz", "UTC")[0], 0, "--tz goes before the setting")

    def test_a_named_zone_without_a_database(self):
        """As on Windows without the package `tzdata`, on every system."""
        def missing(key, *args, **kwargs):
            raise zoneinfo.ZoneInfoNotFoundError(f"No time zone found with key {key}")
        self.write(good=100)
        with mock.patch.object(zoneinfo, "ZoneInfo", missing):
            self.check_without_a_database()

    def check_without_a_database(self):
        """Each command goes on with the offset of the computer and says so in one line, for a right name and a wrong one."""
        def days():
            return [f["day"] for f in json.loads((self.home / "out/observatory-ir.json").read_text(encoding="utf-8"))["feed"]]
        with mock.patch.dict(os.environ):
            del os.environ["TOKENBLAME_TZ"]
            self.assertEqual(self.run_cli("build")[0], 0)
            own = days()
        self.assertTrue(own)
        for zone in ("Mars/Olympus", "Pacific/Pago_Pago"):
            for command in ("build", "export-ledger", "bloat"):
                with self.subTest(zone=zone, command=command), mock.patch.dict(os.environ, {"TOKENBLAME_TZ": zone}), \
                        mock.patch.object(schema, "_TZ_NOTE_SHOWN", False):  # said once in each process
                    rc, _, err = self.run_cli(command)
                    self.assertEqual((rc, err.count("\n")), (0, 1), err)
                    self.assertIn(f"install 'tzdata' to use {zone!r}); using the OS local offset", err)
            self.assertEqual(days(), own)
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": zone}), mock.patch.object(schema, "_TZ_NOTE_SHOWN", False):
                rc, _, err = self.run_cli("build", "--tz", "UTC")
            self.assertEqual((rc, err), (0, ""), "UTC needs no database")

    def test_a_hook_does_not_fail(self):
        spool = self.home / "spool.jsonl"
        with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Mars/Olympus"}), mock.patch("sys.stdin", io.StringIO("{}")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["record-hook", "--provider", "claude", "--spool-file", str(spool)]), 0)


class TestLedger(RowCase):
    def test_start_is_the_first_request(self):  # R19
        doc = self.claude.document("long", 5)["a"]
        put(self.projects / "long.jsonl", *({**doc, "timestamp": f"2026-12-10T{h}:00:00Z", "requestId": f"req_{h}",
                                             "message": {**doc["message"], "id": f"msg_{h}"}} for h in ("09", "10", "11")))
        rc, out, err = self.run_cli("export-ledger")
        self.assertEqual(rc, 0, err)
        row = json.loads(out)
        self.assertEqual((row["started_at"][11:16], row["ended_at"][11:16], row["turn_count"]), ("09:00", "11:00", 3))
        ledger.parse_ledger_row(out)

    def test_exports_from_before_and_after_the_start_was_repaired(self):
        """Up to 3.1.3 `started_at` was the last request. Both exports of a session are one measurement."""
        rows = [{"status": "MEASURED", "bucket_fidelity": "4_bucket", "provider": "claude", "session_id": "s", "model": m,
                 "timestamp": f"2026-12-10T{e}:00:00Z", "first_request_ts": f"2026-12-10T{b}:00:00Z", "epoch_sec": 0.0,
                 "buckets": {"visible_output": n}} for m, b, e, n in (
                     ("claude-opus-5-5", "09", "11", 5), ("claude-sonnet-4-6", "10", "11", 6))]
        (new,) = ledger.export_ledger_records(rows)
        (old,) = ledger.export_ledger_records([{**r, "first_request_ts": ""} for r in rows])
        self.assertEqual((old["started_at"][11:13], new["started_at"][11:13]), ("11", "09"))
        for i, pair in enumerate(([old, new], [new, old])):
            path = self.home / f"{i}.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in pair))
            merged, _ = ledger.merge_sessions_with_ledgers([], [path])
            self.assertEqual(sorted((r.imported_started_at[11:13], r.buckets.visible_output) for r in merged), [("09", 5), ("10", 6)])
        other = {**new, "cached_read": 1, "visible_output": 10}
        other["parts"] = [{**p, "cached_read": int(i == 0), "visible_output": p["visible_output"] - (i == 0)}
                          for i, p in enumerate(new["parts"])]
        path.write_text(json.dumps(old) + "\n" + json.dumps(other) + "\n")
        with self.assertRaisesRegex(ValueError, "disagree on .*cached_read"):
            ledger.merge_sessions_with_ledgers([], [path])

    def test_a_time_that_an_older_version_stored(self):
        rows = [{"status": "MEASURED", "bucket_fidelity": "4_bucket", "provider": "claude", "session_id": s, "model": "gpt-5.5",
                 "timestamp": ts, "first_request_ts": first, "epoch_sec": ep, "buckets": {"visible_output": 5}}
                for s, ts, first, ep in (("a", "not-a-date", "not-a-date", 0.0), ("b", TS, "not-a-date", MS / 1000),
                                         ("c", "", "", MS / 1000), ("d", TS, "2027-01-01T00:00:00Z", MS / 1000))]
        for rec in ledger.export_ledger_records(rows):
            self.assertEqual(rec["started_at"], rec["ended_at"])
            ledger.parse_ledger_row(json.dumps(rec))


class TestOddRepositories(RowCase):
    def test_names_with_a_tab_or_a_quote(self):  # R20
        repo = self.home / "app"
        repo.mkdir()
        names = ["plain.py", "umlaut-ä.py", " lead.py", "a[1].py"]
        names += [] if os.name == "nt" else [":(x)y.py", "ta\tb.py", 'quo"te.py', "back\\slash.py", "new\nline.py", "COMMIT:x.py"]
        for n in names:
            (repo / n).write_text("first_line = 1\nsecond_line = 2\n", encoding="utf-8")
        self.git(repo, "init", "-q")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "x")
        got = measure_30d_line_survival(str(repo), [self.git(repo, "rev-parse", "HEAD")])
        self.assertEqual((got["added_lines"], got["surviving_lines"], got["unobserved_lines"]), (2 * len(names),) * 2 + (0,))

    def test_such_names_after_a_squash(self):
        repo = self.home / "app"
        self.git(repo, "init", "-q", "-b", "main")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "first")
        self.git(repo, "checkout", "-q", "-b", "side")
        (repo / "a[1].py").write_text("first_line = 1\nsecond_line = 2\n")
        (repo / "a1.py").write_text("other_line = 1\nmore_lines = 2\nlast_line = 3\n")
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", "work")
        oid = self.git(repo, "rev-parse", "HEAD")
        self.git(repo, "checkout", "-q", "main")
        self.git(repo, "merge", "-q", "--squash", "side")
        self.git(repo, "commit", "-q", "-m", "squashed")
        got = measure_30d_line_survival(str(repo), [oid])
        self.assertEqual((got["added_lines"], got["surviving_lines"]), (5, 5))
        self.assertEqual(len(survival._extract_commit_added_lines(str(repo), oid, "a[1].py")), 2, "not those of a1.py")


class TestOtherReaders(RowCase):
    """`quota` and `items` read the same logs."""
    LIMITS = {"used_percent": 40, "window_minutes": 10_080, "resets_at": MS // 1000 + 5000}

    @unittest.skipUnless(hasattr(os, "mkfifo") and hasattr(signal, "SIGALRM"), "no named pipes here")
    def test_quota(self):
        day = self.home / ".codex/sessions/2026"
        line = {"timestamp": TS, "payload": {"rate_limits": {"primary": self.LIMITS}}}
        odd = [{**line, "payload": {"rate_limits": {"primary": {**self.LIMITS, k: v}}}} for k in self.LIMITS
               for v in (float("nan"), float("inf"), 10**400, -(10**400), "x", None, [1])]
        put(day / "rollout-a.jsonl", line, *odd, {**line, "timestamp": 5}, {**line, "timestamp": "0001-01-01T00:00:00+14:00"})
        with open(day / "rollout-a.jsonl", "a") as f:
            f.write('{"rate_limits"' + "[" * 100_000 + "\n")
        os.mkfifo(day / "rollout-b.jsonl")
        with self.seconds(20):
            got = quota.latest_codex_rate_limits(self.home / ".codex")
        self.assertEqual(got["primary"]["used_percent"], 40)

        refusal = {"timestamp": TS, "quotaLimits": {"rateLimitType": "seven_day", "status": "rejected", "resetsAt": MS // 1000}}
        put(self.projects / "a.jsonl", refusal, *({**refusal, "quotaLimits": {**refusal["quotaLimits"], "resetsAt": v}}
                                                  for v in (float("inf"), float("nan"), 10**400, 1e300, -5, "x")))
        os.mkfifo(self.projects / "b.jsonl")
        with self.seconds(20):
            got = quota.latest_claude_weekly_limit(self.home / ".claude/projects")
        self.assertEqual(got["resets_at"], MS // 1000)

    def test_items(self):
        for agent in ("Claude", "Codex"):
            from test_robust_fields import cases, with_value
            todo = [c for c in cases(AGENTS[agent])]
            AGENTS[agent].write(self.home, {f"case-{i}": with_value(AGENTS[agent].document(f"case-{i}", 7), c[0], c[3])
                                            for i, c in enumerate(todo)})
        put(self.projects / "text.jsonl", *({"type": "user", "sessionId": "x", "timestamp": TS, "message": {"content": c}}
                                            for c in ([{"type": "text", "text": 5}], 5, None, [5], [{"type": "text"}])))
        put(self.projects / "cwd.jsonl", {"type": "user", "cwd": 5, "message": {"content": "x --dispatch-id y"}})
        self.assertIsNone(items.scan_file(self.projects / "cwd.jsonl", "claude")["cwd"])
        for p in logs(self.home):
            provider = "claude" if ".claude" in str(p) else "codex"
            items.scan_file(p, provider)
            if provider == "claude":
                items._claude_cross_boundary_lines(p, [0])


class TestCodexThreads(RowCase):
    def test_odd_row(self):
        self.write(good=100)
        db = self.home / ".codex/state_5.sqlite"
        db.parent.mkdir()
        names = list(harvesters._CODEX_THREAD)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute(f"CREATE TABLE threads ({', '.join(names)})")
            row = dict(dict.fromkeys(names), id="ok", model="gpt-5.5", tokens_used=50, created_at=MS // 1000)
            for i, (k, v) in enumerate((("id", "ok"), ("tokens_used", -5), ("tokens_used", 2**53), ("created_at", "x"),
                                        ("model", 5), ("cwd", [1]))):
                insert(conn, "threads", {**row, "id": f"t{i}", k: v})
            conn.commit()
        records, warnings, _ = self.build()
        self.assertEqual(sum(r.sqlite_reported_total or 0 for r in records), 50)
        self.assertEqual(sum(w["records"] for w in warnings), 5)


class TestWhatIsShown(RowCase):
    ODD = "Zqx\x1b[31m\x07\x9b\u202e"

    def test_no_control_character_reaches_the_terminal_or_a_page(self):
        docs = {"good": self.claude.document("good", 900_000)}
        docs["good"]["a"]["message"]["model"] = f"claude-{self.ODD}"
        docs["good"]["a"]["cwd"] = f"/work/{self.ODD}"
        self.claude.write(self.home, docs)
        self.build()
        for page in ("observatory.html", "shareable-observatory.html"):
            text = (self.home / "out" / page).read_text(encoding="utf-8")
            self.assertNotRegex(text, "[\0-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e]")
        self.assertIn("claude-Zqx[31m", (self.home / "out/observatory.html").read_text(encoding="utf-8"))
        with mock.patch.object(cli, "render_observatory_html", return_value=self.ODD + "\x7f"):
            self.build()  # whatever stands in it, and in the shared page where such a name has another one
        for page in ("observatory.html", "shareable-observatory.html"):
            self.assertEqual((self.home / "out" / page).read_text(encoding="utf-8"), "Zqx[31m")
        for command in ("summary", "bloat"):
            rc, out, _ = self.run_cli(command, "--days", "3000")
            self.assertEqual(rc, 0)
            self.assertNotRegex(out, "[\0-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e]")

    def test_nothing_of_a_model_name_is_shared(self):
        names = ("Zqx-Secret-7B", "zqx/Secret Model:V1", "/srv/zqx/Llama.gguf", "claude-zqx-merger", "http://zqx.internal:8080/m",
                 "zqx@example.com", "claude-opus-4.6-ZQX", "gpt-5.5-zqxproj", "anthropic.claude-zqx-v1:0", "zqx-Fast",
                 "ZQX/claude-opus-5-5", "日本zqx", "model", "sessions", "claude-opus-5-5")
        docs = {f"s{i}": self.claude.document(f"s{i}", 900_000 + i) for i in range(len(names))}
        for name, doc in zip(names, docs.values()):
            doc["a"]["message"]["model"] = name
        self.claude.write(self.home, docs)
        self.build("--reset-anchor", "2026-12-20T00:00:00Z", "--used-pct", "5", "--quota-model", "zqx-quota")
        for file in ("shareable-ir.json", "shareable-observatory.html"):
            text = (self.home / "out" / file).read_text(encoding="utf-8")
            self.assertNotIn("zqx", text.lower())
            self.assertIn("claude-opus-5-5", text)
        ir = json.loads((self.home / "out/shareable-ir.json").read_text())
        self.assertEqual(len({m["model"] for m in ir["models"]}), len(names), "each has a name of its own")

    def test_public_names_stay_readable(self):
        from tokenblame.schema import MODEL_RATE_CARD_PER_1M
        for name in (*MODEL_RATE_CARD_PER_1M, "qwen3:8b", "deepseek-r1", "claude-opus-4@20250514", "gemini-4-neon-high",
                     "codex-unknown", "local-model-0a1b2c", "gpt-6-astra-fast", "us.anthropic.claude-opus-5-5-v1:0"):
            self.assertTrue(redact.is_public_model_id(name), name)
        for name in ("claude-acme", "acme", "gpt-5.5-acme2", "qwen3-8b-4915112345678", "local-model-acme"):
            self.assertFalse(redact.is_public_model_id(name), name)


if __name__ == "__main__":
    unittest.main()
