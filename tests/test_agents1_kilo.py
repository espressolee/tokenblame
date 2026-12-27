"""Unit 1 (Kilo CLI): failing-first tests for Kilo CLI SQLite harvesting (extending OpenCode reader). Made-up logs."""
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

T0 = 1796864400000  # 2026-12-10T01:00:00Z in ms


def _init_kilo_db(path: Path, *, wal: bool = True) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT)")
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, "
        "path TEXT, title TEXT, version TEXT, cost REAL, tokens_input INTEGER, tokens_output INTEGER, "
        "tokens_reasoning INTEGER, tokens_cache_read INTEGER, tokens_cache_write INTEGER, "
        "time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, "
        "time_updated INTEGER, data TEXT)"
    )
    conn.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, time_created INTEGER, "
        "time_updated INTEGER, data TEXT)"
    )
    return conn


def _add_session(conn: sqlite3.Connection, sid: str, *, cwd: str = "/work/kilo-app", parent: str | None = None,
                 created: int = T0, version: str = "7.11.3", cost: float = 0.0, proj: str = "p1") -> None:
    conn.execute(
        "INSERT INTO session VALUES (?,?,?,?,?,?,?, ?,999999,999999,999999,999999,999999, ?,?)",
        (sid, proj, parent, cwd, cwd, "demo", version, cost, created, created),
    )


def _add_msg(conn: sqlite3.Connection, mid: str, sid: str, *, model: str = "claude-sonnet-4-6",
             created: int = T0 + 1000, completed: int = T0 + 2000, tokens: dict | None = None,
             cost: float = 0.0, role: str = "assistant", cwd: str | None = None, gen_id: str | None = None) -> None:
    data: dict = {
        "role": role,
        "modelID": model,
        "providerID": "kilo",
        "cost": cost,
        "time": {"created": created, "completed": completed},
    }
    if tokens is not None:
        data["tokens"] = tokens
    if cwd is not None:
        data["path"] = {"cwd": cwd, "root": cwd}
    if gen_id is not None:
        data["generationID"] = gen_id
    conn.execute("INSERT INTO message VALUES (?,?,?,?,?)", (mid, sid, created, completed, json.dumps(data)))


def _add_step(conn: sqlite3.Connection, pid: str, mid: str, sid: str, tokens: dict, *,
              col_created: int = T0 + 1500, part_time: dict | None = None, model: str | None = None,
              cost: float = 0.01, gen_id: str | None = None) -> None:
    data: dict = {"type": "step-finish", "tokens": tokens, "cost": cost}
    if part_time is not None:
        data["time"] = part_time
    if model is not None:
        data["model"] = {"modelID": model, "providerID": "kilo"}
    if gen_id is not None:
        data["generationID"] = gen_id
    conn.execute("INSERT INTO part VALUES (?,?,?,?,?,?)", (pid, mid, sid, col_created, col_created, json.dumps(data)))


class TestKiloHarvester(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.db = Path(self.td.name).resolve() / "kilo.db"
        self.cache = Path(self.td.name).resolve() / "cache.sqlite"
        self.env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_step_finish_parts_are_source_five_fields_added_and_routed_model_wins(self):
        conn = _init_kilo_db(self.db)
        _add_session(conn, "k-s1")
        # message.data.tokens holds ONLY the last step (200/40); step-finish has TWO steps (routed models).
        s1_tok = {"input": 300, "output": 50, "reasoning": 20, "cache": {"read": 1000, "write": 40}}
        s2_tok = {"input": 200, "output": 40, "reasoning": 10, "cache": {"read": 500, "write": 10}}
        _add_msg(conn, "m1", "k-s1", model="kilo-auto/frontier", tokens=s2_tok)
        _add_step(conn, "p1", "m1", "k-s1", s1_tok, part_time={"start": T0 + 1000, "end": T0 + 1500},
                  model="claude-sonnet-4-6")
        _add_step(conn, "p2", "m1", "k-s1", s2_tok, part_time={"start": T0 + 1500, "end": T0 + 2000},
                  model="gpt-5.4")
        # Message with no step-finish parts falls back to message.data.tokens.
        fb_tok = {"input": 100, "output": 25, "reasoning": 5, "cache": {"read": 80, "write": 15}}
        _add_msg(conn, "m2", "k-s1", model="claude-sonnet-4-6", created=T0 + 3000, completed=T0 + 3500, tokens=fb_tok)
        # Secondary legacy table must NOT be summed alongside session/message/part.
        conn.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT, parent_id TEXT, version TEXT, time_created INTEGER)")
        conn.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER, time_created INTEGER, data TEXT)")
        conn.execute("CREATE TABLE session_part (message_id TEXT, type TEXT, ordinal INTEGER, data TEXT)")
        conn.execute("INSERT INTO session_v2 VALUES ('dup','/work','', '7.11.3', ?)", (T0,))
        conn.execute("INSERT INTO session_message VALUES ('dm','dup','assistant',1,?,?)",
                     (T0, json.dumps({"modelID": "gpt-5.4", "tokens": s1_tok, "time": {"created": T0, "completed": T0}})))
        conn.commit()
        conn.close()

        recs, stats = harvesters.harvest_all(self.cache, use_default_roots=False, kilo_db=self.db)
        by_model = {r.model: r for r in recs}
        self.assertEqual(set(by_model), {"claude-sonnet-4-6", "gpt-5.4"})
        cs = by_model["claude-sonnet-4-6"]
        self.assertEqual((cs.provider, cs.request_count), ("kilo", 2))
        self.assertEqual((cs.buckets.uncached_input, cs.buckets.cache_write, cs.buckets.cached_read,
                          cs.buckets.visible_output, cs.buckets.reasoning_output), (400, 55, 1080, 75, 25))
        self.assertEqual(cs.buckets.total_measured_tokens, 400 + 55 + 1080 + 75 + 25)
        gp = by_model["gpt-5.4"]
        self.assertEqual((gp.request_count, gp.buckets.uncached_input, gp.buckets.visible_output,
                          gp.buckets.reasoning_output), (1, 200, 40, 10))
        self.assertEqual(stats["kilo_sessions"], 1)

    def test_fork_copies_counted_once_and_copy_time_does_not_move_day(self):
        conn = _init_kilo_db(self.db)
        _add_session(conn, "k-orig", created=T0)
        tok1 = {"input": 500, "output": 80, "reasoning": 20, "cache": {"read": 200, "write": 30}}
        tok2 = {"input": 300, "output": 60, "reasoning": 0, "cache": {"read": 100, "write": 0}}
        _add_msg(conn, "m1", "k-orig", created=T0 + 1000, completed=T0 + 2000, tokens=tok1, cost=0.05)
        _add_step(conn, "p1", "m1", "k-orig", tok1, col_created=T0 + 1500,
                  part_time={"start": T0 + 1000, "end": T0 + 2000}, cost=0.05)
        # Fork 2 days later: new IDs, cost=0, part.time_created is copy day (+2d), data.time unchanged.
        t_fork = T0 + 2 * 86400 * 1000
        _add_session(conn, "k-fork", created=t_fork)
        _add_msg(conn, "m1-copy", "k-fork", created=T0 + 1000, completed=T0 + 2000, tokens=tok1, cost=0.0)
        _add_step(conn, "p1-copy", "m1-copy", "k-fork", tok1, col_created=t_fork,
                  part_time={"start": T0 + 1000, "end": T0 + 2000}, cost=0.0)
        # New message after fork: must count on fork day.
        _add_msg(conn, "m2-new", "k-fork", created=t_fork + 1000, completed=t_fork + 2000, tokens=tok2, cost=0.02)
        _add_step(conn, "p2-new", "m2-new", "k-fork", tok2, col_created=t_fork + 2000,
                  part_time={"start": t_fork + 1000, "end": t_fork + 2000}, cost=0.02)
        conn.commit()
        conn.close()

        recs = harvesters.parse_kilo_db(self.db)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"k-orig", "k-fork"})
        self.assertEqual((by_sid["k-orig"].request_count, by_sid["k-orig"].buckets.uncached_input), (1, 500))
        self.assertEqual((by_sid["k-fork"].request_count, by_sid["k-fork"].buckets.uncached_input), (1, 300))

        # Now delete the original session: fork's copied step must NOT be lost, AND its day stays original day (not copy day).
        conn = sqlite3.connect(str(self.db))
        conn.execute("DELETE FROM part WHERE session_id = 'k-orig'")
        conn.execute("DELETE FROM message WHERE session_id = 'k-orig'")
        conn.execute("DELETE FROM session WHERE id = 'k-orig'")
        conn.commit()
        conn.close()
        recs2 = harvesters.parse_kilo_db(self.db)
        by_day = {r.day: r for r in recs2}
        self.assertEqual(set(by_day), {"2026-12-10", "2026-12-12"})
        self.assertEqual(by_day["2026-12-10"].buckets.uncached_input, 500)
        self.assertEqual(by_day["2026-12-12"].buckets.uncached_input, 300)

    def test_generation_id_dedup_catches_cloud_import_copy(self):
        conn = _init_kilo_db(self.db)
        tok = {"input": 400, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        # Same session.time_created (cloud import preserves it), but same generationID.
        _add_session(conn, "k-local", created=T0)
        _add_msg(conn, "m1", "k-local", created=T0 + 1000, completed=T0 + 2000, tokens=tok)
        _add_step(conn, "p1", "m1", "k-local", tok, gen_id="gen-abc-1")
        _add_session(conn, "k-cloud", created=T0)
        _add_msg(conn, "m2", "k-cloud", created=T0 + 1000, completed=T0 + 2000, tokens=tok)
        _add_step(conn, "p2", "m2", "k-cloud", tok, gen_id="gen-abc-1")
        conn.commit()
        conn.close()
        recs = harvesters.parse_kilo_db(self.db)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].buckets.uncached_input, 400)

    def test_subagent_cost_not_added_twice(self):
        conn = _init_kilo_db(self.db)
        tok = {"input": 1_000_000, "output": 100_000, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        # claude-sonnet-4-6 rate card: $3/1M in + $15/1M out => $4.50 per session; parent message.cost has 9.0 (includes child!).
        _add_session(conn, "k-parent", created=T0, cost=9.0)
        _add_msg(conn, "mp", "k-parent", model="claude-sonnet-4-6", created=T0 + 1000, completed=T0 + 5000,
                 tokens=tok, cost=9.0)
        _add_step(conn, "pp", "mp", "k-parent", tok, part_time={"start": T0 + 1000, "end": T0 + 2000}, cost=4.5)
        _add_session(conn, "k-child", parent="k-parent", created=T0 + 2000, cost=4.5)
        _add_msg(conn, "mc", "k-child", model="claude-sonnet-4-6", created=T0 + 2500, completed=T0 + 4000,
                 tokens=tok, cost=4.5)
        _add_step(conn, "pc", "mc", "k-child", tok, part_time={"start": T0 + 2500, "end": T0 + 4000}, cost=4.5)
        conn.commit()
        conn.close()

        recs = harvesters.parse_kilo_db(self.db)
        by_sid = {r.session_id: r for r in recs}
        self.assertFalse(by_sid["k-parent"].is_sidechain)
        self.assertTrue(by_sid["k-child"].is_sidechain)
        self.assertEqual(by_sid["k-child"].parent_session_id, "k-parent")
        total_cost = sum(r.session_cost_usd() or 0.0 for r in recs)
        self.assertAlmostEqual(total_cost, 9.0, places=4)

    def test_xdg_data_home_and_kilo_db_env_move_file(self):
        w = World(self)
        tok = {"input": 111, "output": 22, "reasoning": 0, "cache": {"read": 0, "write": 0}}

        def seed(dbp: Path, sid: str) -> None:
            c = _init_kilo_db(dbp, wal=False)
            _add_session(c, sid, cwd=str(w.repos[0]))
            _add_msg(c, f"m-{sid}", sid, tokens=tok)
            _add_step(c, f"p-{sid}", f"m-{sid}", sid, tok)
            c.commit()
            c.close()

        # 1) XDG_DATA_HOME
        xdg = w.home / "xdg-data"
        seed(xdg / "kilo" / "kilo.db", "k-xdg")
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg)}):
            recs, _ = harvesters.harvest_all(w.home / "c1.sqlite", use_default_roots=True)
        self.assertEqual([r.session_id for r in recs if r.provider == "kilo"], ["k-xdg"])

        # 2) KILO_DB as relative filename inside XDG_DATA_HOME/kilo/
        seed(xdg / "kilo" / "kilo-beta.db", "k-rel")
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg), "KILO_DB": "kilo-beta.db"}):
            recs, _ = harvesters.harvest_all(w.home / "c2.sqlite", use_default_roots=True)
        self.assertEqual([r.session_id for r in recs if r.provider == "kilo"], ["k-rel"])

        # 3) KILO_DB as absolute path
        abs_db = w.home / "elsewhere" / "custom-kilo.db"
        seed(abs_db, "k-abs")
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(xdg), "KILO_DB": str(abs_db)}):
            recs, _ = harvesters.harvest_all(w.home / "c3.sqlite", use_default_roots=True)
        self.assertEqual([r.session_id for r in recs if r.provider == "kilo"], ["k-abs"])

    def test_missing_corrupt_and_unknown_schema(self):
        self.assertEqual(harvesters.parse_kilo_db(self.db), [])
        # Corrupt DB -> NOT_READ warning, does not raise
        self.db.write_bytes(b"corrupt")
        recs = harvesters.parse_kilo_db(self.db)
        warns = log_format.format_warnings(recs)
        self.assertEqual(len(warns), 1)
        self.assertEqual((warns[0]["agent"], warns[0]["sessions_not_measured"]), ("kilo", 1))
        self.assertEqual(recs[0].status, log_format.NOT_READ)
        self.db.unlink()
        # Unknown SQLite schema -> named as unread, not silently 0
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE kilo_v9 (id TEXT, payload TEXT)")
        conn.execute("INSERT INTO kilo_v9 VALUES ('x', '{\"tokens\": 10}')")
        conn.commit()
        conn.close()
        recs = harvesters.parse_kilo_db(self.db)
        warns = log_format.format_warnings(recs)
        self.assertEqual(len(warns), 1)
        self.assertEqual((warns[0]["agent"], warns[0]["sessions_not_measured"]), ("kilo", 1))
        self.assertEqual(recs[0].status, log_format.NOT_READ)

    def test_unreadable_missing_table_column_and_locked_warn_not_read(self):
        # 1) Missing table (`part` absent)
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE session (id TEXT, directory TEXT, parent_id TEXT)")
        conn.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
        conn.commit()
        conn.close()
        recs = harvesters.parse_kilo_db(self.db)
        warns = log_format.format_warnings(recs)
        self.assertEqual([(w["agent"], w["sessions_not_measured"]) for w in warns], [("kilo", 1)])
        self.assertEqual(recs[0].status, log_format.NOT_READ)
        self.db.unlink()

        # 2) Missing required column (`message.data` absent)
        conn = sqlite3.connect(str(self.db))
        conn.execute("CREATE TABLE session (id TEXT, directory TEXT, parent_id TEXT)")
        conn.execute("CREATE TABLE message (id TEXT, session_id TEXT, time_created INTEGER)")
        conn.execute("CREATE TABLE part (id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, data TEXT)")
        conn.commit()
        conn.close()
        recs = harvesters.parse_kilo_db(self.db)
        warns = log_format.format_warnings(recs)
        self.assertEqual([(w["agent"], w["sessions_not_measured"]) for w in warns], [("kilo", 1)])
        self.assertEqual(recs[0].status, log_format.NOT_READ)
        self.db.unlink()

        # 3) Locked database during build -> NOT_READ warning, build still succeeds, next unlocked run reads cleanly
        w = World(self)
        db = w.home / ".local" / "share" / "kilo" / "kilo.db"
        conn = _init_kilo_db(db, wal=False)
        tok = {"input": 250, "output": 50, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        _add_session(conn, "k-lock", cwd=str(w.repos[0]))
        _add_msg(conn, "m1", "k-lock", tokens=tok)
        _add_step(conn, "p1", "m1", "k-lock", tok)
        conn.commit()
        conn.close()
        with mock.patch.object(harvesters, "_sqlite_snapshot", side_effect=sqlite3.OperationalError("database is locked")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        ir_locked = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        warns = ir_locked["totals"].get("format_warnings") or []
        self.assertEqual([(f["agent"], f["sessions_not_measured"]) for f in warns], [("kilo", 1)])
        # After lock clears (mtime/size unchanged), next build recovers and measures the DB cleanly.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        ir_ok = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertNotIn("format_warnings", ir_ok["totals"])
        self.assertEqual(ir_ok["totals"]["measured_buckets"]["uncached_input"], 250)

    def test_build_incremental_and_shareable(self):
        w = World(self)
        db = w.home / ".local" / "share" / "kilo" / "kilo.db"
        conn = _init_kilo_db(db)
        tok = {"input": 700, "output": 100, "reasoning": 25, "cache": {"read": 300, "write": 50}}
        _add_session(conn, "k-b1", cwd=str(w.repos[0]))
        _add_msg(conn, "m1", "k-b1", model="claude-sonnet-4-6", tokens=tok)
        _add_step(conn, "p1", "m1", "k-b1", tok)
        conn.commit()
        conn.close()
        before = sorted(p.name for p in db.parent.iterdir())
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
            ir1 = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
            ir2 = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(p.name for p in db.parent.iterdir()), before)
        self.assertEqual(ir1["totals"]["measured_buckets"], ir2["totals"]["measured_buckets"])
        self.assertEqual(ir1["totals"]["measured_buckets"]["uncached_input"], 700)
        sh = json.loads((w.out / "shareable-ir.json").read_text(encoding="utf-8"))
        self.assertEqual([m["provider"] for m in sh["models"]], ["kilo"])
        self.assertIn('data-provider="kilo"', (w.out / "observatory.html").read_text(encoding="utf-8"))

    def test_database_cache_covers_wal_size_and_mtime(self):
        # Point 6: verify source cache hits on unchanged WAL DB and invalidates when only -wal changes.
        conn = _init_kilo_db(self.db, wal=True)
        conn.execute("PRAGMA wal_autocheckpoint=0")
        tok1 = {"input": 200, "output": 40, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        tok2 = {"input": 300, "output": 60, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        _add_session(conn, "k-wal-1")
        _add_msg(conn, "m1", "k-wal-1", tokens=tok1)
        _add_step(conn, "p1", "m1", "k-wal-1", tok1)
        conn.commit()
        # Keep reader connection open so SQLite keeps new writes in -wal without checkpointing main DB file.
        reader = sqlite3.connect(str(self.db))
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM session").fetchone()

        recs1, _ = harvesters.harvest_all(self.cache, use_default_roots=False, kilo_db=self.db)
        self.assertEqual([r.session_id for r in recs1], ["k-wal-1"])
        # Unchanged DB + -wal -> must serve from source cache without re-parsing.
        with mock.patch.object(harvesters, "parse_kilo_db", side_effect=AssertionError("expected cache hit")):
            recs_cached, _ = harvesters.harvest_all(self.cache, use_default_roots=False, kilo_db=self.db)
        self.assertEqual([r.session_id for r in recs_cached], ["k-wal-1"])

        # Append a second session into -wal only (main DB file size/mtime untouched).
        db_stat_before = (self.db.stat().st_size, self.db.stat().st_mtime_ns)
        _add_session(conn, "k-wal-2", created=T0 + 5000)
        _add_msg(conn, "m2", "k-wal-2", created=T0 + 6000, completed=T0 + 7000, tokens=tok2)
        _add_step(conn, "p2", "m2", "k-wal-2", tok2)
        conn.commit()
        conn.close()
        self.assertEqual((self.db.stat().st_size, self.db.stat().st_mtime_ns), db_stat_before)
        self.assertTrue(self.db.with_name(self.db.name + "-wal").stat().st_size > 0)

        recs2, _ = harvesters.harvest_all(self.cache, use_default_roots=False, kilo_db=self.db)
        self.assertEqual(sorted(r.session_id for r in recs2), ["k-wal-1", "k-wal-2"])
        self.assertEqual(sum(r.buckets.uncached_input for r in recs2), 500)


if __name__ == "__main__":
    unittest.main()
