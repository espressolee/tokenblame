"""Goose and Cline, each case read by a real `tokenblame build`. Made-up logs only.

File and line in a comment name the public source of Goose (commit 250d77d) and Cline (commit 9989d14)."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import tokenblame

T0 = 1767225600  # 2026-01-01T00:00:00Z in seconds
DAY = 86400
RUN = "import sys; sys.path.insert(0, sys.argv.pop(1)); from tokenblame.cli import main; sys.exit(main())"


class Built(unittest.TestCase):
    """A made-up home folder and `tokenblame build` in a process of its own, which sees nothing of the real one."""

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name).resolve() / "home"
        self.home.mkdir()

    def build(self) -> dict:
        env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT") if k in os.environ}
        env |= {"HOME": str(self.home), "USERPROFILE": str(self.home), "TOKENBLAME_TZ": "UTC", "TOKENBLAME_AUTHOR_ALLOW": "none"}
        out = self.home / "out"
        shutil.rmtree(out, ignore_errors=True)
        run = subprocess.run([sys.executable, "-I", "-B", "-c", RUN, str(Path(tokenblame.__file__).resolve().parents[1]), "build",
                              "--out-dir", str(out)], env=env, cwd=self.home, capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        self.text = run.stdout
        return json.loads((out / "observatory-ir.json").read_text(encoding="utf-8"))

    def total(self, ir: dict, provider: str) -> tuple[int, int, int, int]:
        """(input with both cache parts, output, cache read, calls) of one agent."""
        rows = [m for m in ir["models"] if m["provider"] == provider]
        return (sum(m["fresh_input"] + m["cached_read"] for m in rows), sum(m["generated_output"] for m in rows),
                sum(m["cached_read"] for m in rows), sum(m["requests"] for m in rows))

    def warnings(self, ir: dict) -> list[tuple]:
        return [(w["agent"], w["field"], w["problem"], w["records"], w.get("tokens"))
                for w in ir["totals"].get("format_warnings", [])]

    def days(self, ir: dict) -> dict[str, int]:
        return {f["day"]: f["fresh_input"] + f["cached_read"] for f in ir["feed"] if f["fresh_input"] + f["cached_read"]}

    def put(self, path: Path, obj) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(obj if isinstance(obj, str) else json.dumps(obj, indent=2) + "\n", encoding="utf-8")
        return path


# --- Goose: tables as in `session_manager.rs` lines 1158 to 1249; the last item is the schema version that added the column
SESSIONS = (
    ("id TEXT PRIMARY KEY", 1), ("name TEXT NOT NULL DEFAULT ''", 4), ("description TEXT NOT NULL DEFAULT ''", 1),
    ("user_set_name BOOLEAN DEFAULT FALSE", 4), ("session_type TEXT NOT NULL DEFAULT 'user'", 5),
    ("working_dir TEXT NOT NULL", 1), ("created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP", 1),
    ("updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP", 1), ("extension_data TEXT DEFAULT '{}'", 1),
    ("total_tokens INTEGER", 1), ("input_tokens INTEGER", 1), ("output_tokens INTEGER", 1),
    ("cache_read_tokens INTEGER", 14), ("cache_write_tokens INTEGER", 14), ("accumulated_total_tokens INTEGER", 1),
    ("accumulated_input_tokens INTEGER", 1), ("accumulated_output_tokens INTEGER", 1),
    ("accumulated_cache_read_tokens INTEGER", 14), ("accumulated_cache_write_tokens INTEGER", 14),
    ("accumulated_cost REAL", 13), ("schedule_id TEXT", 1), ("recipe_json TEXT", 1), ("user_recipe_values_json TEXT", 2),
    ("provider_name TEXT", 6), ("model_config_json TEXT", 6), ("goose_mode TEXT NOT NULL DEFAULT 'auto'", 8),
    ("archived_at TIMESTAMP", 12), ("project_id TEXT", 12), ("parent_session_id TEXT", 15),
    ("system_prompt_override TEXT", 17), ("system_prompt_extras_json TEXT", 17), ("container_id TEXT", 17))
OTHER_TABLES = (
    ("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)", 1),
    ("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT, session_id TEXT NOT NULL REFERENCES "
     "sessions(id), role TEXT NOT NULL, content_json TEXT NOT NULL, created_timestamp INTEGER NOT NULL, timestamp TIMESTAMP "
     "DEFAULT CURRENT_TIMESTAMP, tokens INTEGER, metadata_json TEXT)", 1),
    ("CREATE TABLE usage_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL REFERENCES sessions(id) ON "
     "DELETE CASCADE, created_timestamp INTEGER NOT NULL, model TEXT, input_tokens INTEGER, output_tokens INTEGER, "
     "total_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, cost REAL, cost_source TEXT, is_compaction "
     "INTEGER DEFAULT 0)", 15))
P1, P2 = "20260101_1", "20260101_2"
CALL1, CALL2 = (1200, 300, 900, 100, 0.010), (1500, 200, 1200, 0, 0.008)  # input, output, cache read, cache write, cost
BASE_G = (2700, 500, 2100, 2)


class GooseCase(Built):
    def setUp(self):
        super().setUp()
        self.db = self.home / ".local/share/goose/sessions/sessions.db"

    def open(self, version: int = 18, since: int = T0 - DAY) -> sqlite3.Connection:
        """A new database of that schema version, made at `since` (Goose then writes one row, for that version)."""
        self.db.parent.mkdir(parents=True)
        c = sqlite3.connect(self.db)
        self.addCleanup(c.close)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute(f"CREATE TABLE sessions ({', '.join(col for col, v in SESSIONS if v <= version)})")
        for sql, v in OTHER_TABLES:
            if v <= version:
                c.execute(sql)
        c.execute("INSERT INTO schema_version VALUES (?, datetime(?, 'unixepoch'))", (version, since))
        return c

    def session(self, c, sid: str, acc: tuple | None = None, created: int = T0, **cols) -> None:
        """`acc`: accumulated (input, output, cache read, cache write). `total_tokens` and the like are the size of the
        context now, not a sum."""
        if acc:
            cols |= dict(zip(("accumulated_input_tokens", "accumulated_output_tokens", "accumulated_cache_read_tokens",
                              "accumulated_cache_write_tokens"), acc), accumulated_total_tokens=acc[0] + acc[1],
                         input_tokens=1500, output_tokens=200, total_tokens=1700)
        cols = {"provider_name": "p", "model_config_json": '{"model_name": "m-x"}', "working_dir": "/work/g"} | cols
        have = {r[1] for r in c.execute("PRAGMA table_info(sessions)")}
        cols = {"id": sid} | {k: v for k, v in cols.items() if k in have}
        c.execute(f"INSERT INTO sessions ({', '.join(cols)}, created_at) VALUES ({'?, ' * len(cols)}datetime(?, 'unixepoch'))",
                  (*cols.values(), created))

    def call(self, c, sid: str, inp, out, cr=None, cw=None, cost=None, ts: int = T0 + 60, compaction: int = 0,
             model: str | None = "m-x", source: str | None = "estimated") -> None:
        c.execute("INSERT INTO usage_ledger (session_id, created_timestamp, model, input_tokens, output_tokens, total_tokens, "
                  "cache_read_tokens, cache_write_tokens, cost, cost_source, is_compaction) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (sid, ts, model, inp, out, None if inp is None else inp + out, cr, cw, cost, source, compaction))

    def message(self, c, sid: str, inp: int, out: int, cr=None, cw=None, cost=None, ts: int = T0 + 60) -> None:
        usage = {"inputTokens": inp, "outputTokens": out, "cacheReadTokens": cr, "cacheWriteTokens": cw, "cost": cost}
        c.execute("INSERT INTO messages (message_id, session_id, role, content_json, created_timestamp, metadata_json) "
                  "VALUES (?, ?, 'assistant', '[]', ?, ?)",
                  (f"msg_{ts}", sid, ts, json.dumps({"userVisible": True, "agentVisible": True, "usage": usage})))

    def base(self, c, ledger: bool = True) -> None:
        """The same two calls in all three places in which Goose writes them."""
        self.session(c, P1, acc=(2700, 500, 2100, 100))
        for n, call in enumerate((CALL1, CALL2)):
            self.message(c, P1, *call, ts=T0 + 60 * n)
            if ledger:
                self.call(c, P1, *call, ts=T0 + 60 * n)
        c.commit()


class TestGooseCases(GooseCase):
    def test_base_one_call_in_three_places_counts_once(self):
        self.base(self.open())
        ir = self.build()
        self.assertEqual(self.total(ir, "goose"), BASE_G)
        b = ir["totals"]["measured_buckets"]
        self.assertEqual((b["uncached_input"], b["cache_write"], self.warnings(ir)), (500, 100, []))
        self.assertIsNone(ir["totals"]["api_equiv_cost_usd"])  # no price for m-x; Goose's own 0.018 is not used (README)

    def test_call_without_counts_is_named_and_the_rest_counts(self):
        c = self.open()
        self.base(c)
        self.call(c, P1, None, None, ts=T0 + 120, source=None)
        c.commit()
        ir = self.build()
        self.assertEqual(self.total(ir, "goose"), BASE_G)
        self.assertEqual(self.warnings(ir), [("goose", "input_tokens", "missing", 1, None),
                                             ("goose", "output_tokens", "missing", 1, None)])

    def test_copied_session_has_the_messages_but_no_calls(self):
        c = self.open()
        self.base(c)
        self.session(c, P2, created=T0 + 3600)  # copy_session copies neither the ledger nor the totals
        for n, call in enumerate((CALL1, CALL2)):
            self.message(c, P2, *call, ts=T0 + 60 * n)
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose"), self.warnings(ir)), (BASE_G, []))
        c.execute("UPDATE sessions SET accumulated_input_tokens = 100, accumulated_output_tokens = 10 WHERE id = ?", (P2,))
        self.call(c, P2, 100, 10, 0, 0, ts=T0 + 3700)  # the user goes on in the copy
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose"), self.warnings(ir)), ((2800, 510, 2100, 3), []))

    def test_schema_12_is_left_out_with_its_size(self):
        # As README and docs/advanced.md say: the split of the input is not known.
        self.base(self.open(version=12), ledger=False)
        ir = self.build()
        self.assertEqual(self.total(ir, "goose"), (0, 0, 0, 0))
        self.assertEqual(self.warnings(ir), [("goose", "accumulated_cache_read_tokens", "cache split unknown", 1, 3200)])
        self.assertIn("3,200 tokens are left out", self.text)

    def test_compaction_is_only_in_the_ledger_and_counts(self):
        c = self.open()
        self.base(c)
        self.call(c, P1, 5000, 400, 0, 0, ts=T0 + 120, compaction=1)
        c.execute("UPDATE sessions SET accumulated_input_tokens = 7700, accumulated_output_tokens = 900")
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose"), self.warnings(ir)), ((7700, 900, 2100, 3), []))

    def test_sub_agent_counts_once(self):
        c = self.open()
        self.base(c)
        self.session(c, P2, acc=(400, 50, 0, 0), parent_session_id=P1, session_type="sub_agent")
        self.call(c, P2, 400, 50, 0, 0)
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose"), self.warnings(ir)), ((3100, 550, 2100, 3), []))

    def test_call_that_is_only_in_the_write_ahead_log(self):
        c = self.open()
        self.session(c, P1)
        self.call(c, P1, *CALL1)
        c.commit()
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.execute("PRAGMA wal_autocheckpoint=0")
        self.call(c, P1, *CALL2)
        c.commit()  # and Goose is still running
        alone = self.home / "without-wal.db"
        shutil.copyfile(self.db, alone)
        with contextlib.closing(sqlite3.connect(alone)) as x:
            self.assertEqual(x.execute("SELECT COUNT(*) FROM usage_ledger").fetchone(), (1,))
        self.assertEqual(self.total(self.build(), "goose"), BASE_G)


class TestGooseTraps(GooseCase):
    def test_import_of_a_claude_code_log_counts_only_at_its_source(self):
        day = "2025-12-20T10:00:00Z"
        self.put(self.home / ".claude/projects/p/c-1.jsonl", json.dumps({
            "type": "assistant", "sessionId": "c-1", "uuid": "u1", "requestId": "r1", "timestamp": day, "cwd": "/work/c",
            "message": {"id": "msg_1", "role": "assistant", "model": "claude-opus-5-5", "content": [{"type": "text", "text": "x"}],
                        "usage": {"input_tokens": 7, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 5000,
                                  "output_tokens": 50}}}) + "\n")
        c = self.open()
        self.session(c, P1, acc=(6007, 50, 5000, 1000), provider_name=None, model_config_json=None)
        self.message(c, P1, 0, 0, ts=T0 - 12 * DAY + 36000)  # imported messages keep their times
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "claude")[:3], self.total(ir, "goose")), ((6007, 50, 5000), (0, 0, 0, 0)))
        self.assertEqual(self.warnings(ir), [("goose", "import", "may be in another log", 1, 6057)])
        # The first call after the import moves the imported sum into the ledger.
        self.call(c, P1, 6007, 50, 5000, 1000, ts=T0 + 600, model=None, source="carried_forward")
        self.call(c, P1, 100, 10, 0, 0, ts=T0 + 600)
        c.execute("UPDATE sessions SET accumulated_input_tokens = 6107, accumulated_output_tokens = 60")
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "claude")[:3], self.total(ir, "goose")), ((6007, 50, 5000), (100, 10, 0, 1)))

    def test_carried_forward_row_counts_once_on_the_day_of_the_session(self):
        c = self.open(since=T0 + 5 * DAY)  # Goose was updated five days after the session began
        self.session(c, P1, acc=(5100, 1020, 3000, 200))
        self.message(c, P1, 5000, 1000, ts=T0 + 5)
        self.call(c, P1, 5000, 1000, 3000, 200, 5.0, ts=T0 + 6 * DAY, model=None, source="carried_forward")
        self.call(c, P1, 100, 20, 0, 0, ts=T0 + 6 * DAY)
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose"), self.warnings(ir)), ((5100, 1020, 3000, 2), []))
        self.assertEqual(self.days(ir), {"2026-01-01": 5000, "2026-01-07": 100})

    def test_totals_without_a_message_in_a_newer_database_may_be_an_import(self):
        c = self.open()
        self.session(c, P1, acc=(5000, 600, 4000, 0), created=T0 + DAY)
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose"), self.warnings(ir)),
                         ((0, 0, 0, 0), [("goose", "import", "may be in another log", 1, 5600)]))
        self.assertIn("the session was or may have been imported", self.text)

    def test_old_jsonl_file_that_stays_beside_the_database(self):
        c = self.open()
        self.base(c)
        # Goose copies the file into its database, without a record of the cache, and never deletes it.
        self.session(c, "20250901_1", acc=(800, 90, None, None), created=T0 - 120 * DAY)
        self.message(c, "20250901_1", 0, 0, ts=T0 - 120 * DAY + 5)
        c.commit()
        self.put(self.db.parent / "20250901_1.jsonl", json.dumps({
            "description": "old", "accumulated_input_tokens": 800, "accumulated_output_tokens": 90}) + "\n")
        ir = self.build()
        self.assertEqual(self.total(ir, "goose"), BASE_G)
        self.assertEqual(self.warnings(ir), [("goose", "accumulated_cache_read_tokens", "cache split unknown", 1, 890)])

    def test_session_of_an_older_goose_in_a_newer_database_is_no_import(self):
        # Goose 1.41 (schema 14) opens a database of schema 18 and adds to the totals of a session, but
        # writes no ledger row (v1.41.0: session_manager.rs line 1035, agents/reply_parts.rs line 530). Goose itself then
        # takes the larger of both (250d77d: session_manager.rs line 2824). An import has messages older than its session.
        c = self.open()
        self.base(c)
        self.session(c, "20260102_1", acc=(5000, 600, 4000, 0), created=T0 + DAY)
        self.message(c, "20260102_1", 5000, 600, 4000, 0, ts=T0 + DAY + 5)
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "goose")[:3], self.warnings(ir)), ((7700, 1100, 6100), []))


# --- Cline ------------------------------------------------------------------------------------------------------------
WARNING = ("Warning: this is a legacy conversation, which means tool names may have changed. Please use the most up-to-date "
           "tools you are aware of.")
BASE_C = (2400, 230, 1700, 2)


def _msg(mid: str | None, inp: int, out: int, cr: int | None = 0, cw: int = 0, cost: float = 0.001, *, ts: int | None = T0,
         model: str = "m-x", provider: str = "p", **more) -> dict:
    metrics = {"inputTokens": inp, "outputTokens": out, "cacheReadTokens": cr, "cacheWriteTokens": cw, "cost": cost, **more}
    m = {"id": mid, "role": "assistant", "content": [{"type": "text", "text": "made up"}], "ts": ts and ts * 1000,
         "modelInfo": {"id": model, "provider": provider}, "metrics": metrics}
    return {k: v for k, v in m.items() if v is not None}


def _user(mid: str, text: str = "made up", ts: int = T0) -> dict:
    return {"id": mid, "role": "user", "content": [{"type": "text", "text": text}], "ts": ts * 1000}


# Cline drops `reasoningTokenCount` when it saves (agent-message-codec.ts line 321), so that a log never has it; README says
# that reasoning is not recorded. It stands here to show that it does no harm.
A1 = _msg("a1", 1000, 80, 700, 100, 0.004, reasoningTokenCount=20)
A2 = _msg("a2", 1400, 150, 1000, 0, 0.006, ts=T0 + 60, reasoningTokenCount=50)


class ClineCase(Built):
    def setUp(self):
        super().setUp()
        self.data = self.home / ".cline/data"

    def sdk(self, sid: str, messages: list, metadata: dict | None = None, *, name: str | None = None, started: int = T0,
            manifest: bool = True) -> Path:
        """One session of the newer store; `name`: the file of a sub-agent in its folder."""
        folder = self.data / "sessions" / sid
        if manifest and not name:
            self.put(folder / f"{sid}.json", {
                "version": 1, "session_id": sid, "source": "cli", "started_at": self.iso(started), "status": "completed",
                "provider": "p", "model": "m-x", "cwd": "/work/c", "workspace_root": "/work/c", "metadata": metadata or {}})
        return self.put(folder / f"{name or sid}.messages.json", {
            "version": 1, "updated_at": self.iso(started), "agent": "teammate" if name else "lead", "sessionId": sid,
            "origin": {"source": "cli", "mode": "user", "sessionId": sid}, "messages": messages})

    @staticmethod
    def iso(sec: int) -> str:
        with contextlib.closing(sqlite3.connect(":memory:")) as c:
            return c.execute("SELECT strftime('%Y-%m-%dT%H:%M:%S.000Z', ?, 'unixepoch')", (sec,)).fetchone()[0]

    def index(self) -> sqlite3.Connection:
        """The index database, with a table that has token counts of its own."""
        db = self.data / "db" / "sessions.db"
        db.parent.mkdir(parents=True)
        c = sqlite3.connect(db)
        self.addCleanup(c.close)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, source TEXT, started_at TEXT, ended_at TEXT, status TEXT, "
                  "provider TEXT, model TEXT, cwd TEXT, workspace_root TEXT, parent_session_id TEXT, is_subagent INTEGER, "
                  "metadata_json TEXT, messages_path TEXT, updated_at TEXT)")
        c.execute("CREATE TABLE schedule_executions (execution_id TEXT, session_id TEXT, tokens_used INTEGER, cost_usd REAL)")
        c.commit()
        return c

    def old_task(self, tid: str, rows: list[tuple], provider: str | None = "anthropic",
                 model: str | None = "claude-sonnet-4-6") -> None:
        """A task of the older store: requests as (input, output, cache read, cache write), and the sum in the history."""
        info = {"modelInfo": {"providerId": provider, "modelId": "claude-sonnet-4-6", "mode": "act"}} if provider else {}
        self.put(self.data / "tasks" / tid / "ui_messages.json", [
            {"ts": (T0 + n) * 1000, "type": "say", "say": "api_req_started", **info, "text": json.dumps({
                "request": "made up", "tokensIn": i, "tokensOut": o, "cacheReads": r, "cacheWrites": w, "cost": 0.01})}
            for n, (i, o, r, w) in enumerate(rows)])
        s = [sum(col) for col in zip(*rows)]
        self.put(self.data / "state" / "taskHistory.json", [{
            "id": tid, "ts": T0 * 1000, "task": "made up", "tokensIn": s[0], "tokensOut": s[1], "cacheReads": s[2],
            "cacheWrites": s[3], "totalCost": 0.02, "cwdOnTaskInitialization": "/work/c",
            **({"modelId": model} if model else {})}])


class TestClineCases(ClineCase):
    def test_base(self):
        usage = {"inputTokens": 2400, "outputTokens": 230, "cacheReadTokens": 1700, "cacheWriteTokens": 100, "totalCost": 0.01}
        meta = {"usage": usage, "aggregateUsage": usage, "totalCost": 0.01}  # sums of the same two answers
        self.sdk("S1", [_user("u1"), A1, A2], meta)
        c = self.index()
        c.execute("INSERT INTO sessions (session_id, metadata_json) VALUES ('S1', ?)", (json.dumps(meta),))
        c.execute("INSERT INTO schedule_executions VALUES ('e1', 'S1', 2630, 0.01)")
        c.commit()
        ir = self.build()
        self.assertEqual((self.total(ir, "cline"), self.warnings(ir)), (BASE_C, []))
        self.assertEqual(ir["totals"]["measured_buckets"]["cache_write"], 100)
        self.assertIsNone(ir["totals"]["api_equiv_cost_usd"])  # no price for m-x; Cline's own 0.010 is not used (README)

    def test_cut_file_is_named_and_the_others_count(self):
        cut = self.sdk("S1", [A1, A2], {"usage": {"inputTokens": 2400, "outputTokens": 230}})
        text = cut.read_text(encoding="utf-8")
        cut.write_text(text[:text.index('"a2"') + 60], encoding="utf-8")
        self.sdk("S9", [_msg("z1", 10, 1)])
        ir = self.build()
        self.assertEqual((self.total(ir, "cline"), self.warnings(ir)),
                         ((10, 1, 0, 1), [("cline", "messages.json", "could not be read", 1, None)]))

    def test_fork_copies_the_answers(self):
        self.sdk("S1", [A1, A2])
        self.sdk("S2", [A1, A2, _msg("a3", 500, 60, ts=T0 + 7200)], started=T0 + 3600, metadata={
            "title": "made up (fork)", "fork": {"forkedFromSessionId": "S1", "forkedAt": self.iso(T0 + 3600), "source": "cli"}})
        ir = self.build()
        self.assertEqual((self.total(ir, "cline"), self.warnings(ir)), ((2900, 290, 1700, 3), []))

    def test_answer_without_a_cache_count(self):
        # Cline always writes all four counts (agent-runtime.ts line 487, agent-message-codec.ts line 311), so that only the
        # total matters here, and it is right.
        a1 = {**A1, "metrics": {k: v for k, v in A1["metrics"].items() if k != "cacheReadTokens"}}
        self.sdk("S1", [a1, A2])
        self.assertEqual(self.total(self.build(), "cline"), (2400, 230, 1000, 2))

    def test_compaction_file_is_a_copy(self):
        self.sdk("S1", [_user("u1"), A1, A2])
        self.put(self.data / "sessions/S1/S1.compaction.json", {
            "version": 1, "updated_at": self.iso(T0 + 90), "source_message_count": 2, "messages": [
                {**_user("u1"), "metadata": {"kind": "compaction", "messagesRemoved": 1, "usageBefore": {
                    "inputTokens": 1000, "outputTokens": 80, "cacheReadTokens": 700, "cacheWriteTokens": 100}}}, A2]})
        ir = self.build()
        self.assertEqual((self.total(ir, "cline"), self.warnings(ir)), (BASE_C, []))

    def test_file_of_a_team_mate_counts_and_the_sum_over_the_team_does_not(self):
        self.sdk("S1", [A1, A2], {"usage": {"inputTokens": 2400}, "aggregateUsage": {"inputTokens": 3000, "outputTokens": 270}})
        self.sdk("S1", [_msg("t1", 600, 40)], name="t1__task01")  # `<agentId>__<teamTaskId>`, see session-artifacts.ts
        ir = self.build()
        self.assertEqual((self.total(ir, "cline"), self.warnings(ir)), ((3000, 270, 1700, 3), []))


class TestClineOldTaskThatWentOn(ClineCase):
    """When an old task goes on in the newer store, Cline keeps its id and puts the sum of the old task on the last old
    answer (legacy-task-handling.ts lines 157 to 167, sdk-task-resume.ts line 52). The old files stay."""

    OLD = ((200, 60, 0, 100), (100, 30, 700, 0))  # 300 fresh, 700 and 100 cached, 90 out: together 1100 / 90

    def stamp(self, mid: str, ts: int | None) -> dict:
        return _msg(mid, 1100, 90, 700, 100, 0.02, ts=ts, model="claude-sonnet-4-6", provider="unknown")

    META = {"legacyTask": True, "tokensIn": 300, "tokensOut": 90, "cacheReads": 700, "cacheWrites": 100}

    def test_old_requests_count_once(self):
        self.old_task("T1", self.OLD)
        old = self.build()
        self.assertEqual(self.total(old, "cline"), (1100, 90, 700, 2))
        self.sdk("T1", [_user("u1"), self.stamp("n1", None), _user("u2", WARNING)], self.META, started=T0 + 9 * DAY)
        ir = self.build()
        self.assertEqual(self.total(ir, "cline")[:3], (1100, 90, 700))
        self.assertEqual(ir["totals"]["api_equiv_cost_usd"], old["totals"]["api_equiv_cost_usd"])
        self.assertEqual(self.days(ir), {"2026-01-01": 1100})

    def test_after_the_next_answer(self):
        self.old_task("T1", self.OLD)
        at = T0 + 9 * DAY  # the old answer has no time of its own and gets that of the first new one
        self.sdk("T1", [_user("u1", ts=at), self.stamp("msg_1", at), _user("u2", WARNING, at), _msg("a9", 400, 40, ts=at + 60)],
                 self.META, started=at)
        self.assertEqual(self.total(self.build(), "cline")[:3], (1500, 130, 700))

    def test_after_an_edited_message_the_sum_is_in_a_third_place(self):
        # The extension starts a session with a new id and copies what came before the edited message (SdkController.ts 1918).
        self.old_task("T1", self.OLD)
        at = T0 + 9 * DAY
        head = [_user("u1", ts=at), self.stamp("msg_1", at), _user("u2", WARNING, at)]
        self.sdk("T1", [*head, _msg("a9", 400, 40, ts=at + 60)], self.META, started=at)
        self.sdk("E1", [*head, _msg("b9", 500, 50, ts=at + 900)], {"title": "made up"}, started=at + 800)
        self.assertEqual(self.total(self.build(), "cline")[:3], (2000, 180, 700))

    def test_only_the_copy_of_the_sum_is_left(self):
        # The session of the old task was deleted; the one after the edited message still has the sum.
        self.old_task("T1", self.OLD)
        at = T0 + 9 * DAY
        self.sdk("E1", [_user("u1", ts=at), self.stamp("msg_1", at), _user("u2", WARNING, at), _msg("b9", 500, 50, ts=at + 900)],
                 {"title": "made up"}, started=at + 800)
        self.assertEqual(self.total(self.build(), "cline")[:3], (1600, 140, 700))

    def test_real_answer_of_another_session_with_the_counts_of_the_sum(self):
        self.old_task("T1", self.OLD)
        self.sdk("S1", [_msg("a9", 1100, 90, 700, 100, ts=T0 + DAY)])
        self.assertEqual(self.total(self.build(), "cline")[:3], (2200, 180, 1400))

    def test_old_task_that_ended_with_a_message_of_the_user(self):
        # The sum goes on the last answer, the warning to the end: what the user wrote last stands between them.
        self.old_task("T1", self.OLD)
        self.sdk("T1", [_user("u1"), self.stamp("n1", None), _user("u2"), _user("u3", WARNING)], self.META, started=T0 + 9 * DAY)
        self.assertEqual(self.total(self.build(), "cline")[:3], (1100, 90, 700))

    def test_old_task_whose_history_names_no_model(self):
        # Then the answer with the sum names neither a model nor the provider "unknown" (legacy-task-handling.ts line 166).
        self.old_task("T1", self.OLD, model=None)
        stamp = {k: v for k, v in self.stamp("n1", None).items() if k != "modelInfo"}
        self.sdk("T1", [_user("u1"), stamp, _user("u2", WARNING)], self.META, started=T0 + 9 * DAY)
        self.assertEqual(self.total(self.build(), "cline")[:3], (1100, 90, 700))

    def test_real_answer_before_the_warning_counts(self):
        # A task that is already in the newer store gets the warning after its real answers (sdk-task-history.ts line 609).
        self.old_task("T1", self.OLD)
        self.sdk("T1", [_user("u1"), _msg("a9", 400, 40, ts=T0 + 9 * DAY), _user("u2", WARNING)],
                 {"migratedFromLegacyTask": True}, started=T0 + 9 * DAY)
        self.assertEqual(self.total(self.build(), "cline")[:3], (1500, 130, 700))

    def test_old_task_that_names_no_provider_counts_through_its_sum(self):
        # Its requests are left out with a warning, so that the sum is the only copy that can count. Keep it that way.
        self.old_task("T1", self.OLD, provider=None)
        self.sdk("T1", [_user("u1"), self.stamp("n1", None), _user("u2", WARNING)], self.META, started=T0 + 9 * DAY)
        ir = self.build()
        self.assertEqual(self.total(ir, "cline"), (1100, 90, 700, 1))
        self.assertEqual(self.warnings(ir), [("cline", "modelInfo.providerId", "cache split unknown", 2, 390)])  # "at least"


class TestClineTraps(ClineCase):
    def test_restored_checkpoint_and_new_ids_of_tool_results(self):
        # Cline gives new ids to what has none and to the parts of split tool results, never to an answer with counts
        # (agent-message-codec.ts lines 27 and 100, session-data.ts line 80).
        def result(mid: str) -> dict:
            return {**_user(mid), "content": [{"type": "tool_result", "tool_use_id": "x", "name": "n", "content": "made up"}]}
        self.sdk("S1", [_user("u1"), A1, result("r1"), A2])
        self.sdk("S3", [_user("msg_new"), A1, result("r1_tool_x"), _msg("a4", 300, 30, ts=T0 + 5000)], started=T0 + 4000,
                 metadata={"fork": {"forkedFromSessionId": "S1", "forkedAt": self.iso(T0 + 4000), "source": "cli",
                                    "beforeRunCount": 2}})
        ir = self.build()
        self.assertEqual((self.total(ir, "cline"), self.warnings(ir)), ((2700, 260, 1700, 3), []))

    def test_import_of_a_codex_log_counts_only_at_its_source_also_after_an_edit(self):
        ts = self.iso(T0 - 5 * DAY)
        last = {"input_tokens": 5000, "cached_input_tokens": 4000, "output_tokens": 500, "reasoning_output_tokens": 0,
                "total_tokens": 5500}
        info = {"total_token_usage": last, "last_token_usage": last}
        rows = ({"type": "session_meta", "payload": {"id": "x", "cwd": "/work/c"}},
                {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": "/work/c"}},
                {"type": "event_msg", "payload": {"type": "token_count", "info": info}})
        self.put(self.home / ".codex/sessions/2025/12/27/rollout-x.jsonl",
                 "".join(json.dumps({"timestamp": ts, **r}) + "\n" for r in rows))
        old = _msg("n1", 5000, 500, 4000, ts=T0 - 5 * DAY, model="gpt-5.5", provider="openai-native")
        self.sdk("I1", [_user("n0", ts=T0 - 5 * DAY), old], started=T0 - 5 * DAY, metadata={
            "sessionHistoryOrigin": {"mode": "import", "trigger": "codex"},
            "importedFrom": {"tool": "codex", "sourceSessionId": "x", "sourcePath": "", "importedAt": self.iso(T0)}})
        # Editing a message starts a new session that does not say where its beginning came from (SdkController.ts line 1918).
        self.sdk("I2", [_user("n0", ts=T0 - 5 * DAY), old, _msg("a5", 300, 30, ts=T0 + 100)], {"title": "made up"},
                 started=T0 + 90)
        ir = self.build()
        self.assertEqual((self.total(ir, "codex")[:3], self.total(ir, "cline")), ((5000, 500, 4000), (300, 30, 0, 1)))

    def test_import_mark_that_is_only_in_the_write_ahead_log(self):
        self.sdk("I1", [_msg("n1", 5000, 500, ts=T0 - DAY), _msg("a1", 10, 1, ts=T0 + 60)], manifest=False)
        c = self.index()
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.execute("PRAGMA wal_autocheckpoint=0")
        c.execute("INSERT INTO sessions (session_id, metadata_json) VALUES ('I1', ?)", (json.dumps({
            "importedFrom": {"tool": "codex", "sourceSessionId": "x", "importedAt": self.iso(T0)}}),))
        c.commit()
        self.assertEqual(self.total(self.build(), "cline"), (10, 1, 0, 1))

    def test_counts_of_a_whole_run_on_its_last_answer(self):
        # Without counts per answer Cline writes the sum of the run on the last one: right total, too few calls.
        without = {k: v for k, v in A1.items() if k != "metrics"}
        self.sdk("S1", [_user("u1"), without, {**A2, "metrics": {**A2["metrics"], "inputTokens": 2400, "outputTokens": 230,
                                                                 "cacheReadTokens": 1700, "cacheWriteTokens": 100}}])
        self.assertEqual(self.total(self.build(), "cline"), (2400, 230, 1700, 1))


if __name__ == "__main__":
    unittest.main()
