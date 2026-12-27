"""Unit 2 (Cline): failing-first tests for both stores of Cline, the SDK sessions and the classic task files. Made-up
logs only."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from test_agents2_goose import _buckets
from test_tb1_incremental import World
from tokenblame import cli, harvesters, log_format

DAY = 86400_000
T0 = 1796864400_000  # 2026-12-10T01:00:00Z in milliseconds
ISO0 = "2026-12-10T01:00:00.000Z"
INCLUDED = ("openai", "litellm", "xai", "requesty", "openai-codex", "qwen", "zai", "lmstudio")
SEPARATE = ("openrouter", "cline", "gemini", "openai-native", "deepseek", "groq", "anthropic", "vertex", "minimax", "bedrock",
            "vercel-ai-gateway", "moonshot", "ollama", "mistral")


def _msg(mid: str | None, inp=1000, out=100, cr=0, cw=0, *, ts: int | None = T0 + 60_000, model: str = "claude-sonnet-4-6",
         provider: str = "anthropic", **metrics) -> dict:
    m = {"role": "assistant", "content": [], "ts": ts, "modelInfo": {"id": model, "provider": provider},
         "metrics": {"inputTokens": inp, "outputTokens": out, "cacheReadTokens": cr, "cacheWriteTokens": cw, "cost": 1.5,
                     **metrics}}
    return m if mid is None else {"id": mid, **m}


def _say(say: str, tokens: dict | None, *, ts: int = T0 + 60_000, provider: str | None = "openrouter",
         model: str = "claude-sonnet-4-6") -> dict:
    row = {"ts": ts, "type": "say", "say": say, "text": json.dumps({"request": "made up", **(tokens or {})})}
    return row if provider is None else {**row, "modelInfo": {"providerId": provider, "modelId": model, "mode": "act"}}


def _tok(inp, out, cr=0, cw=0) -> dict:
    return {"tokensIn": inp, "tokensOut": out, "cacheReads": cr, "cacheWrites": cw, "cost": 0.5}


class ClineCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name).resolve()
        self.data = self.dir / "cline" / "data"
        self.code = self.dir / "code" / "saoudrizwan.claude-dev"
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GOOSE_", "CLINE_", "XDG_"))}
        env = mock.patch.dict(os.environ, {**clean, "TOKENBLAME_TZ": "UTC"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    @staticmethod
    def put(path: Path, obj) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj), encoding="utf-8")
        return path

    def sdk(self, sid: str, messages: list, *, started: str = ISO0, name: str | None = None, metadata: dict | None = None,
            origin: dict | None = None, manifest: bool = True, **more) -> Path:
        """One SDK file; `name` for a sub-agent's file in the folder of session `sid`."""
        folder = self.data / "sessions" / sid
        if manifest and name is None:
            self.put(folder / f"{sid}.json", {"session_id": sid, "started_at": started, "cwd": "/work/cline-app",
                                              "model": "manifest-model", "provider": "anthropic",
                                              "metadata": {"totalCost": 9, "usage": {"inputTokens": 999999}, **(metadata or {})},
                                              **more})
        return self.put(folder / f"{name or sid}.messages.json", {
            "version": 1, "agent": "subagent" if name else "lead", "sessionId": name or sid, "messages": messages,
            **({"origin": origin} if origin else {})})

    def task(self, tid: str, rows: list, *, storage: Path | None = None, cwd: str = "/work/task-app") -> Path:
        storage = storage or self.code
        history = storage / "state" / "taskHistory.json"
        old = json.loads(history.read_text(encoding="utf-8")) if history.exists() else []
        self.put(history, old + [{"id": tid, "tokensIn": 999999, "tokensOut": 999999, "cwdOnTaskInitialization": cwd}])
        return self.put(storage / "tasks" / tid / "ui_messages.json", rows)

    def places(self):
        return [(self.data / "sessions", self.data / "db" / "sessions.db")], [self.data, self.code, self.dir / "cursor"]

    def read(self):
        return harvesters.parse_cline(*self.places())

    def warnings(self, recs) -> list[tuple]:
        return [(w["field"], w["problem"], w["records"], w.get("tokens", -1)) for w in log_format.format_warnings(recs)]


class TestClineSdkStore(ClineCase):
    def test_input_contains_cache_and_no_total_is_added(self):
        self.sdk("c1", [{"id": "u", "role": "user", "content": [], "ts": T0},
                        _msg("a", 1000, 100, 600, 150), {**_msg("b", 500, 50, ts=T0 + DAY), "modelInfo": {}}])
        self.put(self.data / "sessions" / "c1" / "c1.compaction.json", {"messages": [_msg("copy", 7777, 777)]})
        recs = self.read()
        self.assertEqual(_buckets(recs), (250 + 500, 600, 150, 150))
        self.assertEqual({(r.session_id, r.provider, r.cwd, r.day, r.model) for r in recs}, {
            ("c1", "cline", "/work/cline-app", "2026-12-10", "claude-sonnet-4-6"),
            ("c1", "cline", "/work/cline-app", "2026-12-11", "manifest-model")})
        self.assertEqual(self.warnings(recs), [])

    def test_files_of_sub_agents_and_team_tasks_count(self):
        self.sdk("c1", [_msg("a", 100, 10)])
        self.sdk("c1", [_msg("s", 200, 20)], name="agent-1")
        self.sdk("c1", [_msg("t", 400, 40)], name="agent-2__task-9")
        recs = self.read()
        self.assertEqual(_buckets(recs), (700, 0, 0, 70))
        self.assertEqual({(r.session_id, r.parent_session_id, r.is_sidechain) for r in recs}, {
            ("c1", None, False), ("c1:agent-1", "c1", True), ("c1:agent-2__task-9", "c1", True)})

    def test_message_id_counts_once_over_forks(self):
        a, b, c = _msg("a", 100, 10), _msg("b", 200, 20, ts=T0 + DAY), _msg("c", 400, 40, ts=T0 + 2 * DAY)
        self.sdk("z-original", [a])
        self.sdk("m-fork", [a, b], started="2026-12-11T01:00:00Z", metadata={"fork": {"forkedFromSessionId": "z-original"}})
        self.sdk("a-fork-of-fork", [a, b, c], started="2026-12-12T01:00:00Z", metadata={"fork": {"forkedFromSessionId": "m-fork"}})
        recs = self.read()
        self.assertEqual({r.session_id: r.buckets.uncached_input for r in recs},
                         {"z-original": 100, "m-fork": 200, "a-fork-of-fork": 400})
        for f in (self.data / "sessions" / "z-original").iterdir():
            f.unlink()  # the original is gone: its messages count under the oldest copy
        self.assertEqual(_buckets(self.read()), (700, 0, 0, 70))

    def test_messages_without_id_are_told_apart_by_time_and_counts(self):
        rows = [_msg(None, 100, 10), _msg(None, 100, 10, ts=T0 + 90_000)]
        self.sdk("c1", rows)
        self.sdk("c2", rows, started="2026-12-11T01:00:00Z")
        self.assertEqual(_buckets(self.read()), (200, 0, 0, 20))

    def test_imported_sessions_count_only_after_the_import(self):
        old, new = _msg("old", 5000, 500, 9000, ts=T0), _msg("new", 100, 10, ts=T0 + 2 * DAY)
        for n, at in enumerate(("2026-12-11T01:00:00.000Z", T0 + DAY)):
            old_n, new_n = {**old, "id": f"old{n}"}, {**new, "id": f"new{n}"}
            mark = {"importedFrom": {"tool": "claude-code", "sourceSessionId": "x", "importedAt": at}}
            self.sdk(f"import{n}", [old_n, {**old_n, "id": f"undated{n}", "ts": None}, new_n], metadata=mark)
            # A fork of the import does not repeat the mark; its copies must stay out all the same.
            self.sdk(f"0-fork{n}", [old_n, new_n, _msg(f"own{n}", 1, 1, ts=T0 + 3 * DAY)], started="2026-12-12T01:00:00Z")
        recs = self.read()
        self.assertEqual(_buckets(recs), (202, 0, 0, 22))
        self.assertEqual(self.warnings(recs), [])

    def test_message_of_the_moment_of_the_import_is_imported(self):
        self.sdk("c1", [_msg("a", 100, 10, ts=T0), _msg("b", 1, 1, ts=T0 + 1)], metadata={"importedFrom": {"importedAt": T0}})
        self.assertEqual(_buckets(self.read()), (1, 0, 0, 1))

    def test_which_copy_of_a_message_counts(self):
        later = "2026-12-11T01:00:00Z"
        self.sdk("c1", [_msg("damaged-here", None, 10)])
        self.sdk("c2", [_msg("damaged-here", 100, 10)], started=later)
        # Perhaps imported, seen in the newer session only: the older copy must not count either.
        self.sdk("c3", [_msg("import", 5000, 500)])
        self.sdk("c4", [_msg("import", 5000, 500)], started=later, origin={"mode": "import"})
        recs = self.read()
        self.assertEqual(_buckets(recs), (100, 0, 0, 10))
        self.assertEqual(self.warnings(recs), [("import", log_format.ELSEWHERE, 1, 5500)])

    def test_import_without_a_usable_time_is_marked(self):
        self.sdk("c1", [_msg("a", 100, 10)], metadata={"importedFrom": {"tool": "codex", "importedAt": "some day"}})
        self.sdk("c2", [_msg("b", 100, 10)], origin={"source": "cli", "mode": "import"})
        self.sdk("c3", [_msg("c", 1, 1)], origin={"source": "cli", "mode": "interactive"})
        recs = self.read()
        self.assertEqual(_buckets(recs), (1, 0, 0, 1))
        self.assertEqual(self.warnings(recs), [("import", log_format.ELSEWHERE, 2, 220)])

    def test_index_database_stands_in_for_a_missing_manifest(self):
        self.sdk("c1", [_msg("old", 5000, 500, ts=T0), _msg("new", 100, 10, ts=T0 + 2 * DAY)], manifest=False)
        self.sdk("c2", [_msg("x", 1, 1)], manifest=False)  # nothing is known about it: an ordinary session
        db = self.data / "db" / "sessions.db"
        db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(db)) as c:
            c.execute("CREATE TABLE sessions (session_id TEXT, started_at TEXT, cwd TEXT, metadata_json TEXT)")
            c.execute("INSERT INTO sessions VALUES ('c1', ?, '/work/from-index', ?)",
                      (ISO0, json.dumps({"importedFrom": {"importedAt": T0 + DAY}})))
            c.commit()
        recs = self.read()
        self.assertEqual(_buckets(recs), (101, 0, 0, 11))
        self.assertEqual({r.session_id: r.cwd for r in recs}, {"c1": "/work/from-index", "c2": None})

    def test_damaged_manifest_hides_whether_the_session_was_imported(self):
        self.sdk("c1", [_msg("a", 100, 10)])
        self.sdk("c2", [_msg("b", 1, 1)], origin={"mode": "interactive"})
        for sid in ("c1", "c2"):
            (self.data / "sessions" / sid / f"{sid}.json").write_text('{"session_id": "c', encoding="utf-8")
        recs = self.read()
        self.assertEqual(_buckets(recs), (1, 0, 0, 1))
        self.assertEqual(self.warnings(recs), [("import", log_format.ELSEWHERE, 1, 110)])

    def test_null_contradicting_and_missing_counts(self):
        self.sdk("c1", [_msg("ok", 100, 10), _msg("null", None, 10), _msg("less", 100, 10, 900), _msg("text", 5, "7"),
                        {"id": "none", "role": "assistant", "ts": T0}, _msg("nocache", 100, 10, None, None)])
        recs = self.read()
        self.assertEqual(_buckets(recs), (200, 0, 0, 20))
        self.assertEqual([w[:3] for w in self.warnings(recs)], [
            ("inputTokens", log_format.SPLIT_UNKNOWN, 1), ("inputTokens", log_format.MISSING, 1),
            ("outputTokens", log_format.NOT_A_NUMBER, 1)])

    def test_provider_that_starts_another_command_line_agent_is_marked(self):
        self.sdk("c1", [_msg("a", 100, 10, provider="claude-code"), _msg("b", 7, 1, provider="openai-codex")])
        self.task("t1", [_say("api_req_started", _tok(300, 30), provider="claude-code")])
        recs = self.read()
        self.assertEqual(_buckets(recs), (7, 0, 0, 1))
        self.assertEqual(self.warnings(recs), [("provider_name", log_format.ELSEWHERE, 2, 440)])


class TestClineClassicStore(ClineCase):
    def test_the_rule_for_cached_input_depends_on_the_provider(self):
        for provider in INCLUDED + SEPARATE:
            with self.subTest(provider=provider):
                self.task("t1", [_say("api_req_started", _tok(1000, 100, 600, 150), provider=provider)])
                recs = self.read()
                self.assertEqual(_buckets(recs), (250 if provider in INCLUDED else 1000, 600, 150, 100))
                self.assertEqual([(r.session_id, r.cwd, r.day, r.model) for r in recs],
                                 [("t1", "/work/task-app", "2026-12-10", "claude-sonnet-4-6")])
                self.assertEqual(self.warnings(recs), [])

    def test_anthropic_input_is_only_what_was_not_cached(self):
        self.task("t1", [_say("api_req_started", _tok(4, 612, 0, 21_874), provider="anthropic"),
                         _say("api_req_started", _tok(12, 850, 48_210, 1_930), provider="anthropic", ts=T0 + 61_000)])
        recs = self.read()
        self.assertEqual(_buckets(recs), (16, 48_210, 23_804, 1_462))
        self.assertEqual(self.warnings(recs), [])

    def test_qwen_input_contains_the_cached_part(self):
        self.task("t1", [_say("api_req_started", _tok(31_544, 420, 28_672), provider="qwen", model="qwen3-coder-plus")])
        recs = self.read()
        self.assertEqual(_buckets(recs), (2_872, 28_672, 0, 420))
        self.assertEqual(self.warnings(recs), [])

    def test_ollama_has_no_cache_counts(self):
        self.task("t1", [_say("api_req_started", {"tokensIn": 9_120, "tokensOut": 301}, provider="ollama", model="qwen3:32b"),
                         _say("api_req_started", _tok(880, 99), provider="ollama", model="qwen3:32b", ts=T0 + 61_000)])
        recs = self.read()
        self.assertEqual(_buckets(recs), (10_000, 0, 0, 400))
        self.assertEqual(self.warnings(recs), [])

    def test_unknown_provider_is_marked_and_the_rest_counts(self):
        self.task("t1", [_say("api_req_started", _tok(1000, 100, 600, 150), provider="made-up-provider"),
                         _say("api_req_started", _tok(1000, 100), provider=None, ts=T0 + 61_000),
                         _say("api_req_started", _tok(100, 900, 600), provider="openai", ts=T0 + 62_000),
                         _say("api_req_started", _tok(10, 1), ts=T0 + 63_000)])
        recs = self.read()
        self.assertEqual(_buckets(recs), (10, 0, 0, 1))
        self.assertEqual(self.warnings(recs), [("modelInfo.providerId", log_format.SPLIT_UNKNOWN, 2, 2200),
                                               ("tokensIn", log_format.SPLIT_UNKNOWN, 1, 1000)])

    def test_deleted_requests_and_sub_agents_count_and_unfinished_ones_do_not(self):
        self.task("t1", [_say("api_req_started", _tok(1000, 100)), _say("deleted_api_reqs", _tok(200, 20, 5)),
                         _say("subagent_usage", _tok(30, 3)), _say("api_req_started", None, ts=T0 + 70_000),
                         _say("text", _tok(0, 0)), {"ts": T0, "type": "ask", "ask": "followup", "text": "tokensIn"},
                         {**_say("api_req_started", None), "text": ""}])
        recs = self.read()
        self.assertEqual(_buckets(recs), (1230, 5, 0, 123))
        self.assertEqual(self.warnings(recs), [])

    def test_unknown_kind_with_counts_null_and_damaged_text_are_named(self):
        self.task("t1", [_say("api_req_started", _tok(10, 1)), _say("api_req_finished", _tok(500, 50)),
                         _say("api_req_started", _tok(None, 5), ts=T0 + 61_000),
                         {**_say("api_req_started", None, ts=T0 + 62_000), "text": '{"tokensIn": 5'}])
        recs = self.read()
        self.assertEqual(_buckets(recs), (10, 0, 0, 1))
        self.assertEqual([w[:3] for w in self.warnings(recs)], [
            ("api_req_finished", log_format.UNKNOWN_TYPE, 1), ("text", log_format.MISSING, 1),
            ("tokensIn", log_format.MISSING, 1)])

    def test_task_that_went_on_in_the_other_store_counts_both_parts(self):
        self.task("same", [_say("api_req_started", _tok(1000, 100))])
        self.sdk("same", [_msg("a", 200, 20), _msg("bad", None, 1)])
        recs = self.read()
        self.assertEqual(_buckets(recs), (1200, 0, 0, 120))
        self.assertEqual({r.session_id for r in recs}, {"same"})

    def test_task_copied_to_another_editor_counts_once(self):
        first, last = _say("api_req_started", _tok(1000, 100)), _say("api_req_started", _tok(5, 5), ts=T0 + DAY)
        self.task("t1", [first, _say("api_req_started", None, ts=T0 + DAY)])
        self.task("t1", [first, last, _say("api_req_started", _tok(7, 7), ts=T0 + 2 * DAY)], storage=self.dir / "cursor")
        self.assertEqual(_buckets(self.read()), (1012, 0, 0, 112))

    def test_copies_of_one_row_and_two_rows_of_one_moment(self):
        early, whole = _say("api_req_started", _tok(1000, 1)), _say("api_req_started", _tok(1000, 100))
        self.task("t1", [early, whole])  # two requests in the same millisecond
        self.task("t2", [early])
        self.task("t2", [whole], storage=self.dir / "cursor")  # the same request, copied before its end
        self.assertEqual(_buckets(self.read()), (3000, 0, 0, 201))


class TestClineFiles(ClineCase):
    def test_cut_closed_and_unknown_files_are_named_and_the_rest_counts(self):
        self.sdk("ok", [_msg("a", 100, 10)])
        cut = self.sdk("cut", [_msg("b", 100, 10)])
        cut.write_text(cut.read_text(encoding="utf-8")[:-30], encoding="utf-8")
        self.put(self.data / "sessions" / "odd" / "odd.messages.json", {"version": 2, "entries": []})
        self.task("t-cut", []).write_text("[{", encoding="utf-8")
        self.task("t-odd", []).write_text('{"a": 1}', encoding="utf-8")
        recs = self.read()
        self.assertEqual(_buckets(recs), (100, 0, 0, 10))
        self.assertEqual({w[:3] for w in self.warnings(recs)}, {
            ("messages", log_format.MISSING, 1), ("messages.json", log_format.READ_ERROR, 1),
            ("ui_messages", log_format.MISSING, 1), ("ui_messages.json", log_format.READ_ERROR, 1)})

    def test_byte_order_mark_does_not_hide_a_file(self):
        p = self.sdk("c1", [_msg("a", 100, 10)])
        p.write_bytes(b"\xef\xbb\xbf" + p.read_bytes())
        self.assertEqual(_buckets(self.read()), (100, 0, 0, 10))

    @unittest.skipIf(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, "needs file modes")
    def test_closed_folder_is_named(self):
        self.sdk("ok", [_msg("a", 100, 10)])
        self.task("t1", [_say("api_req_started", _tok(1, 1))])
        self.sdk("shut", [_msg("b", 100, 10)])
        for folder, want in ((self.data / "sessions" / "shut", 101), (self.data / "sessions", 1)):
            folder.chmod(0)
            self.addCleanup(folder.chmod, 0o700)
            recs = self.read()
            self.assertEqual(_buckets(recs)[0], want)
            self.assertEqual(len(self.warnings(recs)), 1, self.warnings(recs))

    def test_places_and_settings(self):
        home = self.dir / "home"
        with mock.patch.object(Path, "home", return_value=home):
            sdk, classic = harvesters._cline_places()
            self.assertEqual(sdk, [(home / ".cline/data/sessions", home / ".cline/data/db/sessions.db")])
            for part in (".cline/data", "Library/Application Support/Code/User/globalStorage/saoudrizwan.claude-dev",
                         ".config/Cursor/User/globalStorage/saoudrizwan.claude-dev",
                         ".vscode-server/data/User/globalStorage/saoudrizwan.claude-dev"):
                self.assertIn(home / part, classic)
            for env, want in (({"CLINE_DIR": "/a"}, ("/a/data/sessions", "/a/data/db/sessions.db")),
                              ({"CLINE_DIR": "/a", "CLINE_DATA_DIR": "/b"}, ("/b/sessions", "/b/db/sessions.db")),
                              ({"CLINE_SESSION_DATA_DIR": "/c", "CLINE_DB_DATA_DIR": "/d"}, ("/c", "/d/sessions.db"))):
                with mock.patch.dict(os.environ, env):
                    self.assertEqual(harvesters._cline_places()[0], [(Path(want[0]), Path(want[1]))])

    def test_every_change_reaches_the_second_build(self):
        cache = self.dir / "cache.sqlite"

        def got() -> tuple:
            recs, _ = harvesters.harvest_all(cache, use_default_roots=False, cline_places=self.places())
            return _buckets(recs)[0], sorted({str(r.cwd) for r in recs})
        self.sdk("c1", [_msg("a", 100, 10, ts=T0)])
        self.task("t1", [_say("api_req_started", _tok(1000, 100))])
        self.assertEqual(got(), (1100, ["/work/cline-app", "/work/task-app"]))
        with mock.patch.object(harvesters, "parse_cline", side_effect=AssertionError("expected the cache")):
            self.assertEqual(got()[0], 1100)
        self.sdk("c1", [_msg("b", 7, 1)], name="agent-1")
        self.assertEqual(got()[0], 1107)
        self.task("t1", [_say("api_req_started", _tok(2000, 200))])
        self.assertEqual(got()[0], 2107)
        self.put(self.code / "state" / "taskHistory.json", [{"id": "t1", "cwdOnTaskInitialization": "/work/moved"}])
        self.assertEqual(got(), (2107, ["/work/cline-app", "/work/moved"]))
        self.sdk("c1", [_msg("a", 100, 10, ts=T0)], metadata={"importedFrom": {"importedAt": T0 + 1}})
        self.assertEqual(got()[0], 2007)
        (self.data / "sessions" / "c1" / "c1.json").unlink()
        self.assertEqual(got()[0], 2107)
        db = self.data / "db" / "sessions.db"
        db.parent.mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(db)) as c:
            c.execute("CREATE TABLE sessions (session_id TEXT, metadata_json TEXT)")
            c.execute("INSERT INTO sessions VALUES ('c1', ?)", (json.dumps({"importedFrom": {"importedAt": T0 + 1}}),))
            c.commit()
        self.assertEqual(got()[0], 2007)


class TestClineBuild(unittest.TestCase):
    def test_build_pages_and_reasoning_not_recorded(self):
        w = World(self)
        ClineCase.put(w.home / ".cline/data/sessions/c1/c1.messages.json", {"version": 1, "messages": [_msg("a", 1000, 100, 600)]})
        ClineCase.put(w.home / ".cline/data/sessions/c1/c1.json", {"session_id": "c1", "cwd": str(w.repos[0])})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
        self.assertIn("cline: reasoning_output is not recorded in its logs (1 session)", out.getvalue())
        self.assertNotIn("counted as 0", out.getvalue())
        self.assertNotIn("WARNING", out.getvalue())
        ir = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertEqual(ir["totals"]["measured_buckets"]["total_measured_tokens"], 1100)
        sh = json.loads((w.out / "shareable-ir.json").read_text(encoding="utf-8"))
        self.assertEqual([m["provider"] for m in sh["models"]], ["cline"])
        self.assertEqual(sh["harvest_stats"]["cline_sessions"], 1)
        self.assertIn('data-provider="cline"', (w.out / "observatory.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
