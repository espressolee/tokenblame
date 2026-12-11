"""v2.3 telemetry tiers and blind-spot / non-token columns, plus their store and summary plumbing.

Control-plane paths and the handoff board are opt-in settings; unset, their columns say what is
missing instead of reporting a number. All fixtures are SYNTHETIC with generic paths.
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from tokenblame.cli import summary_command
from tokenblame.columns import (
    column_report,
    columns_headline,
    control_plane_cost_share,
    flagship_tier2_share,
    gate_dwell_share,
    output_tok_per_diff_byte,
    rounds_to_merge,
    ttl_cliff,
)
from tokenblame.joiner import build_observatory_ir
from tokenblame.redact import build_shareable_ir
from tokenblame.render import render_observatory_html
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_local_tz
from tokenblame.store import query_window_rows, write_observatory_store
from tokenblame.telemetry import loop_inflation, prefix_health

T0 = dt.datetime(2026, 12, 1, 1, 0, 0, tzinfo=dt.timezone.utc)
CONTROL = "/home/dev/.agents/control-bot"


def _trow(model, turns, early_fresh, early_cached, fresh, cached, attribution="REPO_EXPLORATION",
          streak=1, repeat=1, epoch=0.0, early=True, fired=False):
    fx = {"turns": turns, "max_streak": streak, "max_repeat": repeat,
          "retry_window": {"fired": fired, "kind": "burst" if fired else None, "label": "Bash:pytest" if fired else None,
                           "count": 9 if fired else 0, "reason": "burst Bash:pytest in 9/16 turns" if fired else None}}
    if early:
        fx["early_turns"] = {"n": min(2, turns), "fresh_input": early_fresh, "cached_read": early_cached}
    return {"session_id": f"{model}-{turns}-{fresh}", "model": model, "status": "MEASURED",
            "bucket_fidelity": "4_bucket", "request_count": turns, "attribution": attribution,
            "buckets": {"fresh_input": fresh, "cached_read": cached}, "forensics": fx, "epoch_sec": epoch,
            "linked_oids": [], "linked_episodes": [], "repo_name": "demo"}


class TestTier1PrefixHealth(unittest.TestCase):
    def test_cold_prefix_hit_rate_by_model_and_short_sessions(self):
        rows = [
            _trow("opus", 2, 900, 100, 900, 100),
            _trow("opus", 40, 100, 900, 5000, 95000),
            _trow("sonnet", 3, 500, 500, 500, 500),
            _trow("sonnet", 10, 0, 0, 10, 10, early=False),
        ]
        ph = prefix_health(rows)
        opus = ph["by_model"]["opus"]
        self.assertAlmostEqual(opus["turns_1_2"]["hit_rate"], 1000 / 2000)
        self.assertEqual(opus["turns_1_2"]["sessions"], 2)
        self.assertAlmostEqual(opus["short_sessions"]["hit_rate"], 100 / 1000)
        self.assertEqual(opus["short_sessions"]["sessions"], 1)
        son = ph["by_model"]["sonnet"]
        self.assertEqual(son["turns_1_2"]["sessions"], 1)
        self.assertEqual(son["turns_1_2"]["missing_early_turn_sessions"], 1)
        self.assertEqual(ph["coverage"], {"measured_sessions": 4, "with_early_turns": 3})
        self.assertAlmostEqual(ph["overall"]["turns_1_2"]["hit_rate"], 1500 / 3000)

    def test_no_data_is_unmeasured_not_zero(self):
        ph = prefix_health([_trow("opus", 3, 0, 0, 0, 0, early=False)])
        self.assertIsNone(ph["overall"]["turns_1_2"]["hit_rate"])
        self.assertEqual(ph["overall"]["turns_1_2"]["status"], "UNMEASURED")
        self.assertIn("forensics.early_turns", ph["overall"]["turns_1_2"]["missing_denominator"])


class TestTier2LoopInflation(unittest.TestCase):
    def test_cached_read_per_verified_outcome_and_retry_loop_flag(self):
        now = dt.datetime(2026, 12, 9, 12, tzinfo=dt.timezone.utc).timestamp()
        rows = [
            _trow("opus", 25, 0, 0, 10, 1_000_000, attribution="VERIFIED_OUTCOME", streak=20, repeat=20, epoch=now - 3600,
                  fired=True),
            _trow("opus", 25, 0, 0, 10, 3_000_000, streak=19, repeat=31, epoch=now - 3 * 86400, fired=True),
            # v2.4: whole-session size alone (x=300) is not a retry loop
            _trow("opus", 25, 0, 0, 10, 2_000_000, attribution="VERIFIED_OUTCOME", streak=40, repeat=300, epoch=now),
        ]
        rows[0]["linked_oids"] = ["a" * 40]
        rows[2]["linked_oids"] = ["a" * 40, "b" * 40]
        li = loop_inflation(rows, now_epoch=now)
        self.assertEqual(li["cached_read_total"], 6_000_000)
        self.assertEqual(li["verified_outcome_sessions"], 2)
        self.assertEqual(li["cached_read_per_verified_session"], 3_000_000)
        self.assertEqual(li["distinct_verified_outcomes"], 2)
        rl = li["retry_loop"]
        self.assertEqual(rl["thresholds"], {"window_turns": 16, "burst_min_turns": 8, "consecutive_failures_min": 5})
        self.assertEqual(rl["flagged_sessions"], 2)
        self.assertEqual(rl["live_24h_flagged"], 1)
        self.assertEqual({f["label"] for f in rl["top"]}, {"Bash:pytest"})

    def test_zero_verified_outcomes_names_denominator(self):
        li = loop_inflation([_trow("opus", 3, 0, 0, 1, 50)], now_epoch=0)
        self.assertIsNone(li["cached_read_per_verified_session"])
        self.assertIn("VERIFIED_OUTCOME", li["missing_denominator"])

    def test_legacy_rows_are_not_evaluated(self):
        # v2.4: rows parsed before the windowed detector carry whole-session counters only; they are counted,
        # never flagged (the old x>30 rule flagged long healthy sessions).
        for label in ("RETRY_LOOP(Bash:grep x31)", "FAILURE_LOOP(Bash:pytest x31, err=9/12)",
                      "ITERATION_LOOP(Bash:pytest x31, ok=9/9)"):
            r = _trow("opus", 50, 0, 0, 1, 1)
            r["forensics"] = {"loop_warning": label, "max_repeat": 31}
            li = loop_inflation([r], now_epoch=0)
            self.assertEqual(li["retry_loop"]["flagged_sessions"], 0, label)
            self.assertEqual(li["retry_loop"]["legacy_rows_not_evaluated"], 1, label)


def _crow(model="claude-opus-5-5", cost=1.0, cwd="/home/dev/projects/demo", provider="claude", **fx):
    return {"session_id": f"{model}-{cost}-{cwd}", "model": model, "provider": provider, "status": "MEASURED",
            "bucket_fidelity": "4_bucket", "api_equiv_cost_usd": cost, "cwd": cwd, "canonical_repo_root": cwd,
            "buckets": {"generated_output": fx.pop("gen", 0), "reasoning_output": fx.pop("reas", 0)},
            "linked_oids": fx.pop("linked", []), "forensics": fx or None}


class TestColumns(unittest.TestCase):
    def test_ttl_cliff_share_flag_and_1h_payoff(self):
        rows = [
            _crow(ttl={"cache_write_total": 2000, "cache_write_5m": 2000, "cache_write_1h": 0,
                       "spike_cache_write_after_gap": 1000, "spike_cache_write_300_3600s": 1000,
                       "gaps_gt_300s": 1, "gaps_300_3600s": 1, "gaps_gt_3600s": 0}),
            _crow(ttl={"cache_write_total": 8000, "cache_write_5m": 8000, "cache_write_1h": 0,
                       "spike_cache_write_after_gap": 0, "spike_cache_write_300_3600s": 0,
                       "gaps_gt_300s": 0, "gaps_300_3600s": 0, "gaps_gt_3600s": 0}),
            _crow(),
        ]
        out = ttl_cliff(rows)
        self.assertAlmostEqual(out["ttl_cliff_cache_write_share"], 1000 / 10000)
        self.assertFalse(out["flag_above_10pct"])
        self.assertEqual(out["sessions_without_ttl_data"], 1)
        self.assertEqual(out["multipliers"]["write_1h"], 2.0)
        cands = out["one_hour_ttl_pays_off"]
        self.assertEqual(len(cands), 1)
        # 5m: 1.25 x 2000 = 2500 input-token equivalents; 1h: 2.0 x (2000 - 1000) = 2000
        self.assertEqual(cands[0]["cost_5m_input_equiv"], 2500)
        self.assertEqual(cands[0]["cost_1h_input_equiv"], 2000)
        self.assertAlmostEqual(cands[0]["saving_usd"], 500 * 4.0 / 1e6)
        rows[0]["forensics"]["ttl"]["spike_cache_write_after_gap"] = 1500
        self.assertTrue(ttl_cliff(rows)["flag_above_10pct"])

    def test_control_plane_share_needs_configured_paths(self):
        rows = [_crow(cost=20.0, cwd=CONTROL), _crow(cost=80.0), _crow(cost=None)]
        off = control_plane_cost_share(rows, patterns=[])
        self.assertIsNone(off["control_plane_cost_share"])
        self.assertIn("TOKENBLAME_CONTROL_PLANE_PATHS", off["missing_denominator"])
        out = control_plane_cost_share(rows, patterns=["/home/dev/.agents/control-*"])
        self.assertAlmostEqual(out["control_plane_cost_share"], 0.20)
        self.assertTrue(out["red_flag_above_15pct"])
        self.assertEqual(out["unpriced_rows"], 1)
        with mock.patch.dict(os.environ, {"TOKENBLAME_CONTROL_PLANE_PATHS": CONTROL}):
            self.assertAlmostEqual(control_plane_cost_share(rows)["control_plane_cost_share"], 0.20)

    def test_flagship_tier2_share(self):
        rows = [_crow("claude-opus-5-5", 30.0), _crow("gpt-6.2-astra", 10.0), _crow("gemini-pro-orchestrator", None),
                _crow("claude-sonnet-5-5", 60.0)]
        out = flagship_tier2_share(rows)
        self.assertAlmostEqual(out["flagship_tier2_share"], 0.40)
        self.assertTrue(out["warn_above_25pct"])
        self.assertEqual(out["unpriced_flagship_rows"], 1)

    def test_output_tok_per_diff_byte(self):
        rows = [_crow(gen=1000, linked=["a" * 40, "b" * 40]), _crow(gen=500, linked=["c" * 40]), _crow(gen=9)]
        out = output_tok_per_diff_byte(rows, {"a" * 40: 300, "b" * 40: 200})
        self.assertAlmostEqual(out["output_tok_per_diff_byte"], 1000 / 500)
        self.assertEqual(out["linked_commits_without_diff_bytes"], 1)
        self.assertEqual(out["diff_bytes"], 500)

    def test_rounds_to_merge_from_commit_subjects(self):
        commits = [
            {"subject": "feat(app): item 139 plugin", "repos": ["app"], "epoch_sec": 1},
            {"subject": "test+docs(139 R2): repair", "repos": ["app"], "epoch_sec": 2},
            {"subject": "fix(app): item 139 R3 - close MAJOR-1", "repos": ["app"], "epoch_sec": 3},
            {"subject": "fix(app): item 139 R4 - close MAJOR-4", "repos": ["app"], "epoch_sec": 4},
            {"subject": "feat: item 200 initial", "repos": ["app"], "epoch_sec": 5},
            {"subject": "Fix crash (#12345)", "repos": ["lib"], "epoch_sec": 6},
        ]
        out = rounds_to_merge(commits)
        by = {r["item"]: r for r in out["items"]}
        self.assertEqual(by["app:139"]["rounds"], 3)
        self.assertTrue(by["app:139"]["loop_3_7"])
        self.assertEqual(by["app:200"]["rounds"], 0)
        self.assertEqual(out["loop_items"], 1)

    def test_gate_dwell_share_reads_the_configured_board_only(self):
        def at(h):
            return (T0 + dt.timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertIsNone(gate_dwell_share(None)["gate_dwell_share"])
        self.assertIn("TOKENBLAME_WB_ROOT", gate_dwell_share(None)["missing_denominator"])
        with tempfile.TemporaryDirectory() as td:
            wb = Path(td)
            (wb / "board" / "handoff").mkdir(parents=True)
            (wb / "board" / "decisions").mkdir(parents=True)
            ev = [{"id": "H1", "event": "open", "at": at(0)}, {"id": "H1", "event": "claim", "at": at(1)},
                  {"id": "H1", "event": "blocked", "at": at(2)}, {"id": "H1", "event": "note", "at": at(3)},
                  {"id": "H1", "event": "claim", "at": at(5)}, {"id": "H1", "event": "done", "at": at(10)},
                  {"id": "H2", "event": "open", "at": at(0)}]
            (wb / "board" / "handoff" / "line.jsonl").write_text("".join(json.dumps(e) + "\n" for e in ev))
            dec = [{"id": "D1", "event": "propose", "at": at(0)}, {"id": "D1", "event": "decide", "at": at(2)}]
            (wb / "board" / "decisions" / "line.jsonl").write_text("".join(json.dumps(e) + "\n" for e in dec))
            out = gate_dwell_share(wb)
        self.assertAlmostEqual(out["gate_dwell_share"], 3 / 10)
        self.assertEqual(out["resolved_items"], 1)
        self.assertEqual(out["open_items_excluded"], 1)
        self.assertEqual(out["decision_waits"]["n"], 1)
        self.assertAlmostEqual(out["decision_waits"]["median_wait_h"], 2.0)

    def test_headline_and_report_shapes(self):
        rows = [_crow(cost=10.0, cwd=CONTROL, reas=7, ttl={"cache_write_total": 100, "spike_cache_write_after_gap": 30}),
                _crow(cost=30.0, reas=3)]
        with mock.patch.dict(os.environ, {"TOKENBLAME_CONTROL_PLANE_PATHS": CONTROL}):
            h = columns_headline(rows)
        self.assertAlmostEqual(h["ttl_cliff_cache_write_share"], 0.3)
        self.assertEqual(h["claude_reasoning_output"], 10)
        self.assertAlmostEqual(h["control_plane_cost_share"], 0.25)
        rep = column_report(rows, {}, [], None)
        for key in ("ttl_cliff", "claude_reasoning", "output_per_diff_byte", "control_plane", "compaction",
                    "rounds_to_merge", "flagship_tier2", "gate_dwell"):
            self.assertIn(key, rep)


class TestStoreAndSummary(unittest.TestCase):
    def test_sessions_fact_split_columns_and_window_rows(self):
        s = SessionRecord(session_id="s", provider="claude", model="claude-opus-5-5", status="MEASURED",
                          bucket_fidelity="4_bucket", day="2026-12-01", timestamp="2026-12-01T10:00:00+09:00",
                          buckets=TokenBuckets(uncached_input=7, cache_write=93, cached_read=5, visible_output=1))
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "o.sqlite"
            write_observatory_store(db, {"totals": {}}, [s], [{"oid": "a" * 40, "diff_bytes": 321}], [])
            conn = sqlite3.connect(db)
            row = conn.execute("SELECT uncached_input, cache_write, fresh_input FROM sessions_fact").fetchone()
            dbytes = conn.execute("SELECT diff_bytes FROM commits_fact").fetchone()[0]
            conn.close()
            rows = query_window_rows(db, cutoff_day="2026-11-30")
            self.assertEqual(query_window_rows(db, cutoff_day="2026-12-02"), [])
        self.assertEqual(row, (7, 93, 100))
        self.assertEqual(dbytes, 321)
        self.assertEqual([r["session_id"] for r in rows], ["s"])

    def test_joiner_diff_bytes_ir_tiers_summary_render_and_shareable(self):
        now = dt.datetime.now(resolve_local_tz())
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td).resolve() / "demo"
            repo.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(GIT_AUTHOR_NAME="D", GIT_AUTHOR_EMAIL="d@e", GIT_COMMITTER_NAME="D", GIT_COMMITTER_EMAIL="d@e")
            subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True, env=env)
            (repo / "f.py").write_text("x = 1\n" * 50)
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", "commit", "-q", "-m",
                            "item 7 R2 fix"], check=True, env=env)
            oid = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True,
                                 text=True, env=env).stdout.strip()
            s = SessionRecord(session_id="s1", provider="claude", model="claude-opus-5-5", status="MEASURED",
                              bucket_fidelity="4_bucket", day=now.date().isoformat(), timestamp=now.isoformat(),
                              epoch_sec=now.timestamp(), cwd=str(repo), request_count=2, transcript_oids=[oid],
                              buckets=TokenBuckets(uncached_input=1000, cache_write=0, cached_read=3000,
                                                   visible_output=400, reasoning_output=100))
            s.forensics = {"turns": 2, "early_turns": {"n": 2, "fresh_input": 1000, "cached_read": 3000},
                           "max_streak": 25, "max_repeat": 25, "top_spikes": [], "tool_counts": {},
                           "loop_warning": None,
                           "retry_window": {"fired": True, "kind": "burst", "label": "mcp__acme__lookup",
                                            "count": 9, "reason": "burst mcp__acme__lookup in 9/16 turns"},
                           "ttl": {"cache_write_total": 1000, "cache_write_5m": 1000, "cache_write_1h": 0,
                                   "spike_cache_write_after_gap": 200, "spike_cache_write_300_3600s": 200,
                                   "gaps_gt_300s": 1, "gaps_300_3600s": 1, "gaps_gt_3600s": 0}}
            c = {"oid": oid, "short_oid": oid[:8], "day": now.date().isoformat(), "epoch_sec": now.timestamp(),
                 "clock_ts": now.isoformat(), "lanes": ["Projects"], "repos": ["demo"], "repo_root": str(repo),
                 "subject": "item 7 R2 fix"}
            ir = build_observatory_ir([s], [c], [], {str(repo): ("Projects", "demo")}, {}, discover_repos=False,
                                      compute_survival=False)
            commit = next(cc for d in ir["feed"] for cc in d["commit_list"])
            self.assertGreater(commit["diff_bytes"], 300)
            self.assertIn("prefix_health", ir)
            self.assertEqual(ir["loop_inflation"]["retry_loop"]["flagged_sessions"], 1)
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")
            write_observatory_store(out_dir / "observatory.sqlite", ir, [s],
                                    [cc for d in ir["feed"] for cc in d["commit_list"]], [])
            with redirect_stdout(io.StringIO()):
                payload = summary_command(out_dir, Path(td), Path(td), days=7, as_json=True)
            with redirect_stdout(io.StringIO()) as buf:
                summary_command(out_dir, Path(td), Path(td), days=7, as_json=False)
            html = render_observatory_html(ir)
            sh = build_shareable_ir(ir, salt="t")
        self.assertAlmostEqual(payload["prefix_health"]["by_model"]["claude-opus-5-5"]["turns_1_2"]["hit_rate"], 0.75)
        self.assertIn("retry_loop", payload["loop_inflation"])
        self.assertAlmostEqual(payload["ttl_cliff"]["ttl_cliff_cache_write_share"], 0.2)
        self.assertEqual(payload["claude_reasoning"]["reasoning_output"], 100)
        self.assertAlmostEqual(payload["output_per_diff_byte"]["output_tok_per_diff_byte"], 500 / commit["diff_bytes"])
        self.assertIn("Tier-1 Prefix Health", buf.getvalue())
        self.assertIn("Tier-1 Prefix Health", html)
        self.assertIn("Tier-2 Loop Inflation", html)
        self.assertIn("75.0%", html)
        top = sh["loop_inflation"]["retry_loop"]["top"][0]
        self.assertTrue(top["session_id"].startswith("sess-"))
        self.assertNotEqual(top["repo"], "demo")
        self.assertEqual(top["label"], "mcp")  # a custom tool name never reaches the shareable report
        self.assertNotIn("acme", json.dumps(sh["loop_inflation"]))


if __name__ == "__main__":
    unittest.main()
