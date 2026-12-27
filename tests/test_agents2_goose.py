"""Unit 2 (Goose): failing-first tests for Goose's `sessions.db`. Made-up logs only."""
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

from test_tb1_incremental import World
from tokenblame import cli, harvesters, log_format

DAY = 86400
T0 = 1796864400  # 2026-12-10T01:00:00Z in seconds
CREATED = "2026-12-10 01:00:00"  # SQLite writes UTC without a zone
CACHE_COLS = ("accumulated_cache_read_tokens", "accumulated_cache_write_tokens")


def _sql_time(sec: int) -> str:
    with contextlib.closing(sqlite3.connect(":memory:")) as c:
        return c.execute("SELECT datetime(?, 'unixepoch')", (sec,)).fetchone()[0]


def _init_goose_db(path: Path, *, ledger: bool = True, cache: bool = True, applied: int | None = None,
                   wal: bool = True) -> sqlite3.Connection:
    """`ledger=False`: before schema 15. `cache=False`: before schema 14. `applied`: when schema 15 was reached."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    extra = ", accumulated_cache_read_tokens INTEGER, accumulated_cache_write_tokens INTEGER" if cache else ""
    parent = ", parent_session_id TEXT" if ledger else ""
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, session_type TEXT, working_dir TEXT, created_at TIMESTAMP, "
                 "updated_at TIMESTAMP, provider_name TEXT, model_config_json TEXT, input_tokens INTEGER, "
                 "output_tokens INTEGER, total_tokens INTEGER, accumulated_input_tokens INTEGER, "
                 f"accumulated_output_tokens INTEGER, accumulated_total_tokens INTEGER{extra}{parent})")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content_json TEXT, "
                 "created_timestamp INTEGER, metadata_json TEXT)")
    if ledger:
        conn.execute("CREATE TABLE usage_ledger (id INTEGER PRIMARY KEY, session_id TEXT, created_timestamp INTEGER, "
                     "model TEXT, input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, "
                     "cache_read_tokens INTEGER, cache_write_tokens INTEGER, cost REAL, cost_source TEXT, "
                     "is_compaction INTEGER)")
    if applied is not None:
        conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TIMESTAMP)")
        conn.execute("INSERT INTO schema_version VALUES (15, ?)", (_sql_time(applied),))
    return conn


def _session(conn: sqlite3.Connection, sid: str, *, acc: tuple | None = None, created: int = T0,
             cwd: str = "/work/goose-app", provider: str | None = "anthropic", model: str | None = "claude-sonnet-4-6",
             parent: str | None = None, kind: str = "user") -> None:
    """`acc`: accumulated (input, cache read, cache write, output). The columns without the prefix are a trap."""
    row = {"id": sid, "session_type": kind, "working_dir": cwd, "created_at": _sql_time(created),
           "updated_at": _sql_time(created + 9 * DAY), "provider_name": provider,
           "model_config_json": json.dumps({"model_name": model, "context_limit": 200000}) if model else None,
           "input_tokens": 999999, "output_tokens": 999999, "total_tokens": 999999}
    if acc is not None:
        row |= {"accumulated_input_tokens": acc[0], "accumulated_output_tokens": acc[3],
                "accumulated_total_tokens": (acc[0] or 0) + (acc[3] or 0)}
        if any(r[1] == CACHE_COLS[0] for r in conn.execute("PRAGMA table_info(sessions)")):
            row |= dict(zip(CACHE_COLS, acc[1:3]))
    if parent:
        row["parent_session_id"] = parent
    conn.execute(f"INSERT INTO sessions ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))


def _call(conn: sqlite3.Connection, sid: str, inp, cr, cw, out, *, ts: int | None = T0 + 60,
          model: str | None = "claude-sonnet-4-6", source: str = "provider_reported", total=-1) -> None:
    total = (inp or 0) + (out or 0) if total == -1 else total
    conn.execute("INSERT INTO usage_ledger (session_id, created_timestamp, model, input_tokens, output_tokens, "
                 "total_tokens, cache_read_tokens, cache_write_tokens, cost, cost_source, is_compaction) "
                 "VALUES (?,?,?,?,?,?,?,?,0.5,?,0)", (sid, ts, model, inp, out, total, cr, cw, source))


def _message(conn: sqlite3.Connection, sid: str, ts: int) -> None:
    conn.execute("INSERT INTO messages (session_id, role, content_json, created_timestamp, metadata_json) "
                 "VALUES (?, 'assistant', '[]', ?, ?)",
                 (sid, ts, json.dumps({"usage": {"input_tokens": 777777, "output_tokens": 777777}})))


def _buckets(recs) -> tuple[int, int, int, int]:
    """(fresh, cache read, cache write, output) of the measured records."""
    ok = [r.buckets for r in recs if r.status == "MEASURED"]
    return (sum(b.uncached_input for b in ok), sum(b.cached_read for b in ok), sum(b.cache_write for b in ok),
            sum(b.visible_output + b.reasoning_output for b in ok))


class GooseCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name).resolve()
        self.db = self.dir / "goose" / "sessions" / "sessions.db"
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("GOOSE_", "CLINE_", "XDG_"))}
        env = mock.patch.dict(os.environ, {**clean, "TOKENBLAME_TZ": "UTC"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def read(self, conn: sqlite3.Connection | None = None):
        if conn is not None:
            conn.commit()
            conn.close()
        return harvesters.parse_goose_db(self.db)

    def warnings(self, recs) -> list[tuple[str, str, int, int]]:
        return [(w["field"], w["problem"], w["records"], w.get("tokens", -1)) for w in log_format.format_warnings(recs)]


class TestGooseReader(GooseCase):
    def test_ledger_is_the_source_and_input_contains_both_cache_parts(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(3000, 1500, 300, 260))  # equal to the ledger: nothing is older
        _call(c, "g1", 1000, 600, 100, 200)
        _call(c, "g1", 2000, 900, 200, 60, ts=T0 + DAY, model="")
        _message(c, "g1", T0 + 60)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (300 + 900, 1500, 300, 260))
        self.assertEqual([(r.day, r.model, r.request_count, r.cwd) for r in sorted(recs, key=lambda r: r.day)],
                         [("2026-12-10", "claude-sonnet-4-6", 1, "/work/goose-app"),
                          ("2026-12-11", "claude-sonnet-4-6", 1, "/work/goose-app")])
        self.assertEqual({r.provider for r in recs}, {"goose"})
        self.assertEqual(self.warnings(recs), [])

    def test_older_usage_per_bucket_and_never_below_zero(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(5000, 2000, 500, 700))
        _call(c, "g1", 1000, 600, 100, 200, ts=T0 + 5 * DAY)
        _session(c, "g2", acc=(100, 50, 0, 900))  # smaller than the ledger in three columns
        _call(c, "g2", 400, 80, 20, 300, ts=T0 + 5 * DAY)
        recs = self.read(c)
        g1, g2 = ([r for r in recs if r.session_id == s] for s in ("g1", "g2"))
        self.assertEqual(_buckets(g1), (5000 - 2500, 2000, 500, 700))
        self.assertEqual(_buckets(g2), (300, 80, 20, 900))
        self.assertEqual(sorted(r.day for r in g1), ["2026-12-10", "2026-12-15"])  # the older part: day of the start

    def test_older_usage_is_split_after_the_subtraction(self):
        # Input 1000 in all, 600 of it in the ledger. Subtracting fresh parts would give 1400.
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(1000, 0, 0, 10))
        _call(c, "g1", 600, 400, 0, 10)
        self.assertEqual(_buckets(self.read(c)), (200 + 400, 400, 0, 10))

    def test_carried_forward_row_gives_the_same_numbers_as_the_remainder_before_it(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(5000, 2000, 500, 700))
        c.commit()
        before = self.read()
        _call(c, "g1", 5000, 2000, 500, 700, ts=T0 + 8 * DAY, model=None, source="carried_forward")
        after = self.read(c)
        self.assertEqual(_buckets(before), (2500, 2000, 500, 700))
        self.assertEqual([(r.day, r.model, _buckets([r])) for r in after], [(r.day, r.model, _buckets([r])) for r in before])
        self.assertEqual(after[0].day, "2026-12-10")

    def test_older_usage_gets_no_model_when_the_session_used_several(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(900, 0, 0, 90), model="gpt-5.5")
        _call(c, "g1", 400, 0, 0, 40, model="claude-sonnet-4-6")
        self.assertEqual({(r.model, r.buckets.uncached_input) for r in self.read(c)},
                         {("claude-sonnet-4-6", 400), ("goose-unknown", 500)})

    def test_sub_agents_count_once_under_their_parent(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(100, 0, 0, 10))
        _call(c, "g1", 100, 0, 0, 10)
        _session(c, "g1-sub", acc=(70, 0, 0, 7), parent="g1", kind="sub_agent", cwd="")
        _call(c, "g1-sub", 70, 0, 0, 7)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (170, 0, 0, 17))
        sub = next(r for r in recs if r.session_id == "g1-sub")
        self.assertEqual((sub.is_sidechain, sub.parent_session_id, sub.cwd), (True, "g1", "/work/goose-app"))

    def test_database_without_ledger_counts_the_accumulated_totals(self):
        c = _init_goose_db(self.db, ledger=False)
        _session(c, "g1", acc=(5000, 2000, 500, 700))
        _session(c, "never-used")
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (2500, 2000, 500, 700))
        self.assertEqual({r.session_id for r in recs}, {"g1"})

    def test_without_cache_columns_the_split_is_marked_and_not_shown_as_zero(self):
        c = _init_goose_db(self.db, ledger=False, cache=False)
        _session(c, "g1", acc=(5000, None, None, 700))
        recs = self.read(c)
        self.assertEqual([(r.session_id, r.status) for r in recs], [("g1", log_format.NOT_READ)])
        self.assertEqual(self.warnings(recs), [("accumulated_cache_read_tokens", log_format.SPLIT_UNKNOWN, 1, 5700)])

    def test_older_usage_without_recorded_cache_is_marked_and_the_ledger_still_counts(self):
        c = _init_goose_db(self.db)
        _session(c, "rest", acc=(5000, None, None, 700))
        _call(c, "rest", 1000, 600, 100, 200)
        _session(c, "carried", acc=(5000, 600, 100, 700))
        _call(c, "carried", 4000, None, None, 500, model=None, source="carried_forward")
        _call(c, "carried", 1000, 600, 100, 200)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (600, 1200, 200, 400))
        self.assertEqual(sum(w[3] for w in self.warnings(recs)), 4500 + 4500)
        self.assertEqual({w[1] for w in self.warnings(recs)}, {log_format.SPLIT_UNKNOWN})

    def test_null_counts(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(500, None, None, 60))
        _call(c, "g1", 500, None, None, 60)            # the provider reported no cache part
        _call(c, "g1", None, 10, 0, 5, ts=T0 + 90)     # unreadable: only this call is left out
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (500, 0, 0, 60))
        self.assertEqual([w[:3] for w in self.warnings(recs)], [("input_tokens", log_format.MISSING, 1)])

    def test_older_usage_beside_an_unreadable_call_is_not_counted(self):
        c = _init_goose_db(self.db)
        _session(c, "g1", acc=(900, 0, 0, 90))  # 500 more than the ledger, or is that the unreadable call?
        _call(c, "g1", 400, 0, 0, 40)
        _call(c, "g1", None, 0, 0, 50)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (400, 0, 0, 40))
        self.assertEqual([w[:3] for w in self.warnings(recs)], [("input_tokens", log_format.MISSING, 2)])

    def test_input_smaller_than_its_cache_parts_is_marked(self):
        c = _init_goose_db(self.db)
        _session(c, "g1")
        _call(c, "g1", 100, 900, 50, 20)
        _call(c, "g1", 1000, 900, 50, 20)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (50, 900, 50, 20))
        self.assertEqual([w[:3] for w in self.warnings(recs)], [("input_tokens", log_format.SPLIT_UNKNOWN, 1)])

    def test_total_larger_than_input_and_output_is_named_and_counted(self):
        c = _init_goose_db(self.db)
        _session(c, "g1")
        _call(c, "g1", 100, 0, 0, 20, total=170)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (100, 0, 0, 20))
        self.assertEqual([w[:3] for w in self.warnings(recs)], [("total_tokens", log_format.TOTAL_LARGER, 1)])

    def test_imported_totals_are_marked_and_own_calls_count(self):
        c = _init_goose_db(self.db, applied=T0)
        _session(c, "import-new", acc=(9000, 4000, 0, 800), created=T0 + DAY)  # nothing in it can be older than the ledger
        _session(c, "import-used", acc=(9100, 4000, 0, 810), created=T0 + DAY)
        _call(c, "import-used", 9000, 4000, 0, 800, ts=T0 + 2 * DAY, model=None, source="carried_forward")
        _call(c, "import-used", 100, 0, 0, 10, ts=T0 + 2 * DAY)
        _session(c, "import-old", acc=(600, 100, 0, 60), created=T0 - DAY)
        _message(c, "import-old", T0 - 30 * DAY)  # older than its own session
        _session(c, "own-old", acc=(300, 100, 0, 30), created=T0 - DAY)
        _message(c, "own-old", T0 - DAY + 5)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (100 + 200, 100, 0, 10 + 30))
        self.assertEqual({r.session_id for r in recs if r.status != "MEASURED"}, {"import-new", "import-used", "import-old"})
        self.assertEqual(self.warnings(recs), [("import", log_format.ELSEWHERE, 3, 9800 + 9800 + 660)])

    def test_start_of_the_ledger_without_a_version_table_is_its_first_row(self):
        c = _init_goose_db(self.db)
        _session(c, "first")
        _call(c, "first", 10, 0, 0, 1, ts=T0)
        _session(c, "import", acc=(9000, 0, 0, 800), created=T0 + DAY)
        self.assertEqual(_buckets(self.read(c)), (10, 0, 0, 1))

    def test_sessions_that_run_another_command_line_agent_are_marked(self):
        c = _init_goose_db(self.db)
        for n, prov in enumerate(("claude_code", "claude-code", "Codex", "gemini-cli", "claude-acp")):
            _session(c, f"cli-{n}", acc=(150, 0, 0, 15), provider=prov)
            _call(c, f"cli-{n}", 100, 0, 0, 10)
        _session(c, "cli-0-sub", provider=None, parent="cli-0", kind="sub_agent")
        _call(c, "cli-0-sub", 100, 0, 0, 10)
        for prov in ("chatgpt_codex", "openai", "google", None):
            _session(c, f"api-{prov}", provider=prov)
            _call(c, f"api-{prov}", 1, 0, 0, 1)
        recs = self.read(c)
        self.assertEqual(_buckets(recs), (4, 0, 0, 4))
        self.assertEqual(self.warnings(recs), [("provider_name", log_format.ELSEWHERE, 11, 6 * 110 + 5 * 55)])

    def test_place_of_the_database(self):
        home = self.dir / "home"
        with mock.patch.object(Path, "home", return_value=home):
            std = home / ".local" / "share" / "goose" / "sessions" / "sessions.db"
            self.assertEqual(harvesters._goose_db_path(), std)
            block = home / "Library" / "Application Support" / "Block" / "goose" / "sessions" / "sessions.db"
            block.parent.mkdir(parents=True)
            block.write_bytes(b"")
            self.assertEqual(harvesters._goose_db_path(), block)
            std.parent.mkdir(parents=True)
            std.write_bytes(b"")
            self.assertEqual(harvesters._goose_db_path(), std)
            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(self.dir / "xdg")}):
                (self.dir / "xdg" / "goose" / "sessions").mkdir(parents=True)
                (self.dir / "xdg" / "goose" / "sessions" / "sessions.db").write_bytes(b"")
                self.assertEqual(harvesters._goose_db_path(), self.dir / "xdg" / "goose" / "sessions" / "sessions.db")
            with mock.patch.dict(os.environ, {"GOOSE_PATH_ROOT": str(self.dir / "root")}):
                self.assertEqual(harvesters._goose_db_path(), self.dir / "root" / "data" / "sessions" / "sessions.db")
            with mock.patch.dict(os.environ, {"GOOSE_PATH_ROOT": "not/absolute"}):
                self.assertEqual(harvesters._goose_db_path(), std)

    def test_missing_unreadable_and_unknown_database(self):
        self.assertEqual(harvesters.parse_goose_db(self.db), [])
        self.db.parent.mkdir(parents=True)
        self.db.write_bytes(b"this is not a database" * 100)
        self.assertEqual([w[1] for w in self.warnings(self.read())], [log_format.UNREADABLE])
        self.db.unlink()
        with contextlib.closing(sqlite3.connect(self.db)) as c:
            c.execute("CREATE TABLE other (x)")
            c.commit()
        self.assertEqual([w[:2] for w in self.warnings(self.read())], [("sessions", log_format.MISSING)])
        self.db.unlink()
        c = _init_goose_db(self.db)
        _session(c, "g1")
        c.execute("ALTER TABLE usage_ledger RENAME COLUMN output_tokens TO generated")
        self.assertEqual([w[:2] for w in self.warnings(self.read(c))], [("output_tokens", log_format.MISSING)])

    def test_one_text_that_is_not_utf8_does_not_hide_the_other_sessions(self):
        c = _init_goose_db(self.db)
        for sid in ("g1", "g2"):
            _session(c, sid)
            _call(c, sid, 100, 0, 0, 10)
        c.execute("UPDATE sessions SET working_dir = CAST(x'2f77ff' AS TEXT) WHERE id = 'g1'")
        recs = self.read(c)
        self.assertEqual((_buckets(recs), self.warnings(recs)), ((200, 0, 0, 20), []))

    def test_changed_write_ahead_log_reaches_the_cache(self):
        cache = self.dir / "cache.sqlite"
        c = _init_goose_db(self.db)
        c.execute("PRAGMA wal_autocheckpoint=0")
        _session(c, "g1")
        _call(c, "g1", 100, 0, 0, 10)
        c.commit()
        self.addCleanup(c.close)

        def fresh() -> int:
            return _buckets(harvesters.harvest_all(cache, use_default_roots=False, goose_db=self.db)[0])[0]
        self.assertEqual(fresh(), 100)
        with mock.patch.object(harvesters, "parse_goose_db", side_effect=AssertionError("expected the cache")):
            self.assertEqual(fresh(), 100)
        _call(c, "g1", 50, 0, 0, 5)
        c.commit()
        self.assertEqual(fresh(), 150)


class TestGooseBuild(unittest.TestCase):
    def test_build_pages_and_warnings(self):
        w = World(self)
        db = w.home / ".local" / "share" / "goose" / "sessions" / "sessions.db"
        c = _init_goose_db(db, wal=False)
        _session(c, "g-build", cwd=str(w.repos[0]))
        _call(c, "g-build", 1000, 600, 100, 200)
        _session(c, "g-cli", provider="claude-code")
        _call(c, "g-cli", 5000, 0, 0, 500)
        c.commit()
        c.close()
        before = sorted(p.name for p in db.parent.iterdir())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
        self.assertEqual(sorted(p.name for p in db.parent.iterdir()), before)
        ir = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertEqual(ir["totals"]["measured_buckets"]["total_measured_tokens"], 1200)
        self.assertIn("5,500 tokens", out.getvalue())
        self.assertIn("another agent", out.getvalue())
        self.assertNotIn("changed log format", out.getvalue())
        line = next(ln for ln in out.getvalue().splitlines() if "goose: reasoning_output is not recorded" in ln)
        self.assertNotIn("counted as 0", line)  # it is part of the output, which is counted
        self.assertIn("part of the output", line)
        self.assertEqual([m["provider"] for m in ir["models"]], ["goose"])
        sh = json.loads((w.out / "shareable-ir.json").read_text(encoding="utf-8"))
        self.assertEqual([m["provider"] for m in sh["models"]], ["goose"])
        self.assertEqual(sh["harvest_stats"]["goose_sessions"], 2)
        self.assertIn('data-provider="goose"', (w.out / "observatory.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
