"""Opt-in per-agent Antigravity sessions store (`TOKENBLAME_AGY_SESSIONS_ROOT`, `<root>/<sid>/brain`), item 378.

An orchestrator can run each Antigravity agent with its own data dir; transcripts there use the same schema as
the IDE/CLI stores. The harvester reads them read-only, prices them like any Antigravity record, and never counts
a conversation twice (IDE/CLI copy wins, `transcript_full.jsonl` is not a second source of tokens). The root is
off unless the variable is set: shipped code names no owner tool (tests/owner_scan.py)."""
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokenblame import harvesters
from tokenblame.harvesters import harvest_all

ORCA_REL = Path("Library") / "Application Support" / "orca" / "agy-sessions"

STEPS = [
    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-20T01:00:00Z", "content": "x"},
    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T01:00:05Z",
     "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 400, "output_tokens": 200},
    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T01:00:09Z",
     "model": "gemini-4-neon-high", "input_tokens": 500, "cache_read_tokens": 100, "output_tokens": 50},
]
# gemini-4-neon rate card (schema.py): input 3.00, cache_write 3.00, cache_read 0.15, output 15.00 per 1M.
EXPECTED_USD = (1500 * 3.00 + 500 * 0.15 + 250 * 15.00) / 1_000_000


def _write(p: Path, lines: list[dict]) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return p


def _transcript(brain: Path, conv: str, lines: list[dict], full: bool = True) -> Path:
    logs = brain / conv / ".system_generated" / "logs"
    p = _write(logs / "transcript.jsonl", lines)
    if full:  # Antigravity writes a full twin beside it with the same token steps
        _write(logs / "transcript_full.jsonl", lines)
    return p


def _summaries_db(db: Path, conv: str, workspace: str) -> None:
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, "
                 "parent_conversation_id TEXT, nesting_depth INTEGER, step_count INTEGER, agent_name TEXT)")
    conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, '', 0, 3, '')",
                 (conv, json.dumps([Path(workspace).as_uri()])))
    conn.commit()
    conn.close()


@unittest.skipUnless(getattr(harvesters, "confined_reads_supported", lambda: True)(),
                     "needs fd-relative no-follow opens (the root is refused elsewhere)")
class TestOrcaAgySessions(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.home = Path(self._td.name)
        self.orca = self.home / ORCA_REL

    def tearDown(self):
        self._td.cleanup()

    def _harvest(self, enabled: bool = True):
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "TOKENBLAME_TZ": "UTC",
               "TOKENBLAME_AGY_SESSIONS_ROOT": str(self.orca) if enabled else ""}
        with mock.patch.dict(os.environ, env):
            return harvest_all(self.home / "cache.sqlite")

    def test_default_roots_include_orca_store_priced_and_read_only(self):
        p = _transcript(self.orca / "sid0001" / "brain", "conv-orca-1", STEPS)
        snapshot = {f: (f.stat().st_mtime_ns, f.read_bytes()) for f in p.parent.iterdir()}
        recs, _stats = self._harvest()
        agy = [r for r in recs if r.session_id == "conv-orca-1"]
        self.assertEqual(len(agy), 1)
        r = agy[0]
        self.assertEqual(r.provider, "antigravity")
        self.assertEqual((r.status, r.bucket_fidelity, r.model), ("MEASURED", "4_bucket", "gemini-4-neon-high"))
        # 4 buckets; transcript_full.jsonl beside it is not counted a second time
        self.assertEqual((r.buckets.uncached_input, r.buckets.cache_write, r.buckets.cached_read,
                          r.buckets.generated_output), (1500, 0, 500, 250))
        self.assertEqual(r.request_count, 2)
        self.assertAlmostEqual(r.session_cost_usd(), EXPECTED_USD, places=9)
        self.assertEqual({f: (f.stat().st_mtime_ns, f.read_bytes()) for f in p.parent.iterdir()}, snapshot)

    def test_per_session_summaries_db_is_read_read_only(self):
        sess = self.orca / "sid0002"
        _transcript(sess / "brain", "conv-orca-2", STEPS)
        ws = self.home / "work" / "proj"
        ws.mkdir(parents=True)
        db = sess / "conversation_summaries.db"
        _summaries_db(db, "conv-orca-2", str(ws))
        before = sorted(x.name for x in sess.iterdir())
        db_before = (db.stat().st_mtime_ns, db.read_bytes())
        recs, _ = self._harvest()
        r = next(r for r in recs if r.session_id == "conv-orca-2")
        self.assertEqual(Path(r.cwd).resolve(), ws.resolve())
        self.assertEqual(sorted(x.name for x in sess.iterdir()), before)  # no -shm / -wal created beside it
        self.assertEqual((db.stat().st_mtime_ns, db.read_bytes()), db_before)

    def test_missing_summaries_db_falls_back_to_empty_meta(self):
        _transcript(self.orca / "sid0003" / "brain", "conv-orca-3", STEPS, full=False)
        recs, _ = self._harvest()
        r = next(r for r in recs if r.session_id == "conv-orca-3")
        self.assertIsNone(r.cwd)
        self.assertFalse(r.is_sidechain)

    def test_conversation_already_in_ide_store_is_counted_once(self):
        _transcript(self.home / ".gemini" / "antigravity" / "brain", "conv-shared", STEPS)
        _transcript(self.orca / "sid0004" / "brain", "conv-shared", STEPS)
        _transcript(self.orca / "sid0005" / "brain", "conv-shared", STEPS)  # also twice inside Orca
        recs, stats = self._harvest()
        shared = [r for r in recs if r.session_id == "conv-shared"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0].buckets.generated_output, 250)
        self.assertEqual(stats["antigravity_copies_identical_collapsed"], 2)
        # a warm rebuild (cache hits, purged-archive pass) still counts it once
        recs2, _ = self._harvest()
        self.assertEqual(len([r for r in recs2 if r.session_id == "conv-shared"]), 1)

    def test_explicit_root_without_default_roots(self):
        _transcript(self.orca / "sid0006" / "brain", "conv-orca-6", STEPS)
        recs, _ = harvest_all(self.home / "cache.sqlite", use_default_roots=False, agy_sessions_root=self.orca)
        self.assertEqual([r.session_id for r in recs if r.provider == "antigravity"], ["conv-orca-6"])

    def test_root_is_off_unless_the_variable_is_set(self):
        _transcript(self.orca / "sid0008" / "brain", "conv-orca-8", STEPS)
        recs, _ = self._harvest(enabled=False)
        self.assertEqual([r for r in recs if r.provider == "antigravity"], [])
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home),
                                          "TOKENBLAME_AGY_SESSIONS_ROOT": "None"}):
            recs, _ = harvest_all(self.home / "cache2.sqlite")
        self.assertEqual([r for r in recs if r.provider == "antigravity"], [])

    def test_non_session_entries_are_ignored(self):
        self.orca.mkdir(parents=True)
        (self.orca / "stray-file").write_text("not a session")
        _transcript(self.orca / "sid0007" / "brain", "conv-orca-7", STEPS)
        recs, _ = self._harvest()
        self.assertEqual([r.session_id for r in recs if r.provider == "antigravity"], ["conv-orca-7"])


if __name__ == "__main__":
    unittest.main()
