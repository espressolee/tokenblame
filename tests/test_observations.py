"""End-to-end checks for the additive observation fields."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from tokenblame import cli, joiner, store
from tokenblame.harvesters import parse_claude_jsonl
from tokenblame.redact import build_shareable_ir
from owner_scan import SHIPPED_BANNED


class Observations(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.db = self.root / "observatory.sqlite"

    def session(self, *turns):
        path = self.root / "session.jsonl"
        rows = []
        for i, calls in enumerate(turns):
            blocks = [{"type": "tool_use", "id": f"{i}-{j}", "name": tool,
                       "input": {"command": cmd}} for j, (tool, cmd) in enumerate(calls)]
            rows.append(json.dumps({"sessionId": "s", "requestId": str(i), "timestamp": "2026-12-01T01:00:00Z",
                                    "message": {"model": "claude-opus-5-5", "content": blocks,
                                                "usage": {"output_tokens": 1}}}))
        path.write_text("\n".join(rows), encoding="utf8")
        return parse_claude_jsonl(path)[0]

    def test_tool_order(self):
        s = self.session([], [("Read", ""), ("Bash", "git status"), ("Read", ""),
                              ("private_plugin", "/private/work/hidden-key")])
        store.write_observatory_store(self.db, {}, [s], [], [])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            order, digest = c.execute("SELECT tool_order, tool_order_digest FROM sessions_fact").fetchone()
        self.assertEqual(json.loads(order), [[], ["Read", "Bash:git", "Read", "custom"]])
        self.assertEqual(hashlib.sha256(order.encode()).hexdigest(), digest)
        s.forensics["tool_order"][1].append("/private/work/hidden-key")
        s.forensics["tool_order_digest"] = "hidden-key"
        share = build_shareable_ir({"feed": [{"session_list": [s.to_dict()]}]})
        public = share["feed"][0]["session_list"][0]["forensics"]
        self.assertEqual(public["tool_order"], [[], ["read", "shell", "read", "other", "other"]])
        encoded = json.dumps(public["tool_order"], separators=(",", ":")).encode()
        self.assertEqual(public["tool_order_digest"], hashlib.sha256(encoded).hexdigest())
        self.assertNotRegex(json.dumps(share), r"private_plugin|/private|hidden-key")
        self.assertNotRegex(json.dumps(share), SHIPPED_BANNED)

    def test_first_test_turn(self):
        s = self.session([("Bash", "echo pytest"), ("Read", "cargo test")], [],
                         [("Bash", "cd src && python3 -B -m unittest discover")], [("Bash", "pytest")])
        self.assertEqual(s.forensics["first_test_turn"], 3)
        for cmd in ("cargo test", "npm run verify", "pytest -q", "uv run pytest", "go test ./..."):
            self.assertEqual(self.session([("Bash", cmd)]).forensics["first_test_turn"], 1)
        for cmd in ("echo 'ok && pytest'", "git commit -m test", "cat test.py", "python check.py", "pytestx"):
            self.assertIsNone(self.session([("Bash", cmd)]).forensics["first_test_turn"])

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=Unit", "-c",
                               "user.email=unit@example.org", "-c", "commit.gpgsign=false", *args],
                              text=True, capture_output=True, check=True).stdout.strip()

    def commit(self, content):
        (self.root / "a b").write_text(content, encoding="utf8")
        self.git("add", "a b")
        self.git("commit", "-qm", "change\n\nCo-authored-by: Claude Opus 5.5 <bot@example.org>")
        return self.git("rev-parse", "HEAD")

    def test_surviving_lines(self):
        self.git("init", "-q")
        a = self.commit("keep\ndrop\n")
        b = self.commit("keep\nnew1\nnew2\n")
        c = self.commit("keep\nnew2\n")
        (self.root / "a b").write_text("dirty\n", encoding="utf8")
        index = self.root / ".git" / "index"
        before = index.read_bytes()
        commits = {oid: {"oid": oid, "repo_root": str(self.root)} for oid in (a, b, c, "f"*40)}
        joiner.record_git_observations(commits, list(commits))
        self.assertEqual([commits[k]["surviving_lines"] for k in commits], [1, 0, -1, None])
        self.assertEqual(commits[b]["git_trailer_model"], "Claude Opus 5.5")
        self.assertEqual(before, index.read_bytes())
        self.assertEqual((self.root / "a b").read_text(), "dirty\n")

    def test_rounds_to_merge(self):
        commits = [{"oid": k*40, "subject": "fix: item 123 R7"} for k in "abcd"]
        path = self.root / "reviews.json"
        path.write_text(json.dumps([{"oid": "a"*40, "item": "X", "rounds_to_merge": 0},
                                    {"oid": "b"*40, "pr": 2, "rounds_to_merge": 3},
                                    {"oid": "c"*40, "pr": 3, "rounds_to_merge": True}]))
        joiner.record_review_rounds(commits, path)
        store.write_observatory_store(self.db, {}, [], commits, [])
        rows = {r["oid"][0]: r for r in store.query_commit_columns(self.db)[1]}
        self.assertEqual([rows[k]["rounds_to_merge"] for k in "abcd"], [0, 3, None, None])
        self.assertEqual(rows["d"]["rounds_reason"], "missing_metadata")
        self.assertEqual(rows["c"]["rounds_reason"], "invalid_metadata")

    def test_model_mapping(self):
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.executescript("CREATE TABLE sessions_fact(model TEXT, sentinel INTEGER);"
                            "INSERT INTO sessions_fact VALUES ('claude-opus-5-5',42),('unknown',43);"
                            "CREATE TABLE commits_fact(oid TEXT); INSERT INTO commits_fact VALUES ('old');")
            store.migrate_observations(c)
            first = list(c.iterdump())
            store.migrate_observations(c)
            self.assertEqual(first, list(c.iterdump()))
            self.assertEqual(c.execute("SELECT session_model_id FROM model_mapping WHERE "
                                       "git_trailer_model='Claude Opus 5.5'").fetchall(), [("claude-opus-5-5",)])
            self.assertEqual(c.execute("SELECT sentinel, tool_order, first_test_turn FROM sessions_fact").fetchall(),
                             [(42, None, None), (43, None, None)])
            self.assertEqual(c.execute("SELECT surviving_lines, rounds_to_merge, rounds_reason FROM commits_fact")
                             .fetchone(), (None, None, "missing_metadata"))

    def test_cli_and_shareable_outputs(self):
        s = self.session([("Bash", "pytest /private/hidden-key"), ("private_plugin", "hidden-key")])
        s.cwd = "/private/hidden-key"
        oid = "a" * 40
        path = self.root / "input.json"
        path.write_text(json.dumps([{"oid": oid, "pr": 22, "rounds_to_merge": 2}]))
        commit = {"oid": oid, "day": s.day, "subject": "hidden-key", "repos": [], "lanes": [],
                  "short_oid": oid[:8], "epoch_sec": s.epoch_sec}
        with mock.patch.object(cli, "harvest_all", return_value=([s], {})), \
                mock.patch.object(cli, "load_git_worklog", return_value=([commit], {})), \
                mock.patch.object(cli, "load_episodes", return_value=[]), \
                mock.patch.object(cli, "load_wb_handoffs", return_value=[]), \
                mock.patch.object(cli, "load_workspace_context", return_value={}), \
                mock.patch.object(joiner, "discover_local_git_repos", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(self.root), "--shareable",
                                       "--review-metadata", str(path), "--json"]), 0)
        for name in ("shareable-ir.json", "shareable-observatory.html"):
            public = (self.root / name).read_text(encoding="utf8")
            self.assertNotRegex(public, SHIPPED_BANNED)
            self.assertNotRegex(public, r"hidden-key|private_plugin|/private/")
        for flags, label in [([], "Bash:pytest"), (["--shareable"], "shell")]:
            with contextlib.redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(cli.main(["observations", "--out-dir", str(self.root), *flags]), 0)
            self.assertNotRegex(buf.getvalue(), SHIPPED_BANNED)
            self.assertNotRegex(buf.getvalue(), r"hidden-key|private_plugin|/private/")
            data = json.loads(buf.getvalue())
            self.assertEqual(data["commits"][0]["rounds_to_merge"], 2)
            self.assertEqual(data["sessions"][0]["tool_order"][0][0], label)
            self.assertEqual(data["sessions"][0]["first_test_turn"], 1)
            self.assertEqual(data["model_mapping"]["claude-opus-5-5"], "Claude Opus 5.5")

    def test_cross_model_trace_and_cache(self):
        from tokenblame.harvesters import IncrementalCache, parse_codex_rollout
        src = self.root / "roll.jsonl"
        rows = []
        for i in (1, 2):
            rows.append({"type": "turn_context", "payload": {"model": "gpt-" + str(i)}})
            if i == 2:
                rows.append({"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                             "arguments": json.dumps({"cmd": "cargo test"})}})
            rows.append({"type": "event_msg", "timestamp": "2026-12-01T01:00:00Z",
                         "payload": {"type": "token_count", "info": {"total_token_usage": {"output_tokens": i}}}})
        src.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
        segments = parse_codex_rollout(src)
        self.assertEqual(len(segments), 2)
        for segment in segments:
            self.assertEqual(segment.forensics["tool_order"], [[], ["exec_command:cargo"]])
            self.assertEqual(segment.forensics["first_test_turn"], 2)
        cache = IncrementalCache(self.root / "cache.sqlite")
        self.addCleanup(cache.conn.close)
        cache.put(src, "codex", segments)
        self.assertEqual(cache.get_if_fresh(src)[0]["forensics"]["first_test_turn"], 2)
        cache.conn.execute("UPDATE file_cache SET records_json='[{}]'")
        self.assertIsNone(cache.get_if_fresh(src))

    def test_rc5_codex_exec_command(self):
        from tokenblame.harvesters import parse_codex_rollout
        path = self.root / "exec.jsonl"
        rows = []
        for i, cell in enumerate(('text("pytest")', 'await tools.exec_command({cmd:"pytest -q"})'), 1):
            rows.append({"type": "response_item", "payload": {"type": "custom_tool_call", "name": "exec",
                         "input": cell, "call_id": str(i)}})
            rows.append({"type": "event_msg", "timestamp": "2026-12-01T01:00:00Z",
                         "payload": {"type": "token_count", "info": {"total_token_usage": {"output_tokens": i}}}})
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
        rec, = parse_codex_rollout(path)
        self.assertEqual(rec.forensics["first_test_turn"], 2)
        self.assertEqual(rec.forensics["tool_order"], [["custom"], ["shell"]])

    def test_restored_deletion_and_ambiguous_review(self):
        self.git("init", "-q")
        self.commit("base\nrestore\n")
        oid = self.commit("base\n")
        self.commit("base\nrestore\n")
        c = {"oid": oid, "repo_root": str(self.root)}
        joiner.record_git_observations({oid: c}, [oid])
        self.assertEqual(c["surviving_lines"], 0)
        p = self.root / "review.json"
        p.write_text(json.dumps([{"oid": oid, "pr": 1, "rounds_to_merge": 0}] * 2))
        joiner.record_review_rounds([c], p)
        self.assertEqual((c["rounds_to_merge"], c["rounds_reason"]), (None, "ambiguous_metadata"))
        p.write_text('{"wrong":true}')
        with self.assertRaises(ValueError):
            joiner.record_review_rounds([c], p)

    def test_refresh_rolls_back_and_preserves_extra_schema(self):
        s = self.session([])
        store.write_observatory_store(self.db, {}, [s], [], [])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("ALTER TABLE sessions_fact ADD COLUMN sentinel TEXT DEFAULT 'ok'")
        with self.assertRaises(KeyError):
            store.write_observatory_store(self.db, {}, [], [{}], [])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT sentinel, tool_order FROM sessions_fact").fetchall(), [("ok", "[[]]")])
        store.write_observatory_store(self.db, {}, [s], [], [])
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            self.assertEqual(c.execute("SELECT sentinel FROM sessions_fact").fetchall(), [("ok",)])

