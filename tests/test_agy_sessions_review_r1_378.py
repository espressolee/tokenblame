"""Review R1 of the opt-in per-agent Antigravity sessions store (item 378).

B1 root confinement, B2 single-file reads, M1 three-store duplicate reconciliation, M2 root-scoped archive,
M3 metadata bound to the winning copy and refreshed on cache hits, plus poison-input self-checks."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from tokenblame import harvesters
from tokenblame.harvesters import IncrementalCache, harvest_all

ROOT = Path(__file__).resolve().parents[1]

STEPS = [
    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-20T01:00:00Z", "content": "x"},
    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T01:00:05Z",
     "model": "gemini-4-neon-high", "input_tokens": 1000, "cache_read_tokens": 400, "output_tokens": 200},
    {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T01:00:09Z",
     "model": "gemini-4-neon-high", "input_tokens": 500, "cache_read_tokens": 100, "output_tokens": 50},
]
TOKENLESS = [
    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-20T01:00:00Z", "content": "a" * 40},
    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-20T01:00:05Z", "content": "b" * 40},
]
LOGS = (".system_generated", "logs")

# Audit hook: records every path opened while _REC is on (hooks cannot be removed, so it is gated).
_REC: list = []
_ON = [False]


def _hook(event, args):
    if _ON[0] and event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        _REC.append(os.fsdecode(args[0]))


sys.addaudithook(_hook)


def _write(p: Path, lines, raw: str = "") -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("".join(json.dumps(x) + "\n" for x in lines) + raw)
    return p


def _transcript(brain: Path, conv: str, lines, full=None, raw: str = "") -> Path:
    logs = brain / conv / LOGS[0] / LOGS[1]
    p = _write(logs / "transcript.jsonl", lines, raw)
    if full is not None:
        _write(logs / "transcript_full.jsonl", full)
    return p


def _db(db: Path, rows) -> None:
    """rows: (conv, workspace or None, parent or '')"""
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, "
                 "parent_conversation_id TEXT, nesting_depth INTEGER, step_count INTEGER, agent_name TEXT)")
    for conv, ws, parent in rows:
        uris = json.dumps([Path(ws).as_uri()]) if ws else None
        conn.execute("INSERT INTO conversation_summaries VALUES (?, ?, ?, 0, 3, '')", (conv, uris, parent))
    conn.commit()
    conn.close()


def _out(recs, conv=None):
    return sum(r.buckets.generated_output for r in recs
               if r.provider == "antigravity" and (conv is None or r.session_id == conv))


def _agy(recs):
    return [r for r in recs if r.provider == "antigravity"]


_CONFINED = unittest.skipUnless(getattr(harvesters, "confined_reads_supported", lambda: True)(),
                                "needs fd-relative no-follow opens (refused, not read, elsewhere)")


class _Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.home = Path(self._td.name).resolve()
        self.root = self.home / "agy sessions root"  # a valid path with spaces
        self.root.mkdir()
        self.outside = self.home / "outside"
        self.cache = self.home / "cache.sqlite"

    def tearDown(self):
        self._td.cleanup()

    def harvest(self, root=None, defaults=False, cache=None):
        env = {"HOME": str(self.home), "USERPROFILE": str(self.home), "TOKENBLAME_TZ": "UTC",
               "TOKENBLAME_AGY_SESSIONS_ROOT": ""}
        with mock.patch.dict(os.environ, env):
            if defaults:
                return harvest_all(cache or self.cache, agy_sessions_root=root)
            return harvest_all(cache or self.cache, use_default_roots=False, agy_sessions_root=root)


@contextmanager
def _cwd(p: Path):
    old = os.getcwd()
    os.chdir(p)
    try:
        yield
    finally:
        os.chdir(old)


@_CONFINED
class TestB1Confinement(_Base):
    def test_relative_root_is_refused(self):
        _transcript(self.root / "sid1" / "brain", "conv-rel", STEPS)
        with _cwd(self.home):
            recs, stats = self.harvest(root=Path(self.root.name))
        self.assertEqual(_agy(recs), [])
        self.assertEqual(stats["antigravity_sessions_refused"].get("root_not_absolute"), 1)

    def test_root_that_is_a_link_is_refused(self):
        _transcript(self.root / "sid1" / "brain", "conv-a", STEPS)
        link = self.home / "root-link"
        link.symlink_to(self.root, target_is_directory=True)
        recs, stats = self.harvest(root=link)
        self.assertEqual(_agy(recs), [])
        self.assertEqual(stats["antigravity_sessions_refused"].get("root_is_link"), 1)

    def test_links_at_every_level_are_refused_and_nothing_outside_is_read(self):
        src = _transcript(self.outside / "sidX" / "brain", "convX", STEPS)
        logs = src.parent
        (self.root / "sid-link").symlink_to(self.outside / "sidX", target_is_directory=True)
        (self.root / "sid1").mkdir()
        (self.root / "sid1" / "brain").symlink_to(self.outside / "sidX" / "brain", target_is_directory=True)
        (self.root / "sid2" / "brain").mkdir(parents=True)
        (self.root / "sid2" / "brain" / "conv-link").symlink_to(logs.parent.parent, target_is_directory=True)
        (self.root / "sid3" / "brain" / "conv3").mkdir(parents=True)
        (self.root / "sid3" / "brain" / "conv3" / LOGS[0]).symlink_to(logs.parent, target_is_directory=True)
        (self.root / "sid4" / "brain" / "conv4" / LOGS[0]).mkdir(parents=True)
        (self.root / "sid4" / "brain" / "conv4" / LOGS[0] / LOGS[1]).symlink_to(logs, target_is_directory=True)
        leaf_dir = self.root / "sid5" / "brain" / "conv5" / LOGS[0] / LOGS[1]
        leaf_dir.mkdir(parents=True)
        (leaf_dir / "transcript.jsonl").symlink_to(src)
        _REC.clear()
        _ON[0] = True
        try:
            recs, stats = self.harvest(root=self.root)
        finally:
            _ON[0] = False
        self.assertEqual(_agy(recs), [])
        self.assertGreaterEqual(sum(stats["antigravity_sessions_refused"].values()), 6)
        self.assertFalse([p for p in _REC if str(self.outside) in p], "opened a file outside the root")

    def test_fifo_transcript_is_refused_without_blocking(self):
        leaf = self.root / "sid6" / "brain" / "conv6" / LOGS[0] / LOGS[1]
        leaf.mkdir(parents=True)
        fifo = leaf / "transcript.jsonl"
        os.mkfifo(fifo)
        _transcript(self.root / "sid7" / "brain", "conv7", STEPS)
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", self.harvest(root=self.root)), daemon=True)
        t.start()
        t.join(20)
        if t.is_alive():
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))  # unblock the stuck reader
            t.join(5)
            self.fail("harvest blocked on a FIFO transcript")
        recs, stats = box["r"]
        self.assertEqual([r.session_id for r in _agy(recs)], ["conv7"])
        self.assertGreaterEqual(stats["antigravity_sessions_refused"].get("not_regular", 0), 1)

    def test_linked_db_or_companion_is_refused_for_metadata_only(self):
        ws = self.home / "ws"
        ws.mkdir()
        outdb = self.outside / "x.db"
        outdb.parent.mkdir(parents=True)
        _db(outdb, [("conv8", str(ws), ""), ("conv9", str(ws), "")])
        s8 = self.root / "sid8"
        _transcript(s8 / "brain", "conv8", STEPS)
        (s8 / "conversation_summaries.db").symlink_to(outdb)
        s9 = self.root / "sid9"
        _transcript(s9 / "brain", "conv9", STEPS)
        _db(s9 / "conversation_summaries.db", [("conv9", str(ws), "")])
        junk = self.outside / "junk-wal"
        junk.write_bytes(b"\0" * 64)
        (s9 / "conversation_summaries.db-wal").symlink_to(junk)
        recs, stats = self.harvest(root=self.root)
        by = {r.session_id: r for r in _agy(recs)}
        self.assertEqual(sorted(by), ["conv8", "conv9"])  # tokens still counted
        self.assertIsNone(by["conv8"].cwd)
        self.assertIsNone(by["conv9"].cwd)
        self.assertGreaterEqual(stats["antigravity_sessions_refused"].get("db_refused", 0), 2)

    def test_unreadable_brain_skips_only_that_session(self):
        _transcript(self.root / "sidA" / "brain", "conv-a", STEPS)
        _transcript(self.root / "sidB" / "brain", "conv-b", STEPS)
        locked = self.root / "sidA" / "brain"
        locked.chmod(0)
        try:
            recs, stats = self.harvest(root=self.root)
        finally:
            locked.chmod(0o755)
        self.assertEqual([r.session_id for r in _agy(recs)], ["conv-b"])
        self.assertEqual(stats["antigravity_sessions_refused"].get("unreadable"), 1)


class TestUnsupportedPlatform(_Base):
    """Runs everywhere: where fd-relative no-follow opens are missing (Windows), the root is refused, not read."""

    def test_unsupported_platform_fails_closed(self):
        _transcript(self.root / "sid1" / "brain", "conv-a", STEPS)
        with mock.patch.object(harvesters, "confined_reads_supported", return_value=False):
            recs, stats = self.harvest(root=self.root)
        self.assertEqual(_agy(recs), [])
        self.assertEqual(stats["antigravity_sessions_refused"].get("unsupported_platform"), 1)


@_CONFINED
class TestB2SingleFile(_Base):
    def _opens(self):
        _REC.clear()
        _ON[0] = True
        try:
            recs, stats = self.harvest(root=self.root)
        finally:
            _ON[0] = False
        return recs, [os.path.basename(p) for p in _REC]

    def test_exposed_steps_never_open_the_full_twin(self):
        _transcript(self.root / "sid1" / "brain", "conv-a", STEPS, full=STEPS)
        recs, names = self._opens()
        self.assertEqual(_out(recs), 250)
        self.assertNotIn("transcript_full.jsonl", names)
        self.assertIn("transcript.jsonl", names)

    def test_tokenless_estimate_reads_only_transcript_jsonl(self):
        full = [dict(TOKENLESS[0]), dict(TOKENLESS[1], content="b" * 400)]
        _transcript(self.root / "sid1" / "brain", "conv-t", TOKENLESS, full=full)
        _db(self.root / "sid1" / "conversation_summaries.db", [])
        recs, names = self._opens()
        (r,) = _agy(recs)
        self.assertEqual(r.estimated_output_tokens, 10)  # 40 bytes of transcript.jsonl, not the twin's 400
        self.assertNotIn("transcript_full.jsonl", names)
        allowed = {"transcript.jsonl", "conversation_summaries.db", "conversation_summaries.db-wal",
                   "conversation_summaries.db-journal"}
        under_root = [n for n, p in zip(names, _REC) if p.startswith(str(self.root)) or not os.path.isabs(p)]
        dirs = {self.root.name, "sid1", "brain", "conv-t", LOGS[0], LOGS[1]}
        self.assertTrue(set(under_root) <= allowed | dirs, under_root)


@_CONFINED
class TestM1Duplicates(_Base):
    def _three(self, conv, ide=STEPS, cli=STEPS, sess=STEPS):
        if ide is not None:
            _transcript(self.home / ".gemini" / "antigravity" / "brain", conv, ide)
        if cli is not None:
            _transcript(self.home / ".gemini" / "antigravity-cli" / "brain", conv, cli)
        if sess is not None:
            _transcript(self.root / "sid1" / "brain", conv, sess)

    def test_identical_ide_cli_and_sessions_copies_count_once_cold_and_warm(self):
        self._three("conv-3")
        for _ in range(2):
            recs, stats = self.harvest(root=self.root, defaults=True)
            self.assertEqual(len([r for r in _agy(recs) if r.session_id == "conv-3"]), 1)
            self.assertEqual(_out(recs, "conv-3"), 250)
            self.assertEqual(stats["antigravity_copies_identical_collapsed"], 2)

    def test_conflicting_copies_are_not_summed_and_are_flagged(self):
        other = [dict(s, model="gemini-4-carbon-medium") if "output_tokens" in s else s for s in STEPS]
        _transcript(self.root / "sidA" / "brain", "conv-c", STEPS)
        _transcript(self.root / "sidB" / "brain", "conv-c", other)
        recs, stats = self.harvest(root=self.root)
        self.assertEqual(_out(recs, "conv-c"), 250)
        self.assertEqual(stats["antigravity_copy_conflicts"], 1)
        self.assertEqual(stats["antigravity_copy_conflict_ids"], ["conv-c"])

    def test_measured_copy_beats_tokenless_copy(self):
        self._three("conv-m", ide=None, cli=TOKENLESS, sess=STEPS)
        recs, stats = self.harvest(root=self.root, defaults=True)
        rows = [r for r in _agy(recs) if r.session_id == "conv-m"]
        self.assertEqual([(r.status, r.buckets.generated_output) for r in rows], [("MEASURED", 250)])
        self.assertEqual(stats["antigravity_copies_tokenless_superseded"], 1)

    def test_distinct_model_day_segments_of_one_copy_are_kept(self):
        two = STEPS + [{"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-21T02:00:00Z",
                        "model": "gemini-4-carbon-medium", "input_tokens": 10, "cache_read_tokens": 0,
                        "output_tokens": 7}]
        self._three("conv-s", ide=two, cli=None, sess=two)
        recs, _ = self.harvest(root=self.root, defaults=True)
        rows = [r for r in _agy(recs) if r.session_id == "conv-s"]
        self.assertEqual(sorted((r.model, r.day) for r in rows),
                         [("gemini-4-carbon-medium", "2026-12-21"), ("gemini-4-neon-high", "2026-12-20")])
        self.assertEqual(_out(recs, "conv-s"), 257)

    def test_independent_child_with_parent_reference_is_kept(self):
        self._three("conv-parent", cli=None, sess=None)
        _transcript(self.root / "sid1" / "brain", "conv-child", STEPS)
        _db(self.root / "sid1" / "conversation_summaries.db", [("conv-child", None, "conv-parent")])
        recs, _ = self.harvest(root=self.root, defaults=True)
        by = {r.session_id: r for r in _agy(recs)}
        self.assertEqual(sorted(by), ["conv-child", "conv-parent"])
        self.assertEqual((by["conv-child"].parent_session_id, by["conv-child"].is_sidechain), ("conv-parent", True))

    def test_archived_copy_and_live_copy_reconcile(self):
        p = _transcript(self.root / "sid1" / "brain", "conv-arch", STEPS)
        self.harvest(root=self.root, defaults=True)
        p.unlink()
        self._three("conv-arch", cli=None, sess=None)
        recs, stats = self.harvest(root=self.root, defaults=True)
        self.assertEqual(stats["retained_purged_files"], 1)
        self.assertEqual(_out(recs, "conv-arch"), 250)


@_CONFINED
class TestM2RootScope(_Base):
    def test_switching_roots_does_not_carry_over_the_previous_root(self):
        a, b = self.home / "A", self.home / "B"
        _transcript(a / "s" / "brain", "conv-a", STEPS)
        _transcript(b / "s" / "brain", "conv-b", STEPS)
        recs, _ = self.harvest(root=a)
        self.assertEqual([r.session_id for r in _agy(recs)], ["conv-a"])
        recs, stats = self.harvest(root=b)
        self.assertEqual([r.session_id for r in _agy(recs)], ["conv-b"])
        self.assertEqual(stats["retained_purged_files"], 0)
        recs, _ = self.harvest(root=None)
        self.assertEqual(_agy(recs), [])
        recs, stats = self.harvest(root=a)
        self.assertEqual([r.session_id for r in _agy(recs)], ["conv-a"])
        self.assertEqual((stats["cache_hits"], stats["retained_purged_files"]), (1, 0))

    def test_same_root_retention_is_kept(self):
        _transcript(self.root / "s" / "brain", "conv-1", STEPS)
        p2 = _transcript(self.root / "s" / "brain", "conv-2", STEPS)
        self.harvest(root=self.root)
        p2.unlink()
        recs, stats = self.harvest(root=self.root)
        self.assertEqual(sorted(r.session_id for r in _agy(recs)), ["conv-1", "conv-2"])
        self.assertEqual(stats["retained_purged_files"], 1)

    def test_legacy_unscoped_cache_rows_are_never_reused(self):
        live = _transcript(self.root / "s" / "brain", "conv-live", STEPS)
        cache = IncrementalCache(self.cache)
        st = live.stat()
        stale = [{"session_id": "conv-live", "provider": "antigravity", "model": "gemini-4-neon-high",
                  "status": "MEASURED", "bucket_fidelity": "4_bucket", "day": "2026-12-20", "timestamp": "",
                  "buckets": {"visible_output": 999}, "observation_version": 2}]
        gone = [dict(stale[0], session_id="conv-gone")]
        for path, rows, present in ((str(live), stale, 1), (str(self.root / "gone.jsonl"), gone, 1)):
            cache.conn.execute("INSERT INTO file_cache VALUES (?, 'antigravity_sessions', ?, ?, ?, ?)",
                               (path, st.st_mtime_ns, st.st_size, json.dumps(rows), present))
        cache.conn.commit()
        cache.conn.close()
        recs, _ = self.harvest(root=self.root)
        self.assertEqual([(r.session_id, r.buckets.generated_output) for r in _agy(recs)], [("conv-live", 250)])


@_CONFINED
class TestM3Metadata(_Base):
    def test_metadata_comes_from_the_winning_copy(self):
        ws = self.home / "wsB"
        ws.mkdir()
        _transcript(self.root / "sidA" / "brain", "conv-w", STEPS)
        _transcript(self.root / "sidB" / "brain", "conv-w", STEPS)
        _db(self.root / "sidB" / "conversation_summaries.db", [("conv-w", str(ws), "conv-p")])
        recs, _ = self.harvest(root=self.root)
        (r,) = [r for r in _agy(recs) if r.session_id == "conv-w"]
        self.assertEqual((r.cwd, r.parent_session_id, r.is_sidechain), (None, None, False))

    def test_metadata_is_refreshed_on_cache_hits_including_cleared_fields(self):
        w1, w2 = self.home / "w1", self.home / "w2"
        w1.mkdir()
        w2.mkdir()
        db = self.root / "s" / "conversation_summaries.db"
        _transcript(self.root / "s" / "brain", "conv-r", STEPS)
        _db(db, [("conv-r", str(w1), "p1")])
        recs, _ = self.harvest(root=self.root)
        self.assertEqual(Path(_agy(recs)[0].cwd), w1)
        _db(db, [("conv-r", str(w2), "p2")])
        recs, stats = self.harvest(root=self.root)
        self.assertEqual(stats["cache_hits"], 1)
        r = _agy(recs)[0]
        self.assertEqual((Path(r.cwd), r.parent_session_id), (w2, "p2"))
        _db(db, [])
        recs, _ = self.harvest(root=self.root)
        r = _agy(recs)[0]
        self.assertEqual((r.cwd, r.parent_session_id, r.is_sidechain), (None, None, False))


@_CONFINED
class TestPoisonInputs(_Base):
    def test_bad_types_and_bounds_do_not_crash_or_count(self):
        raw = "\n".join([
            "[1, 2]", '"just a string"', "42", "null",
            json.dumps({"step_index": 5, "created_at": "2026-12-20T02:00:00Z", "model": "gemini-4-neon-high",
                        "input_tokens": "abc", "cache_read_tokens": None, "output_tokens": 3}),
            '{"step_index": 6, "created_at": "2026-12-20T02:00:01Z", "model": "gemini-4-neon-high", '
            '"input_tokens": -50, "output_tokens": Infinity}',
            '{"step_index": 7, "created_at": "2026-12-20T02:00:02Z", "model": "gemini-4-neon-high", '
            '"output_tokens": NaN}',
            json.dumps({"step_index": [7], "created_at": {"x": 1}, "model": "gemini-4-neon-high",
                        "output_tokens": 4, "tool_calls": 5}),
            json.dumps({"step_index": 8, "created_at": "2026-12-20T02:00:03Z", "model": ["x"],
                        "output_tokens": True}),
        ]) + "\n"
        _transcript(self.root / "s" / "brain", "conv-p", STEPS, raw=raw)
        db = self.root / "s" / "conversation_summaries.db"
        _db(db, [])
        conn = sqlite3.connect(db)
        # TEXT affinity would store 456 as '456' (valid text); a BLOB parent and a non-list workspace stay junk
        conn.execute("INSERT INTO conversation_summaries VALUES ('conv-p', 123, ?, 'abc', 'x', 7)",
                     (sqlite3.Binary(b"\x00\x01"),))
        conn.commit()
        conn.close()
        recs, _ = self.harvest(root=self.root)
        rows = _agy(recs)
        self.assertTrue(rows)
        for r in rows:
            for v in (r.buckets.uncached_input, r.buckets.cached_read, r.buckets.visible_output):
                self.assertIsInstance(v, int)
                self.assertGreaterEqual(v, 0)
        # 250 valid + 3 ("abc" input -> 0) + 0 (inf) + 0 (nan) + 4 (unhashable step fields) + 0 (bool is no count)
        self.assertEqual(_out(recs, "conv-p"), 257)
        self.assertNotIn("['x']", {r.model for r in rows})
        self.assertEqual({(r.cwd, r.parent_session_id) for r in rows}, {(None, None)})  # blob parent id ignored

    def test_duplicate_json_keys_last_wins_like_every_other_store(self):
        raw = ('{"step_index": 9, "created_at": "2026-12-20T03:00:00Z", "model": "gemini-4-neon-high", '
               '"output_tokens": 5, "output_tokens": 50}\n')
        _transcript(self.root / "s" / "brain", "conv-d", [], raw=raw)
        recs, _ = self.harvest(root=self.root)
        self.assertEqual(_out(recs, "conv-d"), 50)

    def test_hash_seed_does_not_change_the_result(self):
        _transcript(self.root / "sidA" / "brain", "conv-1", STEPS)
        _transcript(self.root / "sidB" / "brain", "conv-1",
                    [dict(s, model="gemini-4-carbon-medium") if "output_tokens" in s else s for s in STEPS])
        _transcript(self.root / "sidB" / "brain", "conv-2", STEPS)
        _transcript(self.root / "sidC" / "brain", "conv-2", STEPS)
        script = (
            "import json,os,sys\nfrom pathlib import Path\nfrom tokenblame.harvesters import harvest_all\n"
            "recs, st = harvest_all(Path(sys.argv[2]), use_default_roots=False, agy_sessions_root=Path(sys.argv[1]))\n"
            "rows = [(r.session_id, r.model, r.day, r.buckets.generated_output, r.cwd) for r in recs]\n"
            "print(json.dumps([rows, st.get('antigravity_copy_conflict_ids')]))\n")
        outs = []
        for seed in ("1", "2"):
            env = dict(os.environ, PYTHONHASHSEED=seed, TOKENBLAME_TZ="UTC", HOME=str(self.home))
            res = subprocess.run([sys.executable, "-B", "-c", script, str(self.root), str(self.home / f"c{seed}.db")],
                                 capture_output=True, text=True, cwd=ROOT, env=env, timeout=120)
            self.assertEqual(res.returncode, 0, res.stderr)
            outs.append(res.stdout)
        self.assertEqual(outs[0], outs[1])


if __name__ == "__main__":
    unittest.main()
