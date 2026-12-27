"""Point 3: verify whether parse_opencode_db counts forked sessions twice, and test the repair."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from test_tb1_incremental import World
from tokenblame import cli, harvesters, log_format
from tokenblame.harvesters import parse_opencode_db

T0 = 1796864400000  # 2026-12-10T01:00:00Z in ms


def _create_opencode_fork_db(path: Path, *, include_original: bool = True) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, "
        "directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, "
        "time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    conn.execute(
        "CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, "
        "call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
    )
    orig_msg = {
        "model": {"id": "demo-oc-model", "providerID": "demo"},
        "tokens": {"input": 1000, "output": 200, "reasoning": 50, "cache": {"read": 400, "write": 20}},
        "time": {"created": T0 + 1000, "completed": T0 + 2000},
    }
    post_fork_msg = {
        "model": {"id": "demo-oc-model", "providerID": "demo"},
        "tokens": {"input": 500, "output": 100, "reasoning": 10, "cache": {"read": 300, "write": 0}},
        "time": {"created": T0 + 61000, "completed": T0 + 62000},
    }
    if include_original:
        conn.execute(
            "INSERT INTO session_v2 VALUES ('ses_orig','p','', '/work/demo-app','orig',?,?)",
            (T0, T0 + 2000),
        )
        conn.execute(
            "INSERT INTO session_message VALUES ('m_orig_1','ses_orig','assistant',1,?,?,?)",
            (T0 + 1000, T0 + 2000, json.dumps(orig_msg)),
        )
        conn.execute(
            "INSERT INTO session_part VALUES ('m_orig_1','ses_orig',0,'tool','c1',?,?,?)",
            (T0 + 1000, T0 + 1500, json.dumps({
                "type": "tool", "name": "shell",
                "state": {"status": "completed", "input": {"command": "pytest -q"}},
            })),
        )
    # Fork created 60s later: copied message gets a new id (m_fork_copy) with identical data.tokens and data.time.
    t_fork = T0 + 60000
    conn.execute(
        "INSERT INTO session_v2 VALUES ('ses_fork','p','', '/work/demo-app','fork',?,?)",
        (t_fork, T0 + 62000),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('m_fork_copy','ses_fork','assistant',1,?,?,?)",
        (T0 + 1000, T0 + 2000, json.dumps(orig_msg)),
    )
    conn.execute(
        "INSERT INTO session_part VALUES ('m_fork_copy','ses_fork',0,'tool','c1_copy',?,?,?)",
        (t_fork, t_fork, json.dumps({
            "type": "tool", "name": "shell",
            "state": {"status": "completed", "input": {"command": "pytest -q"}},
        })),
    )
    conn.execute(
        "INSERT INTO session_message VALUES ('m_fork_new','ses_fork','assistant',2,?,?,?)",
        (T0 + 61000, T0 + 62000, json.dumps(post_fork_msg)),
    )
    conn.commit()
    conn.close()


class TestOpenCodeForkDedup(unittest.TestCase):
    def test_fork_copies_are_counted_once(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            _create_opencode_fork_db(db, include_original=True)
            recs = parse_opencode_db(db)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"ses_orig", "ses_fork"})
        self.assertEqual(by_sid["ses_orig"].request_count, 1)
        self.assertEqual(by_sid["ses_fork"].request_count, 1)
        self.assertEqual(sum(r.buckets.uncached_input for r in recs), 1500)
        self.assertEqual(sum(r.buckets.visible_output for r in recs), 300)
        self.assertEqual(sum(r.buckets.reasoning_output for r in recs), 60)
        self.assertEqual(sum(r.buckets.cached_read for r in recs), 700)
        self.assertEqual(sum(r.buckets.cache_write for r in recs), 20)
        self.assertEqual(by_sid["ses_fork"].forensics["tool_counts"], {})

    def test_fork_whose_original_was_deleted_keeps_its_copied_usage(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            _create_opencode_fork_db(db, include_original=False)
            recs = parse_opencode_db(db)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r.session_id, "ses_fork")
        self.assertEqual(r.request_count, 2)
        self.assertEqual(r.buckets.uncached_input, 1500)
        self.assertEqual(r.buckets.visible_output, 300)

    def test_fork_sorting_before_original_still_credits_original(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            _create_opencode_fork_db(db, include_original=True)
            conn = sqlite3.connect(str(db))
            conn.execute("UPDATE session_v2 SET id = 'aaa_fork' WHERE id = 'ses_fork'")
            conn.execute("UPDATE session_message SET session_id = 'aaa_fork' WHERE session_id = 'ses_fork'")
            conn.execute("UPDATE session_part SET session_id = 'aaa_fork' WHERE session_id = 'ses_fork'")
            conn.execute("UPDATE session_v2 SET id = 'zzz_orig' WHERE id = 'ses_orig'")
            conn.execute("UPDATE session_message SET session_id = 'zzz_orig' WHERE session_id = 'ses_orig'")
            conn.execute("UPDATE session_part SET session_id = 'zzz_orig' WHERE session_id = 'ses_orig'")
            conn.commit()
            conn.close()
            recs = parse_opencode_db(db)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(by_sid["zzz_orig"].buckets.uncached_input, 1000)
        self.assertEqual(by_sid["aaa_fork"].buckets.uncached_input, 500)


class TestOpenCodeUnreadableDb(unittest.TestCase):
    def test_missing_table_column_and_locked_db_warn_not_read_without_stopping_build(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            # 1) No table at all: an empty database says nothing. Known tables missing beside others: it is named
            conn = sqlite3.connect(str(db))
            conn.execute("PRAGMA user_version = 1")
            self.assertEqual(parse_opencode_db(db), [])
            conn.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT, parent_id TEXT)")
            conn.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INT, time_created INT, data TEXT)")
            conn.commit()
            conn.close()
            recs = parse_opencode_db(db)
            self.assertEqual([r.status for r in recs], [log_format.NOT_READ])
            self.assertEqual([(w["agent"], w["field"], w["problem"]) for w in log_format.format_warnings(recs)],
                             [("opencode", "session_part", log_format.MISSING)])
            db.unlink()

            # 2) Missing column (`session_message.seq` absent)
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE session_v2 (id TEXT, directory TEXT, parent_id TEXT)")
            conn.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, time_created INT, data TEXT)")
            conn.execute("CREATE TABLE session_part (message_id TEXT, type TEXT, ordinal INT, data TEXT)")
            conn.commit()
            conn.close()
            recs = parse_opencode_db(db)
            warns = log_format.format_warnings(recs)
            self.assertEqual([(w["agent"], w["sessions_not_measured"]) for w in warns], [("opencode", 1)])
            self.assertEqual(recs[0].status, log_format.NOT_READ)
            db.unlink()

        # 3) Locked DB during build -> NOT_READ warning, build still succeeds, unlocked run reads cleanly
        w = World(self)
        oc_db = w.home / ".local" / "share" / "opencode" / "opencode.db"
        oc_db.parent.mkdir(parents=True, exist_ok=True)
        _create_opencode_fork_db(oc_db, include_original=True)
        with mock.patch.object(harvesters, "_sqlite_snapshot", side_effect=sqlite3.OperationalError("database is locked")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        ir_locked = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        warns = ir_locked["totals"].get("format_warnings") or []
        self.assertEqual([(f["agent"], f["sessions_not_measured"]) for f in warns], [("opencode", 1)])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        ir_ok = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertNotIn("format_warnings", ir_ok["totals"])
        self.assertEqual(ir_ok["totals"]["measured_buckets"]["uncached_input"], 1500)


if __name__ == "__main__":
    unittest.main()
