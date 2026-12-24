"""#332: Codex capture. Fixtures under tests/fixtures/codex332 are key/usage-only copies of real rollouts
(no message text; ids, cwd and git replaced by placeholders)."""
from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokenblame.harvesters import harvest_all, parse_codex_rollout
from tokenblame.joiner import build_observatory_ir
from tokenblame.schema import PRICING_REFERENCES, resolve_model_pricing

FIX = Path(__file__).parent / "fixtures" / "codex332"


def _copy_fixtures(codex_root: Path) -> None:
    d = codex_root / "sessions" / "2026" / "12" / "12"
    d.mkdir(parents=True)
    for p in FIX.glob("rollout-*.jsonl"):
        shutil.copy(p, d / p.name)


def _thread_db(codex_root: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(str(codex_root / "state_5.sqlite"))
    conn.execute("CREATE TABLE threads (id TEXT, model TEXT, tokens_used INTEGER, created_at INTEGER, cwd TEXT,"
                 " git_sha TEXT, git_branch TEXT, git_origin_url TEXT, source TEXT)")
    conn.executemany("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


class RealShapeRollouts(unittest.TestCase):
    def test_every_fixture_yields_measured_records_per_model(self):
        mixed = parse_codex_rollout(FIX / "rollout-mixed_models.jsonl")
        self.assertTrue(mixed and all(r.bucket_fidelity == "4_bucket" for r in mixed))
        for name, model in (("astra_vscode", "gpt-6.3-astra"), ("sol_vscode", "gpt-6.2-sol"),
                            ("auto_review_subagent", "codex-auto-review")):
            recs = parse_codex_rollout(FIX / f"rollout-{name}.jsonl")
            self.assertEqual({r.model for r in recs}, {model}, name)
            self.assertTrue(all(r.bucket_fidelity == "4_bucket" and r.request_count > 0 for r in recs), name)

    def test_subagent_rollout_is_sidechain_linked_to_parent(self):
        (rec,) = parse_codex_rollout(FIX / "rollout-auto_review_subagent.jsonl")
        self.assertTrue(rec.is_sidechain)
        self.assertEqual(rec.parent_session_id, "fixture-parent-0000-0000-000000000000")
        (main,) = parse_codex_rollout(FIX / "rollout-astra_vscode.jsonl")
        self.assertFalse(main.is_sidechain)
        self.assertIsNone(main.parent_session_id)


class PricingTable(unittest.TestCase):
    def test_overhead_and_terra_ids_are_unpriced_with_a_recorded_reason(self):
        self.assertEqual(resolve_model_pricing("codex-auto-review"), (None, "unpriced"))
        self.assertEqual(resolve_model_pricing("gpt-6.1-terra"), (None, "unpriced"))
        for key in ("gpt-6.1-terra", "codex-auto-review"):
            ref = PRICING_REFERENCES[key]
            self.assertEqual(ref["basis"], "unpriced", key)
            self.assertIsNone(ref["source_url"], key)
            self.assertTrue(ref["rule"], key)


class SqliteFailureIsReported(unittest.TestCase):
    def test_unreadable_threads_db_is_flagged_not_silently_empty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / ".codex"
            _copy_fixtures(root)
            (root / "state_5.sqlite").write_bytes(b"this is not a sqlite database" * 10)
            recs, stats = harvest_all(Path(td) / "cache.sqlite", claude_root=None, codex_root=root,
                                      use_default_roots=False)
            self.assertTrue(stats.get("codex_sqlite_error"))
            self.assertEqual(stats["codex_sqlite_only"], 0)
            self.assertTrue(any(r.provider == "codex" for r in recs))  # rollouts still harvested


class RolesAndSqliteOnly(unittest.TestCase):
    def test_sqlite_diagnostics_keep_raw_totals_separate(self):
        from tokenblame.render import render_observatory_html
        recs, t = self._ir()
        diag = t["codex_sqlite_diagnostics"]
        measured = sum(r.buckets.total_measured_tokens for r in recs if "astra_vscode" in r.session_id)
        self.assertEqual(diag["overlap_threads"], 1)
        self.assertEqual(diag["overlap_sqlite_tokens"], 9_999_999)
        self.assertEqual(diag["overlap_rollout_tokens"], measured)
        self.assertAlmostEqual(diag["sqlite_to_rollout_ratio"], 9_999_999 / measured, places=4)
        self.assertEqual(diag["sqlite_only_max"], 5_000_000)
        self.assertEqual(t["codex_sqlite_cumulative_tokens_unbucketed"], 5_040_000)
        ir = build_observatory_ir(recs, [], [], {}, {"codex_sqlite_diagnostics": diag}, discover_repos=False)
        html = render_observatory_html(ir)
        self.assertTrue("threads.tokens_used" in html and "overlap" in html)

    def _ir(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name) / ".codex"
        _copy_fixtures(root)
        # one sqlite-only worker thread, one sqlite-only guardian thread, one thread that has a rollout
        _thread_db(root, [
            ("t-astra-only", "gpt-6.2-astra", 5_000_000, 1796900000, "/fixture/x", None, None, None, "vscode"),
            ("t-guard-only", "codex-auto-review", 40_000, 1796900100, "/fixture/x", None, None, None,
             json.dumps({"subagent": {"other": "guardian"}})),
            ("fixture-astra_vscode-0000-0000-000000000000", "gpt-6.3-astra", 9_999_999, 1796900200,
             "/fixture/x", None, None, None, "vscode"),
        ])
        recs, stats = harvest_all(Path(td.name) / "cache.sqlite", claude_root=None, codex_root=root,
                                  use_default_roots=False)
        self.assertEqual(stats["codex_sqlite_only"], 2)
        ir = build_observatory_ir(sessions=recs, commits=[], episodes=[], repo_map={}, harvest_stats=stats,
                                  discover_repos=False)
        return recs, ir["totals"]

    def test_sqlite_only_threads_are_broken_out_by_model(self):
        _recs, t = self._ir()
        by = t["codex_sqlite_only_by_model"]
        self.assertEqual(by["gpt-6.2-astra"]["threads"], 1)
        self.assertEqual(by["gpt-6.2-astra"]["tokens"], 5_000_000)
        self.assertEqual(by["codex-auto-review"]["tokens"], 40_000)
        self.assertNotIn("gpt-6.3-astra", by)  # its rollout was harvested: not double counted

    def test_auto_review_is_counted_separately_from_workers(self):
        _recs, t = self._ir()
        roles = t["codex_roles"]
        self.assertEqual(roles["auto_review"]["exact_sessions"], 1)
        self.assertEqual(roles["auto_review"]["sqlite_only_threads"], 1)
        self.assertEqual(roles["auto_review"]["sqlite_only_tokens"], 40_000)
        self.assertEqual(roles["worker"]["sqlite_only_threads"], 1)
        self.assertEqual(roles["worker"]["sqlite_only_tokens"], 5_000_000)
        self.assertEqual(roles["worker"]["exact_sessions"], 3)  # astra + sol + mixed fixtures
        self.assertGreater(roles["worker"]["exact_tokens"], 0)

    def test_sqlite_only_records_are_sidechain_for_guardian_threads(self):
        recs, _t = self._ir()
        by_id = {r.session_id: r for r in recs}
        self.assertTrue(by_id["t-guard-only"].is_sidechain)
        self.assertFalse(by_id["t-astra-only"].is_sidechain)


if __name__ == "__main__":
    unittest.main()
