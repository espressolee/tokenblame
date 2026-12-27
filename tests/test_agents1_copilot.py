"""Unit 1 (Copilot CLI): failing-first tests for all GitHub Copilot CLI harvesting rules. Made-up logs only."""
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

from test_tb1_incremental import World, _iso
from tokenblame import cli, harvesters, log_format

T0 = "2026-12-10T01:00:00Z"
T1 = "2026-12-10T01:01:00Z"
T2 = "2026-12-10T01:02:00Z"
T3 = "2026-12-10T01:03:00Z"


def _ev(kind: str, data: dict, ts: str = T0, **extra) -> str:
    return json.dumps({"type": kind, "id": f"ev-{kind}-{ts}", "timestamp": ts, "parentId": None, "data": data, **extra}) + "\n"


def _start(sid: str, cwd: str = "/work/demo-app", branch: str = "main", head: str = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111",
           version: str = "1.0.121", ts: str = T0) -> str:
    ctx = {"cwd": cwd, "branch": branch, "headCommit": head}
    return _ev("session.start", {"sessionId": sid, "copilotVersion": version, "context": ctx}, ts=ts)


def _usage_rec(model: str, inp: int, cr: int, cw: int, outp: int, reas: int = 0, *,
               src_sid: str = "cop-s1", seq: int | None = 1, ts: str = T1, checkpoint: bool = False) -> str:
    usage: dict = {
        "model": model,
        "inputTokens": inp,
        "cacheReadTokens": cr,
        "cacheWriteTokens": cw,
        "outputTokens": outp,
        "reasoningTokens": reas,
    }
    if seq is not None:
        usage["accounting"] = {"sourceSessionId": src_sid, "sequence": seq, "usageId": f"u-{src_sid}-{seq}"}
    extra = {"checkpoint": True} if checkpoint else {}
    return _ev("session.usage_record", {"usage": usage}, ts=ts, **extra)


def _shutdown(model_metrics: dict, ts: str = T2, *, checkpoint: bool = False, watermarks: dict | None = None) -> str:
    data: dict = {
        "modelMetrics": model_metrics,
        "agentMetrics": {"main": {"modelMetrics": model_metrics}},
        "accountingSnapshot": {"modelMetrics": model_metrics},
        "providerModelMetrics": [{"modelId": m, "metrics": v} for m, v in model_metrics.items()],
    }
    if watermarks is not None:
        data["usageAccountingWatermarks"] = watermarks
    extra = {"checkpoint": True} if checkpoint else {}
    return _ev("session.shutdown", data, ts=ts, **extra)


def _metric(inp: int, cr: int, cw: int, outp: int, reas: int = 0, count: int = 1) -> dict:
    return {
        "usage": {
            "inputTokens": inp,
            "cacheReadTokens": cr,
            "cacheWriteTokens": cw,
            "outputTokens": outp,
            "reasoningTokens": reas,
        },
        "requests": {"count": count, "cost": 1.0},
    }


def _make_store_db(db_path: Path, rows: list[tuple], sessions: list[tuple] = (), *, wal: bool = True) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, branch TEXT, created_at TEXT)")
    conn.execute(
        "CREATE TABLE assistant_usage_events ("
        "id INTEGER PRIMARY KEY, session_id TEXT, turn_index INTEGER, model TEXT, copilot_usage_model TEXT, "
        "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, "
        "reasoning_tokens INTEGER, total_nano_aiu INTEGER, created_at TEXT)"
    )
    for s in sessions:
        conn.execute("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)", s)
    for r in rows:
        conn.execute("INSERT INTO assistant_usage_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    conn.commit()
    conn.close()


class TestCopilotHarvester(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name).resolve() / "copilot"
        self.cache = Path(self.td.name).resolve() / "cache.sqlite"
        self.env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _write_events(self, sid: str, text: str, filename: str = "events.jsonl") -> Path:
        p = self.root / "session-state" / sid / filename
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_usage_records_buckets_and_reasoning_subset_and_clamp(self):
        self._write_events("cop-s1", (
            _start("cop-s1")
            + _usage_rec("gpt-5.4", 1000, 600, 150, 200, 80, src_sid="cop-s1", seq=1, ts=T1)
            # input smaller than cache read + write clamps to 0; reasoning > output clamps visible to 0
            + _usage_rec("gpt-5.4", 100, 90, 30, 40, 50, src_sid="cop-s1", seq=2, ts=T2)
        ))
        recs, stats = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r.provider, r.session_id, r.model, r.request_count), ("copilot", "cop-s1", "gpt-5.4", 2))
        self.assertEqual(r.buckets.uncached_input, 250)  # (1000-600-150)=250 + max(0, 100-90-30)=0
        self.assertEqual(r.buckets.cache_write, 180)     # 150 + 30
        self.assertEqual(r.buckets.cached_read, 690)     # 600 + 90
        self.assertEqual(r.buckets.visible_output, 120)  # (200-80)=120 + max(0, 40-50)=0
        self.assertEqual(r.buckets.reasoning_output, 130)  # 80 + 50
        self.assertEqual(r.buckets.generated_output, 250)
        self.assertEqual(stats["copilot_sessions"], 1)

    def test_one_source_per_session_records_beat_shutdown_and_db(self):
        self._write_events("cop-s1", (
            _start("cop-s1")
            + _usage_rec("gpt-5.4", 500, 200, 50, 100, 20, src_sid="cop-s1", seq=1, ts=T1)
            + _shutdown({"gpt-5.4": _metric(500, 200, 50, 100, 20, count=1)}, ts=T2, watermarks={"cop-s1": 1})
        ))
        _make_store_db(
            self.root / "session-store.db",
            [(1, "cop-s1", 0, "gpt-5.4", "gpt-5.4", 500, 100, 200, 50, 20, 0, T1)],
            [("cop-s1", "/work/demo-app", "demo/repo", "main", T0)],
        )
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual(len(recs), 1)
        b = recs[0].buckets
        self.assertEqual((b.uncached_input, b.cache_write, b.cached_read, b.visible_output, b.reasoning_output),
                         (250, 50, 200, 80, 20))

    def test_shutdown_differences_when_no_usage_records(self):
        self._write_events("cop-s2", (
            _start("cop-s2")
            + _shutdown({"gpt-5.4": _metric(500, 100, 0, 60, 10, count=2)}, ts=T1)
            + _shutdown({"gpt-5.4": _metric(900, 300, 50, 140, 30, count=5)}, ts=T2)
            # third shutdown after resume with no new calls adds nothing
            + _shutdown({"gpt-5.4": _metric(900, 300, 50, 140, 30, count=5)}, ts=T3)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r.request_count, 5)
        b = r.buckets
        self.assertEqual((b.uncached_input, b.cache_write, b.cached_read, b.visible_output, b.reasoning_output),
                         (550, 50, 300, 110, 30))

    def test_database_used_when_events_have_no_measured_usage_and_readonly(self):
        # Event file with only session.start (no usage_record, no shutdown) MUST fall back to session-store.db.
        self._write_events("cop-has-events", _start("cop-has-events", cwd="/work/ev-repo", branch="feat-ev",
                                                    head="bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"))
        db = self.root / "session-store.db"
        _make_store_db(
            db,
            [
                (1, "cop-has-events", 0, "gpt-5.4", "gpt-5.4", 999, 99, 0, 0, 0, 0, T1),
                (2, "cop-db-only", 0, "gpt-5.4", "gpt-5.4", 800, 120, 300, 100, 30, 0, T1),
            ],
            [
                ("cop-has-events", "/work/demo-app", "demo/repo", "main", T0),
                ("cop-db-only", "/work/db-repo", "demo/db", "dev", T0),
            ],
        )
        before = sorted(p.name for p in db.parent.iterdir())
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual(sorted(p.name for p in db.parent.iterdir()), before)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"cop-has-events", "cop-db-only"})
        ev = by_sid["cop-has-events"]
        self.assertEqual((ev.status, ev.request_count, ev.buckets.uncached_input, ev.buckets.generated_output),
                         ("MEASURED", 1, 999, 99))
        self.assertEqual((ev.cwd, ev.git_branch, ev.git_sha),
                         ("/work/ev-repo", "feat-ev", "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"))
        r = by_sid["cop-db-only"]
        self.assertEqual((r.cwd, r.git_branch, r.request_count), ("/work/db-repo", "dev", 1))
        b = r.buckets
        self.assertEqual((b.uncached_input, b.cache_write, b.cached_read, b.visible_output, b.reasoning_output),
                         (400, 100, 300, 90, 30))

    def test_shutdown_vs_database_uses_db_and_notes_mismatch(self):
        # Session 1: shutdown matches DB totals (even across days) -> DB rows used, no format_issues note.
        self._write_events("cop-sd-match", (
            _start("cop-sd-match", version="1.0.77")
            + _shutdown({"gpt-5.4": _metric(900, 200, 50, 150, 30, count=2)}, ts="2026-12-11T00:05:00Z")
        ))
        # Session 2: shutdown lost pre-compaction calls -> DB rows used AND format_issues notes the mismatch.
        self._write_events("cop-sd-diff", (
            _start("cop-sd-diff", version="1.0.77")
            + _shutdown({"gpt-5.4": _metric(500, 100, 0, 80, 10, count=1)}, ts=T2)
        ))
        _make_store_db(
            self.root / "session-store.db",
            [
                (1, "cop-sd-match", 0, "gpt-5.4", "gpt-5.4", 400, 70, 100, 20, 10, 0, "2026-12-10T23:55:00Z"),
                (2, "cop-sd-match", 1, "gpt-5.4", "gpt-5.4", 500, 80, 100, 30, 20, 0, "2026-12-11T00:02:00Z"),
                (3, "cop-sd-diff", 0, "gpt-5.4", "gpt-5.4", 400, 60, 100, 0, 10, 0, T1),
                (4, "cop-sd-diff", 1, "gpt-5.4", "gpt-5.4", 500, 80, 100, 0, 10, 0, T2),
            ],
            [
                ("cop-sd-match", "/work/m", "demo/m", "main", T0),
                ("cop-sd-diff", "/work/d", "demo/d", "main", T0),
            ],
        )
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        match_recs = [r for r in recs if r.session_id == "cop-sd-match"]
        diff_recs = [r for r in recs if r.session_id == "cop-sd-diff"]
        self.assertEqual(len(match_recs), 2)  # per-call days from DB preserved
        self.assertTrue(all(r.status == "MEASURED" and not r.format_issues for r in match_recs))
        self.assertEqual(sum(r.buckets.uncached_input for r in match_recs), 650)
        self.assertEqual(len(diff_recs), 1)
        d = diff_recs[0]
        self.assertEqual(d.status, "MEASURED")
        self.assertEqual((d.request_count, d.buckets.uncached_input, d.buckets.cached_read,
                          d.buckets.visible_output, d.buckets.reasoning_output), (2, 700, 200, 120, 20))
        self.assertTrue(d.format_issues)
        warns = log_format.format_warnings(recs)
        self.assertEqual(len(warns), 1)
        self.assertEqual((warns[0]["agent"], warns[0]["version"], warns[0]["sessions_not_measured"]),
                         ("copilot", "1.0.77", 0))

    def test_half_recorded_session_picks_larger_source_and_notes_mismatch(self):
        # 1) Half-recorded event file (1 call, 300+30) vs full DB (3 calls, 1000+100) -> take DB as a whole, note mismatch.
        self._write_events("cop-half-db", (
            _start("cop-half-db", version="1.0.121")
            + _usage_rec("gpt-5.4", 300, 0, 0, 30, 0, src_sid="cop-half-db", seq=1, ts=T1)
        ))
        # 2) Full event file (2 calls, 1200+120) vs partial DB (1 call, 300+30) -> take events as a whole, note mismatch.
        self._write_events("cop-half-ev", (
            _start("cop-half-ev", version="1.0.121")
            + _usage_rec("gpt-5.4", 500, 0, 0, 50, 0, src_sid="cop-half-ev", seq=1, ts=T1)
            + _usage_rec("gpt-5.4", 700, 0, 0, 70, 0, src_sid="cop-half-ev", seq=2, ts=T2)
        ))
        _make_store_db(
            self.root / "session-store.db",
            [
                (1, "cop-half-db", 0, "gpt-5.4", "gpt-5.4", 300, 30, 0, 0, 0, 0, T1),
                (2, "cop-half-db", 1, "gpt-5.4", "gpt-5.4", 300, 30, 0, 0, 0, 0, T2),
                (3, "cop-half-db", 2, "gpt-5.4", "gpt-5.4", 400, 40, 0, 0, 0, 0, T3),
                (4, "cop-half-ev", 0, "gpt-5.4", "gpt-5.4", 300, 30, 0, 0, 0, 0, T1),
            ],
            [
                ("cop-half-db", "/work/half-db", "demo/h", "main", T0),
                ("cop-half-ev", "/work/half-ev", "demo/h", "main", T0),
            ],
        )
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"cop-half-db", "cop-half-ev"})
        db_win = by_sid["cop-half-db"]
        self.assertEqual((db_win.status, db_win.request_count, db_win.buckets.uncached_input,
                          db_win.buckets.generated_output), ("MEASURED", 3, 1000, 100))
        self.assertTrue(db_win.format_issues)
        ev_win = by_sid["cop-half-ev"]
        self.assertEqual((ev_win.status, ev_win.request_count, ev_win.buckets.uncached_input,
                          ev_win.buckets.generated_output), ("MEASURED", 2, 1200, 120))
        self.assertTrue(ev_win.format_issues)
        warns = log_format.format_warnings(recs)
        self.assertEqual(len(warns), 1)
        self.assertEqual((warns[0]["agent"], warns[0]["version"], warns[0]["records"], warns[0]["sessions_not_measured"]),
                         ("copilot", "1.0.121", 2, 0))

    def test_fork_usage_record_deduped_against_db_only_original(self):
        # Original session has NO event file, only 2 DB rows; fork copied call 1 into events.jsonl + added its own call.
        _make_store_db(
            self.root / "session-store.db",
            [
                (1, "cop-orig-db", 0, "gpt-5.4", "gpt-5.4", 1000, 100, 400, 0, 0, 0, T1),
                (2, "cop-orig-db", 1, "gpt-5.4", "gpt-5.4", 500, 50, 0, 0, 0, 0, T2),
            ],
            [("cop-orig-db", "/work/orig", "demo/orig", "main", T0)],
        )
        self._write_events("cop-fork-ev", (
            _start("cop-fork-ev", cwd="/work/orig")
            + _usage_rec("gpt-5.4", 1000, 400, 0, 100, 0, src_sid="cop-orig-db", seq=1, ts=T1)
            + _usage_rec("gpt-5.4", 300, 0, 0, 40, 0, src_sid="cop-fork-ev", seq=1, ts=T3)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"cop-orig-db", "cop-fork-ev"})
        self.assertEqual((by_sid["cop-orig-db"].request_count, by_sid["cop-orig-db"].buckets.uncached_input), (2, 1100))
        self.assertEqual((by_sid["cop-fork-ev"].request_count, by_sid["cop-fork-ev"].buckets.uncached_input), (1, 300))
        self.assertEqual(sum(r.buckets.generated_output for r in recs), 190)

    def test_fork_against_db_only_original_model_alias_and_no_call_id_limit(self):
        # Match E(X) and D(X) on the 5 raw counts, preferring same model then another model name (counted once).
        _make_store_db(
            self.root / "session-store.db",
            [
                (1, "cop-orig-alias", 0, "gpt-5.4-preview", "gpt-5.4", 1000, 100, 400, 0, 0, 0, T1),
                (2, "cop-orig-diff", 0, "gpt-5.4", "gpt-5.4", 800, 80, 200, 0, 0, 0, T1),
            ],
            [
                ("cop-orig-alias", "/work/a", "demo/a", "main", T0),
                ("cop-orig-diff", "/work/b", "demo/b", "main", T0),
            ],
        )
        self._write_events("cop-fork-alias", (
            _start("cop-fork-alias")
            + _usage_rec("gpt-5.4", 1000, 400, 0, 100, 0, src_sid="cop-orig-alias", seq=1, ts=T1)
        ))
        self._write_events("cop-fork-diff", (
            _start("cop-fork-diff")
            + _usage_rec("other-model-alias", 800, 200, 0, 80, 0, src_sid="cop-orig-diff", seq=1, ts=T1)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"cop-orig-alias", "cop-orig-diff"})
        self.assertEqual(by_sid["cop-orig-alias"].buckets.uncached_input, 600)
        self.assertEqual(by_sid["cop-orig-diff"].buckets.uncached_input, 600)

    def test_accounting_pair_counts_once_across_all_files(self):
        # aaa-child sorts alphabetically before zzz-parent; owner zzz-parent must still get the record once.
        self._write_events("aaa-child", (
            _start("aaa-child")
            + _usage_rec("gpt-5.4", 1000, 400, 0, 100, 0, src_sid="zzz-parent", seq=1, ts=T1)
            + _usage_rec("gpt-5.4", 200, 0, 0, 50, 0, src_sid="aaa-child", seq=1, ts=T2)
        ))
        self._write_events("zzz-parent", (
            _start("zzz-parent")
            + _usage_rec("gpt-5.4", 1000, 400, 0, 100, 0, src_sid="zzz-parent", seq=1, ts=T1)
        ))
        # cop-fork only has a copied usage_record AND a shutdown: must NOT fall back to shutdown!
        self._write_events("cop-fork", (
            _start("cop-fork")
            + _usage_rec("gpt-5.4", 1000, 400, 0, 100, 0, src_sid="zzz-parent", seq=1, ts=T1)
            + _shutdown({"gpt-5.4": _metric(1000, 400, 0, 100, 0, count=1)}, ts=T2)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"zzz-parent", "aaa-child"})
        self.assertEqual(by_sid["zzz-parent"].buckets.uncached_input, 600)
        self.assertEqual(by_sid["aaa-child"].buckets.uncached_input, 200)
        self.assertEqual(sum(r.buckets.generated_output for r in recs), 150)

    def test_checkpoint_lines_are_skipped(self):
        self._write_events("cop-cp", (
            _start("cop-cp")
            + _usage_rec("gpt-5.4", 400, 100, 0, 50, 0, seq=None, ts=T1, checkpoint=False)
            + _usage_rec("gpt-5.4", 400, 100, 0, 50, 0, seq=None, ts=T2, checkpoint=True)
        ))
        self._write_events("cop-cp-sd", (
            _start("cop-cp-sd")
            + _shutdown({"gpt-5.4": _metric(400, 100, 0, 50, 0, count=1)}, ts=T1, checkpoint=True)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual([r.session_id for r in recs], ["cop-cp"])
        self.assertEqual((recs[0].request_count, recs[0].buckets.uncached_input), (1, 300))

    def test_killed_session_without_shutdown_counts_records(self):
        self._write_events("cop-killed", (
            _start("cop-killed")
            + _usage_rec("gpt-5.4", 300, 50, 0, 40, 0, src_sid="cop-killed", seq=1, ts=T1)
            + _usage_rec("gpt-5.4", 400, 100, 0, 60, 0, src_sid="cop-killed", seq=2, ts=T2)
            + '{"type":"session.usage_record","truncated'
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual(len(recs), 1)
        self.assertEqual((recs[0].request_count, recs[0].buckets.uncached_input, recs[0].buckets.generated_output),
                         (2, 550, 100))

    def test_copilot_home_env_moves_folder(self):
        w = World(self)
        alt = w.home / "custom-copilot"
        p = alt / "session-state" / "cop-env" / "events.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text(_start("cop-env", cwd=str(w.repos[0])) + _usage_rec("gpt-5.4", 200, 50, 0, 30, 0, src_sid="cop-env", seq=1), encoding="utf-8")
        # Also put a decoy in ~/.copilot to verify COPILOT_HOME overrides it completely.
        decoy = w.home / ".copilot" / "session-state" / "cop-decoy" / "events.jsonl"
        decoy.parent.mkdir(parents=True)
        decoy.write_text(_start("cop-decoy") + _usage_rec("gpt-5.4", 999, 0, 0, 99, 0, src_sid="cop-decoy", seq=1), encoding="utf-8")
        with mock.patch.dict(os.environ, {"COPILOT_HOME": str(alt)}):
            recs, _ = harvesters.harvest_all(w.home / "c.sqlite", use_default_roots=True)
        cop = [r for r in recs if r.provider == "copilot"]
        self.assertEqual([r.session_id for r in cop], ["cop-env"])
        self.assertEqual(cop[0].buckets.uncached_input, 150)

    def test_cwd_branch_and_commit_from_start_and_context_changed(self):
        sha1 = "1111111111111111111111111111111111111111"
        sha2 = "2222222222222222222222222222222222222222"
        self._write_events("cop-ctx", (
            _start("cop-ctx", cwd="/work/repo-a", branch="main", head=sha1, ts=T0)
            + _usage_rec("gpt-5.4", 200, 0, 0, 40, 0, src_sid="cop-ctx", seq=1, ts=T1)
            + _ev("session.context_changed", {"cwd": "/work/repo-b", "branch": "feat-x", "headCommit": sha2}, ts=T2)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual((recs[0].cwd, recs[0].git_branch, recs[0].git_sha), ("/work/repo-b", "feat-x", sha2))

    def test_log_rotation_follows_journal_link(self):
        self._write_events("cop-rot", _start("cop-rot") + _usage_rec("gpt-5.4", 300, 0, 0, 20, 0, src_sid="cop-rot", seq=1, ts=T1),
                           filename="events.1.jsonl")
        self._write_events("cop-rot", (
            _ev("session.journal_link", {"previousFile": "events.1.jsonl"}, ts=T1)
            + _usage_rec("gpt-5.4", 400, 0, 0, 30, 0, src_sid="cop-rot", seq=2, ts=T2)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        self.assertEqual((recs[0].request_count, recs[0].buckets.uncached_input, recs[0].buckets.generated_output),
                         (2, 700, 50))

    def test_log_rotation_over_64_files_and_cycle_guard(self):
        # Chain of 70 files: events.jsonl -> events.69.jsonl -> ... -> events.1.jsonl
        self._write_events(
            "cop-long-rot",
            _start("cop-long-rot", cwd="/work/long-rot") + _usage_rec("gpt-5.4", 100, 0, 0, 10, 0, src_sid="cop-long-rot", seq=1, ts=T1),
            filename="events.1.jsonl",
        )
        for i in range(2, 70):
            self._write_events(
                "cop-long-rot",
                _ev("session.journal_link", {"previousFile": f"events.{i - 1}.jsonl"}, ts=T1)
                + _usage_rec("gpt-5.4", 100, 0, 0, 10, 0, src_sid="cop-long-rot", seq=i, ts=T1),
                filename=f"events.{i}.jsonl",
            )
        self._write_events(
            "cop-long-rot",
            _ev("session.journal_link", {"previousFile": "events.69.jsonl"}, ts=T1)
            + _usage_rec("gpt-5.4", 100, 0, 0, 10, 0, src_sid="cop-long-rot", seq=70, ts=T2),
        )
        # Cycle: events.jsonl <-> events.1.jsonl must terminate and count each file once.
        self._write_events(
            "cop-cycle",
            _ev("session.journal_link", {"previousFile": "events.jsonl"}, ts=T1)
            + _start("cop-cycle")
            + _usage_rec("gpt-5.4", 200, 0, 0, 20, 0, src_sid="cop-cycle", seq=1, ts=T1),
            filename="events.1.jsonl",
        )
        self._write_events(
            "cop-cycle",
            _ev("session.journal_link", {"previousFile": "events.1.jsonl"}, ts=T1)
            + _usage_rec("gpt-5.4", 300, 0, 0, 30, 0, src_sid="cop-cycle", seq=2, ts=T2),
        )
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        lr = by_sid["cop-long-rot"]
        self.assertEqual((lr.cwd, lr.request_count, lr.buckets.uncached_input, lr.buckets.generated_output),
                         ("/work/long-rot", 70, 7000, 700))
        cy = by_sid["cop-cycle"]
        self.assertEqual((cy.request_count, cy.buckets.uncached_input, cy.buckets.generated_output), (2, 500, 50))

    def test_broken_chain_missing_file_and_outside_link_are_noted(self):
        # 1) Missing earlier file in rotation chain -> session still measures present records, notes incomplete chain.
        self._write_events("cop-miss-link", (
            _start("cop-miss-link", version="1.0.121")
            + _ev("session.journal_link", {"previousFile": "events.1.jsonl"}, ts=T1)
            + _usage_rec("gpt-5.4", 400, 0, 0, 40, 0, src_sid="cop-miss-link", seq=2, ts=T2)
        ))
        # Outside file that MUST NOT be read via ../ or symlink.
        outside = self.root / "session-state" / "outside.jsonl"
        outside.parent.mkdir(parents=True, exist_ok=True)
        outside.write_text(_usage_rec("gpt-5.4", 9999, 0, 0, 999, 0, src_sid="cop-out", seq=1, ts=T0), encoding="utf-8")
        # 2) Path traversal ../outside.jsonl -> not followed, noted.
        self._write_events("cop-dotdot", (
            _start("cop-dotdot", version="1.0.121")
            + _ev("session.journal_link", {"previousFile": "../outside.jsonl"}, ts=T1)
            + _usage_rec("gpt-5.4", 200, 0, 0, 20, 0, src_sid="cop-dotdot", seq=2, ts=T2)
        ))
        # 3) Symlink inside session dir pointing outside -> resolved path is outside, not followed, noted.
        ev_sym = self._write_events("cop-sym-out", (
            _start("cop-sym-out", version="1.0.121")
            + _ev("session.journal_link", {"previousFile": "events.1.jsonl"}, ts=T1)
            + _usage_rec("gpt-5.4", 300, 0, 0, 30, 0, src_sid="cop-sym-out", seq=2, ts=T2)
        ))
        (ev_sym.parent / "events.1.jsonl").symlink_to(outside)

        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        self.assertEqual(set(by_sid), {"cop-miss-link", "cop-dotdot", "cop-sym-out"})
        self.assertEqual(by_sid["cop-miss-link"].buckets.uncached_input, 400)
        self.assertEqual(by_sid["cop-dotdot"].buckets.uncached_input, 200)
        self.assertEqual(by_sid["cop-sym-out"].buckets.uncached_input, 300)
        for sid in ("cop-miss-link", "cop-dotdot", "cop-sym-out"):
            self.assertEqual(by_sid[sid].status, "MEASURED")
            self.assertTrue(by_sid[sid].format_issues, sid)
        warns = log_format.format_warnings(recs)
        texts = " | ".join(log_format.warning_text(w) for w in warns)
        self.assertIn("incomplete", texts.lower())
        self.assertIn("outside", texts.lower())

    def test_unreadable_corrupt_or_locked_db_warns_while_events_still_count(self):
        # 1) Corrupt session-store.db -> 1 NOT_READ record naming session-store.db, while event sessions still count.
        self._write_events("cop-ev-ok", (
            _start("cop-ev-ok") + _usage_rec("gpt-5.4", 500, 100, 0, 50, 0, src_sid="cop-ev-ok", seq=1, ts=T1)
        ))
        bad_db = self.root / "session-store.db"
        bad_db.write_bytes(b"corrupt copilot db")
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        ok = [r for r in recs if r.session_id == "cop-ev-ok"]
        bad = [r for r in recs if r.status == log_format.NOT_READ]
        self.assertEqual(len(ok), 1)
        self.assertEqual((ok[0].status, ok[0].buckets.uncached_input), ("MEASURED", 400))
        self.assertEqual(len(bad), 1)
        warns = log_format.format_warnings(recs)
        self.assertEqual([(w["agent"], w["field"], w["problem"], w["sessions_not_measured"]) for w in warns],
                         [("copilot", "session-store.db", "unreadable", 1)])

        # 2) Locked session-store.db during build -> build succeeds, event session counted, DB warned, unlocked run recovers.
        w = World(self)
        croot = w.home / ".copilot"
        p = croot / "session-state" / "cop-ev" / "events.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text(_start("cop-ev", cwd=str(w.repos[0]), ts=_iso(w.now))
                     + _usage_rec("gpt-5.4", 600, 0, 0, 60, 0, src_sid="cop-ev", seq=1, ts=_iso(w.now + 5)),
                     encoding="utf-8")
        _make_store_db(
            croot / "session-store.db",
            [(1, "cop-db-only", 0, "gpt-5.4", "gpt-5.4", 350, 35, 0, 0, 0, 0, _iso(w.now + 10))],
            [("cop-db-only", str(w.repos[0]), "demo/r", "main", _iso(w.now))],
            wal=False,
        )
        with mock.patch.object(harvesters, "_sqlite_snapshot", side_effect=sqlite3.OperationalError("database is locked")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        ir_locked = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertEqual(ir_locked["totals"]["measured_buckets"]["uncached_input"], 600)
        warns = ir_locked["totals"].get("format_warnings") or []
        self.assertEqual([(f["agent"], f["field"], f["problem"], f["sessions_not_measured"]) for f in warns],
                         [("copilot", "session-store.db", "unreadable", 1)])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
        ir_ok = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertNotIn("format_warnings", ir_ok["totals"])
        self.assertEqual(ir_ok["totals"]["measured_buckets"]["uncached_input"], 950)

    def test_missing_unreadable_and_unknown_format(self):
        # Missing store: clean empty result
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root / "nope")
        self.assertEqual(recs, [])
        # Corrupt DB emits NOT_READ warning without breaking harvest
        bad_db = self.root / "session-store.db"
        bad_db.parent.mkdir(parents=True, exist_ok=True)
        bad_db.write_bytes(b"not a sqlite file")
        # Unknown event type with token counts + malformed usage_record
        self._write_events("cop-odd", (
            _start("cop-odd", version="2.0.0")
            + _ev("session.usage_v2", {"tokenUsage": {"inputTokens": 50, "outputTokens": 10}}, ts=T1)
        ))
        self._write_events("cop-bad-num", (
            _start("cop-bad-num", version="2.0.0")
            + _ev("session.usage_record", {"usage": {
                "model": "gpt-5.4", "inputTokens": "100", "cacheReadTokens": 0, "cacheWriteTokens": 0, "outputTokens": 10,
            }}, ts=T1)
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, copilot_root=self.root)
        warns = log_format.format_warnings(recs)
        self.assertEqual(
            [(w["agent"], w["version"], w["field"], w["problem"], w["sessions_not_measured"]) for w in warns],
            [
                ("copilot", "2.0.0", "inputTokens", "not a number", 1),
                ("copilot", "2.0.0", "session.usage_v2", "unknown record type", 1),
                ("copilot", None, "session-store.db", "unreadable", 1),
            ],
        )
        self.assertTrue(all(r.status == log_format.NOT_READ for r in recs))

    def test_build_incremental_and_shareable(self):
        w = World(self)
        croot = w.home / ".copilot"
        p = croot / "session-state" / "cop-b1" / "events.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text(_start("cop-b1", cwd=str(w.repos[0]), ts=_iso(w.now))
                     + _usage_rec("gpt-5.4", 600, 100, 50, 90, 20, src_sid="cop-b1", seq=1, ts=_iso(w.now + 5)),
                     encoding="utf-8")
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
            ir1 = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
            ir2 = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertEqual(ir1["totals"]["measured_buckets"], ir2["totals"]["measured_buckets"])
        self.assertEqual(ir1["totals"]["measured_buckets"]["uncached_input"], 450)
        sh = json.loads((w.out / "shareable-ir.json").read_text(encoding="utf-8"))
        self.assertEqual([m["provider"] for m in sh["models"]], ["copilot"])
        self.assertIn('data-provider="copilot"', (w.out / "observatory.html").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
