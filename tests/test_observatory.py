"""Comprehensive adversarial unit tests for ai-tokenblame v1.0."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from tokenblame.cli import (
    ack_burn_alert_command,
    build_command,
    open_command,
    precheck_burn_command,
    summary_command,
)
from tokenblame.harvesters import (
    IncrementalCache,
    harvest_all,
    load_antigravity_summaries,
    parse_antigravity_transcript,
    parse_claude_jsonl,
    parse_codex_rollout,
    parse_gemini_cli_chat,
)
from tokenblame.joiner import build_observatory_ir, resolve_cwd_to_repo
from tokenblame.provenance import load_commit_provenance, record_hook_invocation
from tokenblame.render import INTERACTION_SCRIPT, render_observatory_html
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_model_pricing


class TestObservatoryAdversarial(unittest.TestCase):
    def test_trap1_4bucket_accounting(self):
        b = TokenBuckets(
            uncached_input=100,
            cache_write=400,
            cached_read=100_000,
            visible_output=200,
            reasoning_output=300,
        )
        self.assertEqual(b.fresh_input, 500)
        self.assertEqual(b.generated_output, 500)
        self.assertEqual(b.cached_read, 100_000)
        self.assertEqual(b.total_measured_tokens, 101_000)

    def test_official_2026_pricing_opus_5_5_and_fast_mode(self):
        # claude-opus-5-5 standard: $4 in, $5 cache_write, $0.20 cache_read, $20 out
        rates_std, src_std = resolve_model_pricing("claude-opus-5-5", speed_tier="standard")
        self.assertEqual(rates_std, (4.0, 5.0, 0.2, 20.0))
        self.assertEqual(src_std, "official_snapshot")

        # claude-opus-5.5 dotted & fast mode: 2x ($8, $10, $0.40, $40)
        rates_fast, src_fast = resolve_model_pricing("anthropic/claude-opus-5.5", speed_tier="fast")
        self.assertEqual(rates_fast, (8.0, 10.0, 0.4, 40.0))
        self.assertEqual(src_fast, "official_fast_mode")

        # Models with no card row & auto-review must return None (never fabricate). v2.4: claude-fable-* has
        # alias/estimated rows (tests/test_v24.py), so a Mythos id stands in for "not on the card".
        for m in ("claude-mythos-5-2", "codex-auto-review", "unknown-custom-v9"):
            rates_u, src_u = resolve_model_pricing(m)
            self.assertIsNone(rates_u)
            self.assertEqual(src_u, "unpriced")

        # Verified Sol alias
        rates_sol, src_sol = resolve_model_pricing("gpt-daybreak-blue-latest")
        self.assertEqual(rates_sol, (5.0, 6.25, 0.5, 30.0))
        self.assertEqual(src_sol, "verified_sol_alias")

    def test_trap2_codex_rollout_dedup_and_deltas(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.jsonl"
            lines = [
                json.dumps({"type": "session_meta", "timestamp": "2026-11-26T01:00:00Z", "payload": {"id": "sess-1", "cwd": "/tmp/repo", "git": {"sha": "abc1234"}}}),
                json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.1-sol"}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-11-26T01:01:00Z", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 40},
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 40},
                }}}),
                # Duplicate emission -> must be ignored
                json.dumps({"type": "event_msg", "timestamp": "2026-11-26T01:01:01Z", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 40},
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "cache_write_input_tokens": 0, "output_tokens": 100, "reasoning_output_tokens": 40},
                }}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-11-26T01:02:00Z", "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 1500, "cached_input_tokens": 500, "cache_write_input_tokens": 0, "output_tokens": 150, "reasoning_output_tokens": 60},
                    "last_token_usage": {"input_tokens": 500, "cached_input_tokens": 300, "cache_write_input_tokens": 0, "output_tokens": 50, "reasoning_output_tokens": 20},
                }}}),
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            recs = parse_codex_rollout(p)
            self.assertEqual(len(recs), 1)
            r = recs[0]
            self.assertEqual(r.request_count, 2)
            self.assertEqual(r.buckets.cached_read, 500)
            self.assertEqual(r.buckets.fresh_input, 1000)
            self.assertEqual(r.buckets.visible_output, 90)
            self.assertEqual(r.buckets.reasoning_output, 60)
            self.assertEqual(r.buckets.total_measured_tokens, 1650)

    def test_trap3_claude_streaming_dedup_synthetic_and_fast_tier(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "claude.jsonl"
            lines = [
                json.dumps({"sessionId": "s1", "requestId": "req-1", "timestamp": "2026-11-26T02:00:00Z", "cwd": "/tmp/proj", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 500, "output_tokens": 5}}}),
                json.dumps({"sessionId": "s1", "requestId": "req-1", "timestamp": "2026-11-26T02:00:02Z", "cwd": "/tmp/proj", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 500, "output_tokens": 42, "speed": "fast", "output_tokens_details": {"thinking_tokens": 18}}}}),
                json.dumps({"sessionId": "s1", "requestId": "req-syn", "timestamp": "2026-11-26T02:00:03Z", "message": {"model": "<synthetic>", "usage": {"input_tokens": 999, "output_tokens": 999}}}),
            ]
            p.write_text("\n".join(lines), encoding="utf-8")
            recs = parse_claude_jsonl(p)
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0].request_count, 1)
            self.assertEqual(recs[0].speed_tier, "fast")
            self.assertEqual(recs[0].buckets.fresh_input, 110)
            self.assertEqual(recs[0].buckets.cached_read, 500)
            # Anthropic output_tokens=42 includes thinking_tokens=18 -> visible=24, reasoning=18, generated=42
            self.assertEqual(recs[0].buckets.visible_output, 24)
            self.assertEqual(recs[0].buckets.reasoning_output, 18)
            self.assertEqual(recs[0].buckets.generated_output, 42)

    def test_trap4_deleted_jsonl_survives_in_retention_archive(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "claude_proj" / "myproj"
            root.mkdir(parents=True)
            db = Path(td) / "cache.sqlite"
            jf = root / "sess1.jsonl"
            jf.write_text(json.dumps({
                "sessionId": "sess1", "requestId": "r1", "timestamp": "2026-10-01T04:00:00Z",
                "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 500, "output_tokens": 1234}}
            }) + "\n", encoding="utf-8")

            recs1, stats1 = harvest_all(db, claude_root=root.parent, use_default_roots=False)
            self.assertEqual(len(recs1), 1)
            self.assertEqual(recs1[0].buckets.visible_output, 1234)
            self.assertEqual(stats1["retained_purged_files"], 0)

            # Simulate 30-day CLI purge deleting original JSONL
            jf.unlink()
            recs2, stats2 = harvest_all(db, claude_root=root.parent, use_default_roots=False)
            self.assertEqual(len(recs2), 1)
            self.assertEqual(recs2[0].buckets.visible_output, 1234)
            self.assertEqual(stats2["retained_purged_files"], 1)
            self.assertEqual(stats2["retained_purged_records"], 1)

    def test_trap5_linked_worktree_and_deleted_orca_worktree_resolution(self):
        repo_map = {
            "/Users/me/projects/nocheat-merge-gate": ("nocheat", "nocheat-merge-gate"),
            "/Users/me/projects/sample-service": ("Programme", "sample-service"),
        }
        # Deleted Claude linked worktree path
        r1, l1, n1 = resolve_cwd_to_repo(
            "/Users/me/projects/nocheat-merge-gate/.claude/worktrees/w1b-applicability",
            None,
            repo_map,
        )
        self.assertEqual((r1, n1), ("/Users/me/projects/nocheat-merge-gate", "nocheat-merge-gate"))

        # Deleted Orca workspace path
        r2, l2, n2 = resolve_cwd_to_repo(
            "/Users/me/projects/sample-workspace/home/orca/workspaces/sample-service/amphipod",
            None,
            repo_map,
        )
        self.assertEqual((r2, n2), ("/Users/me/projects/sample-service", "sample-service"))

        # Non-git coursework folder
        r3, l3, n3 = resolve_cwd_to_repo("/Users/me/Desktop/4학년 2학기", None, repo_map)
        self.assertIsNone(r3)

    def test_trap6_antigravity_unexposed_never_pollutes_measured(self):
        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "chat.json"
            gp.write_text(json.dumps({
                "sessionId": "g1", "startTime": "2026-11-26T03:00:00Z",
                "messages": [{"type": "gemini", "model": "gemini-2.5-flash", "timestamp": "2026-11-26T03:00:05Z",
                              "tokens": {"input": 1000, "cached": 800, "output": 50, "thoughts": 150, "tool": 10, "total": 1210}}]
            }), encoding="utf-8")
            grecs = parse_gemini_cli_chat(gp)

            ap = Path(td) / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
            ap.parent.mkdir(parents=True)
            ap.write_text(json.dumps({"created_at": "2026-11-26T03:00:00Z", "step_index": 1}) + "\n", encoding="utf-8")
            arecs = parse_antigravity_transcript(ap)

            ir = build_observatory_ir(
                sessions=grecs + arecs,
                commits=[],
                episodes=[],
                repo_map={},
                harvest_stats={},
                discover_repos=False,
            )
            self.assertEqual(ir["totals"]["unexposed_sessions"], 1)
            self.assertEqual(ir["totals"]["measured_buckets"]["generated_output"], 210)

    def test_midnight_cross_day_commit_attribution(self):
        # Session runs at 2026-11-25T23:50:00+09:00, commit lands at 2026-11-26T00:15:00+09:00 (+25m)
        s_ep = dt.datetime.fromisoformat("2026-11-25T23:50:00+09:00").timestamp()
        c_ep = dt.datetime.fromisoformat("2026-11-26T00:15:00+09:00").timestamp()
        repo_root = "/Users/me/projects/demo-repo"
        s = SessionRecord(
            session_id="s-mid", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-25",
            timestamp="2026-11-25T23:50:00+09:00", epoch_sec=s_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=30_000),
        )
        c = {
            "oid": "a" * 40, "short_oid": "a" * 8, "day": "2026-11-26",
            "epoch_sec": c_ep, "clock_ts": "2026-11-26T00:15:00+09:00",
            "lanes": ["Projects"], "repos": ["demo-repo"], "repo_root": repo_root,
            "subject": "fix midnight join",
        }
        ir = build_observatory_ir(
            sessions=[s], commits=[c], episodes=[],
            repo_map={repo_root: ("Projects", "demo-repo")},
            harvest_stats={}, discover_repos=False,
        )
        # Time-window join only: linked, but named as a heuristic stage (not VERIFIED_OUTCOME).
        self.assertEqual(s.causality_tier, "TIME_WINDOW_HEURISTIC")
        self.assertEqual(s.attribution, "WINDOW_OUTCOME")
        self.assertEqual(len(ir["futile_burn"]), 0)

    def test_non_git_and_high_burn_and_conservation_law(self):
        repo_root = "/Users/me/projects/demo-repo"
        now_ep = dt.datetime.fromisoformat("2026-11-26T12:00:00+09:00").timestamp()
        s_non_git = SessionRecord(
            session_id="s-ng", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T12:00:00+09:00", epoch_sec=now_ep,
            cwd="/Users/me/Desktop/4학년 2학기", buckets=TokenBuckets(visible_output=50_000),
        )
        s_high_burn = SessionRecord(
            session_id="s-hb", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T12:00:00+09:00", epoch_sec=now_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=30_000),
        )
        s_review = SessionRecord(
            session_id="s-rev", provider="codex", model="codex-auto-review",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T12:00:00+09:00", epoch_sec=now_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=30_000),
        )
        ir = build_observatory_ir(
            sessions=[s_non_git, s_high_burn, s_review], commits=[], episodes=[],
            repo_map={repo_root: ("Projects", "demo-repo")},
            harvest_stats={}, discover_repos=False,
        )
        self.assertEqual(s_non_git.attribution, "NON_GIT_WORKSPACE")
        self.assertEqual(s_high_burn.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertEqual(s_review.attribution, "REPO_EXPLORATION")
        self.assertEqual(len(ir["futile_burn"]), 1)
        self.assertEqual(ir["futile_burn"][0]["session_id"], "s-hb")

        # Conservation Law: sum across all 4 attribution categories == total measured generated_output
        ab = ir["totals"]["attribution_breakdown"]
        cat_sum = sum(v["generated_output"] for v in ab.values())
        self.assertEqual(cat_sum, ir["totals"]["measured_buckets"]["generated_output"])

    def test_html_csp_sha256_and_xss_escape_and_no_external_urls(self):
        ir = build_observatory_ir(
            sessions=[],
            commits=[{
                "oid": "b" * 40, "short_oid": "b" * 8, "day": "2026-11-26",
                "epoch_sec": 1795660000.0, "clock_ts": "2026-11-26T12:00:00+09:00",
                "lanes": ["Projects"], "repos": ["demo"], "repo_root": "/tmp/demo",
                "subject": '<script>alert("xss")</script>',
            }],
            episodes=[], repo_map={}, harvest_stats={}, discover_repos=False,
        )
        html_out = render_observatory_html(ir)
        expected_b64 = base64.b64encode(hashlib.sha256(INTERACTION_SCRIPT.encode("utf-8")).digest()).decode("ascii")
        self.assertIn(f"script-src 'sha256-{expected_b64}'", html_out)
        self.assertNotIn('<script>alert("xss")</script>', html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)
        self.assertIsNone(re.search(r"(?i)https?://", html_out))

    def test_cli_summary_json_and_open_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            out_dir.mkdir()
            ir = build_observatory_ir([], [], [], {}, {}, discover_repos=False)
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")
            (out_dir / "observatory.html").write_text(render_observatory_html(ir), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                payload = summary_command(out_dir, Path(td) / "none", Path(td) / "none", days=7, as_json=True)
            self.assertEqual(payload["window"], "last_7_days")

            buf2 = io.StringIO()
            with redirect_stdout(buf2), mock.patch.dict(os.environ, {"TOKENBLAME_OPEN_COMMAND": "viewer tab create --url"}):
                info = open_command(out_dir, Path(td) / "none", Path(td) / "none", dry_run=True)
            self.assertIn("tab", info["command"])
            self.assertTrue(info["url"].startswith("file:///"))

    def test_precheck_burn_skips_below_threshold_and_deduplicates_alerts(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            out_dir.mkdir()
            repo_root = "/Users/me/projects/demo-repo"
            today_seoul = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
            today_str = today_seoul.strftime("%Y-%m-%d")
            now_ep = today_seoul.timestamp()

            # 1) Below threshold (10K output < 100K and cost < $25) -> exit 1
            s_low = SessionRecord(
                session_id="s-low", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today_str,
                timestamp=today_seoul.isoformat(), epoch_sec=now_ep,
                cwd=repo_root, buckets=TokenBuckets(visible_output=10_000),
            )
            # Mark manually as HIGH_BURN_NO_COMMIT in IR or trigger >= 25k output:
            # Wait: 26k Opus 5.5 output = $0.52 -> HIGH_BURN_NO_COMMIT, but < min_output=100K and < $25!
            s_med = SessionRecord(
                session_id="s-med", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today_str,
                timestamp=today_seoul.isoformat(), epoch_sec=now_ep,
                cwd=repo_root, buckets=TokenBuckets(visible_output=26_000),
            )
            ir1 = build_observatory_ir([s_low, s_med], [], [], {repo_root: ("Projects", "demo-repo")}, {}, discover_repos=False)
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir1), encoding="utf-8")
            (out_dir / "observatory.html").write_text("<html></html>", encoding="utf-8")

            with redirect_stdout(io.StringIO()):
                rc1 = precheck_burn_command(out_dir, Path(td), Path(td), days=2, min_cost=25.0, min_output=100_000, no_refresh=True)
            self.assertEqual(rc1, 1)
            self.assertFalse((out_dir / "pending_burn_alert.json").exists())

            # 2) Above threshold (150K output >= 100K) -> exit 0 and writes pending_burn_alert.json
            s_big = SessionRecord(
                session_id="s-big", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today_str,
                timestamp=today_seoul.isoformat(), epoch_sec=now_ep,
                cwd=repo_root, buckets=TokenBuckets(visible_output=150_000),
            )
            ir2 = build_observatory_ir([s_big], [], [], {repo_root: ("Projects", "demo-repo")}, {}, discover_repos=False)
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir2), encoding="utf-8")

            with redirect_stdout(io.StringIO()):
                rc2 = precheck_burn_command(out_dir, Path(td), Path(td), days=2, min_cost=25.0, min_output=100_000, no_refresh=True)
            self.assertEqual(rc2, 0)
            self.assertTrue((out_dir / "pending_burn_alert.json").exists())
            alert = json.loads((out_dir / "pending_burn_alert.json").read_text(encoding="utf-8"))
            self.assertEqual(alert["new_sessions_count"], 1)
            self.assertEqual(alert["new_generated_output"], 150_000)

            # 3) Immediate re-run on same IR -> deduplicated -> exit 1 (0 noise!)
            with redirect_stdout(io.StringIO()):
                rc3 = precheck_burn_command(out_dir, Path(td), Path(td), days=2, min_cost=25.0, min_output=100_000, no_refresh=True)
            self.assertEqual(rc3, 1)

    def test_anthropic_effort_suffix_pricing_and_gemini4_unpriced(self):
        rates, src = resolve_model_pricing("claude-opus-5-5-medium")
        self.assertEqual(rates, (4.0, 5.0, 0.2, 20.0))
        self.assertEqual(src, "official_snapshot")

        # v2.4: gemini-4-neon-high is an alias/estimated row; an unknown Gemini 4 variant stays unpriced
        rates_g4, src_g4 = resolve_model_pricing("gemini-4-neon-high")
        self.assertEqual((rates_g4, src_g4), ((3.0, 3.0, 0.15, 15.0), "alias_estimated"))
        rates_x, src_x = resolve_model_pricing("gemini-4-xenon-high")
        self.assertIsNone(rates_x)
        self.assertEqual(src_x, "unpriced")

    def test_parallel_two_sessions_same_repo_1to1_hook_separation(self):
        repo_root = "/Users/me/projects/concurrent-repo"
        now_ep = dt.datetime.fromisoformat("2026-11-26T15:00:00+09:00").timestamp()
        c_oid = "c" * 40
        s_a = SessionRecord(
            session_id="sess-A", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T15:00:00+09:00", epoch_sec=now_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=18_000),
        )
        s_b = SessionRecord(
            session_id="sess-B", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T15:00:00+09:00", epoch_sec=now_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=35_000),
        )
        commit = {
            "oid": c_oid, "short_oid": c_oid[:8], "day": "2026-11-26",
            "epoch_sec": now_ep + 60.0, "clock_ts": "2026-11-26T15:01:00+09:00",
            "lanes": ["Projects"], "repos": ["concurrent-repo"], "repo_root": repo_root,
            "subject": "feat: landed by sess-A",
        }
        prov = [{
            "schema": "gwl-commit-provenance/1.0",
            "epoch_sec": now_ep + 60.0,
            "commit_oid": c_oid,
            "author_epoch": int(now_ep + 60.0),
            "committer_epoch": int(now_ep + 60.0),
            "subject_sha256": hashlib.sha256(b"feat: landed by sess-A").hexdigest(),
            "repo_root": repo_root,
            "provider": "claude",
            "session_id": "sess-A",
            "oid_source": "stdout_oid",
        }]
        ir = build_observatory_ir(
            sessions=[s_a, s_b], commits=[commit], episodes=[],
            repo_map={repo_root: ("Projects", "concurrent-repo")},
            harvest_stats={}, provenance_records=prov, discover_repos=False,
            # writer v3 (#330): receipts grant EXACT only via the opt-in, pre-cutover legacy fallback
            legacy_receipt_fallback=True, legacy_cutover_epoch=4_102_444_800.0,
        )
        self.assertEqual(s_a.attribution, "VERIFIED_OUTCOME")
        self.assertEqual(s_a.causality_tier, "EXACT_HOOK_OID")
        self.assertEqual(s_a.linked_oids, [c_oid])
        self.assertEqual(s_b.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertEqual(s_b.causality_tier, "NONE")
        self.assertEqual(s_b.linked_oids, [])
        self.assertEqual(ir["totals"]["causality_breakdown"]["EXACT_HOOK_OID"], 1)

    def test_rebase_does_not_promote_rewritten_oid_to_exact(self):
        repo_root = "/Users/me/projects/rebase-repo"
        author_ep = 1795665000.0
        old_oid = "1" * 40
        new_oid = "2" * 40
        subj = "refactor: survive git rebase"
        subj_sha = hashlib.sha256(subj.encode("utf-8")).hexdigest()

        s = SessionRecord(
            session_id="sess-rebase", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T14:00:00+09:00", epoch_sec=author_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=12_000),
        )
        rebased_commit = {
            "oid": new_oid, "short_oid": new_oid[:8], "day": "2026-11-26",
            "epoch_sec": author_ep, "clock_ts": "2026-11-26T14:05:00+09:00",
            "lanes": ["Projects"], "repos": ["rebase-repo"], "repo_root": repo_root,
            "subject": subj,
        }
        prov = [{
            "commit_oid": old_oid,
            "author_epoch": int(author_ep),
            "subject_sha256": subj_sha,
            "repo_root": repo_root,
            "session_id": "sess-rebase",
            "epoch_sec": author_ep,
            "oid_source": "stdout_oid",
        }]
        build_observatory_ir(
            sessions=[s], commits=[rebased_commit], episodes=[],
            repo_map={repo_root: ("Projects", "rebase-repo")},
            harvest_stats={}, provenance_records=prov, discover_repos=False,
        )
        # v2.2.4 (audit A2): the receipt's original OID is absent, so a rewritten commit with equal
        # author epoch + subject is never EXACT. The independent time-window tier may still link it.
        self.assertNotEqual(s.causality_tier, "EXACT_HOOK_OID")
        self.assertEqual(s.causality_tier, "TIME_WINDOW_HEURISTIC")

    def test_failed_git_commit_does_not_claim_stale_head(self):
        import os
        import subprocess
        import time

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-git"
            repo.mkdir()
            spool = Path(td) / "commit_provenance.jsonl"
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
            (repo / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, env=env)
            old_ts = str(int(time.time()) - 600)
            old_env = {**env, "GIT_AUTHOR_DATE": old_ts, "GIT_COMMITTER_DATE": old_ts}
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "old commit"], check=True, env=old_env)

            # Non-zero exit or failed commit on stale HEAD -> 0 receipts recorded
            failed_payload = json.dumps({
                "session_id": "s-fail",
                "cwd": str(repo),
                "tool_input": {"command": "git commit -m 'nothing'"},
                "tool_response": {"exit_code": 1},
            })
            self.assertEqual(record_hook_invocation(failed_payload, "claude", spool_path=spool), [])
            # Even if exit_code omitted (Gemini AfterTool) on stale HEAD, recency guard rejects old commit!
            stale_payload = json.dumps({
                "session_id": "s-stale",
                "cwd": str(repo),
                "tool_input": {"command": "git commit -m 'noop'"},
                "tool_response": {},
            })
            self.assertEqual(record_hook_invocation(stale_payload, "gemini_cli", spool_path=spool), [])

            # Now make a fresh commit and verify 1:1 receipt without mutating repo
            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "fresh commit"], check=True, env=env)
            head_oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            ok_payload = json.dumps({
                "session_id": "s-ok",
                "cwd": str(repo),
                "tool_input": {"command": "git commit -am 'fresh commit'"},
                "tool_response": {"exit_code": 0},
            })
            written = record_hook_invocation(ok_payload, "claude", spool_path=spool, env={"TOKENBLAME_PANE_ENV_KEYS": "MY_PANE_KEY", "MY_PANE_KEY": "pane-1"})
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0]["commit_oid"], head_oid)
            self.assertEqual(written[0]["pane_key"], "pane-1")
            loaded = load_commit_provenance(spool)
            self.assertEqual(len(loaded), 1)
            st = subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain=v1"], text=True).strip()
            self.assertEqual(st, "")

    def test_antigravity_exact_tokens_subagent_inheritance_and_estimated_separation(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as td:
            agy_dir = Path(td) / "antigravity"
            brain = agy_dir / "brain"
            db_path = agy_dir / "conversation_summaries.db"
            agy_dir.mkdir(parents=True)
            repo_root = "/Users/me/projects/nocheat-merge-gate"
            home_uri = Path.home().as_uri()  # `file:///C:/Users/x` on Windows; "file://" + str() is no URI there

            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id text PRIMARY KEY, title text, preview text, step_count integer, "
                "last_modified_time datetime, workspace_uris text, status text, source text, "
                "project_id text, agent_name text, parent_conversation_id text, nesting_depth integer)"
            )
            conn.execute("CREATE TABLE conversation_parents (conversation_id TEXT PRIMARY KEY, parent_id TEXT NOT NULL)")
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("parent-exact", "", "", 2, 1000, json.dumps([f"file://{repo_root}"]), "", "", "", "", "", 0),
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("child-est", "", "", 2, 1001, json.dumps([home_uri]), "", "", "", "research", "parent-exact", 1),
            )
            conn.commit()
            conn.close()

            # Parent conversation has exact PLANNER_RESPONSE tokens
            p_log = brain / "parent-exact" / ".system_generated" / "logs" / "transcript.jsonl"
            p_log.parent.mkdir(parents=True)
            p_log.write_text(
                "\n".join([
                    json.dumps({
                        "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-26T04:00:00Z",
                        "model": "claude-opus-5-5-medium", "input_tokens": 1200, "cache_read_tokens": 8000, "output_tokens": 350,
                    }),
                    # Duplicate step emission must dedup cleanly
                    json.dumps({
                        "step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-26T04:00:00Z",
                        "model": "claude-opus-5-5-medium", "input_tokens": 1200, "cache_read_tokens": 8000, "output_tokens": 350,
                    }),
                ]) + "\n",
                encoding="utf-8",
            )

            # Child subagent has legacy text-only transcript_full.jsonl without exact token counts
            c_dir = brain / "child-est" / ".system_generated" / "logs"
            c_dir.mkdir(parents=True)
            (c_dir / "transcript.jsonl").write_text(
                json.dumps({"step_index": 1, "type": "SYSTEM_MESSAGE", "created_at": "2026-11-26T04:01:00Z", "content": "hi"}) + "\n",
                encoding="utf-8",
            )
            (c_dir / "transcript_full.jsonl").write_text(
                "\n".join([
                    json.dumps({"step_index": 1, "type": "SYSTEM_MESSAGE", "created_at": "2026-11-26T04:01:00Z", "content": "a" * 400}),
                    json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-26T04:01:10Z", "thinking": "b" * 200, "tool_calls": []}),
                ]) + "\n",
                encoding="utf-8",
            )

            recs, _ = harvest_all(
                cache_db=Path(td) / "cache.sqlite",
                agy_root=brain,
                agy_db=db_path,
                use_default_roots=False,
            )
            meta = load_antigravity_summaries(db_path)
            self.assertEqual(meta["child-est"]["cwd"], repo_root)

            ir = build_observatory_ir(
                sessions=recs, commits=[], episodes=[],
                repo_map={repo_root: ("nocheat", "nocheat-merge-gate")},
                harvest_stats={}, discover_repos=False,
            )
            # Only exact parent enters measured 4-bucket sums; child stays in separated estimated_transcript
            self.assertEqual(ir["totals"]["measured_4bucket_sessions"], 1)
            self.assertEqual(ir["totals"]["measured_buckets"]["generated_output"], 350)
            self.assertEqual(ir["totals"]["measured_buckets"]["fresh_input"], 1200)
            self.assertEqual(ir["totals"]["measured_buckets"]["cached_read"], 8000)
            self.assertEqual(ir["totals"]["unexposed_sessions"], 1)
            est = ir["totals"]["estimated_transcript"]
            self.assertEqual(est["sessions"], 1)
            self.assertEqual(est["attributed_repo_sessions"], 1)
            self.assertGreater(est["est_input_tokens"], 0)
            self.assertGreater(est["est_output_tokens"], 0)

    def test_h46_precheck_burn_fail_closed_exit2_and_defer_ack(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            out_dir.mkdir()
            # 1) Missing IR must return 2 (ERROR), never 1 (healthy skip)
            with redirect_stdout(io.StringIO()):
                rc_miss = precheck_burn_command(out_dir, Path(td), Path(td), no_refresh=True)
            self.assertEqual(rc_miss, 2)
            health = json.loads((out_dir / "precheck_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health["status"], "ERROR")
            self.assertEqual(health["exit_code"], 2)

            # 2) Corrupt JSON IR must return 2 (ERROR)
            (out_dir / "observatory-ir.json").write_text("{corrupt", encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                rc_bad = precheck_burn_command(out_dir, Path(td), Path(td), no_refresh=True)
            self.assertEqual(rc_bad, 2)

            # 3) --defer-ack does not silence alert until ack_burn_alert_command confirms delivery
            repo_root = "/Users/me/projects/demo-repo"
            today_seoul = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
            today_str = today_seoul.strftime("%Y-%m-%d")
            s_big = SessionRecord(
                session_id="s-ack", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today_str,
                timestamp=today_seoul.isoformat(), epoch_sec=today_seoul.timestamp(),
                cwd=repo_root, buckets=TokenBuckets(visible_output=150_000),
            )
            ir = build_observatory_ir([s_big], [], [], {repo_root: ("Projects", "demo-repo")}, {}, discover_repos=False)
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")
            (out_dir / "observatory.html").write_text("<html></html>", encoding="utf-8")

            with redirect_stdout(io.StringIO()):
                rc_a = precheck_burn_command(out_dir, Path(td), Path(td), no_refresh=True, defer_ack=True)
                rc_b = precheck_burn_command(out_dir, Path(td), Path(td), no_refresh=True, defer_ack=True)
            self.assertEqual((rc_a, rc_b), (0, 0))
            with redirect_stdout(io.StringIO()):
                rc_ack = ack_burn_alert_command(out_dir)
                rc_c = precheck_burn_command(out_dir, Path(td), Path(td), no_refresh=True, defer_ack=True)
            self.assertEqual((rc_ack, rc_c), (0, 1))
            health_ok = json.loads((out_dir / "precheck_health.json").read_text(encoding="utf-8"))
            self.assertEqual(health_ok["status"], "OK_NO_BREACH")

    def test_record_hook_rejects_failed_commit_without_exit_code_and_filters_stdout_oid(self):
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "demo-git"
            repo.mkdir()
            spool = Path(td) / "commit_provenance.jsonl"
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
            (repo / "a.txt").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "first commit"], check=True, env=env)
            oid1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            # Failed git commit right after oid1 WITHOUT exit_code in payload -> must NOT claim oid1!
            fail_no_code = json.dumps({
                "session_id": "s-fail-nocode",
                "cwd": str(repo),
                "tool_input": {"command": "git commit -m 'empty'"},
                "tool_response": {"stdout": "On branch main\nnothing to commit, working tree clean\n"},
            })
            self.assertEqual(record_hook_invocation(fail_no_code, "claude", spool_path=spool), [])

            # Second fresh commit within same 120s window -> stdout OID must isolate ONLY oid2!
            (repo / "a.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "second commit"], check=True, env=env)
            oid2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            ok_stdout = json.dumps({
                "session_id": "s-two",
                "cwd": str(repo),
                "tool_input": {"command": "git commit -am 'second commit'"},
                "tool_response": {"stdout": f"[main {oid2[:7]}] second commit\n 1 file changed\n"},
            })
            written = record_hook_invocation(ok_stdout, "claude", spool_path=spool)
            self.assertEqual([w["commit_oid"] for w in written], [oid2])
            self.assertNotIn(oid1, [w["commit_oid"] for w in written])

    def test_episode_day_match_tier_pricing_coverage_and_cross_session_review(self):
        repo_root = "/Users/me/projects/sample-notes"
        now_ep = dt.datetime.fromisoformat("2026-11-15T12:00:00+09:00").timestamp()
        s_unpriced = SessionRecord(
            session_id="sess-ep-only", provider="claude", model="claude-mythos-5-2",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-15",
            timestamp="2026-11-15T12:00:00+09:00", epoch_sec=now_ep,
            cwd=repo_root, buckets=TokenBuckets(visible_output=10_000),
        )
        ep = {
            "episode_id": "ep-codex-rev", "day": "2026-11-15", "created_at": "2026-11-15T03:00:00Z",
            "epoch_sec": now_ep, "line": "sample-notes", "handoff_item": "H1",
            "task": "Codex hostile review check", "model": "claude-opus-5-5",
            "oracle": "outside_review", "oracle_scope": "cross_session_review",
            "d3_burden": {}, "d3_reexplain": 0.0, "d3_corrections": 1.0,
            "d3_blocked_hours": 0.0, "d3_manual_cmds": 0.0, "shas": [], "kind": "episode",
        }
        ir = build_observatory_ir(
            sessions=[s_unpriced], commits=[], episodes=[ep],
            repo_map={repo_root: ("Projects", "sample-notes")},
            harvest_stats={}, discover_repos=False,
        )
        self.assertEqual(s_unpriced.attribution, "VERIFIED_OUTCOME")
        self.assertEqual(s_unpriced.causality_tier, "EPISODE_DAY_MATCH")
        self.assertEqual(ir["totals"]["causality_breakdown"]["EPISODE_DAY_MATCH"], 1)
        self.assertEqual(ir["totals"]["pricing_coverage"]["unpriced_output_pct"], 100.0)
        html_out = render_observatory_html(ir)
        self.assertIn("DAY_EPISODE", html_out)
        self.assertIn("cross-session review", html_out)
        self.assertIn("Artifact-Linked", html_out)

    def test_revert_and_30d_blame_line_survival_detection(self):
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "surv-repo"
            repo.mkdir()
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "t@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "t@example.com",
            }
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)

            # AI Commit 1: adds 10 lines in app.py
            (repo / "app.py").write_text(
                "".join(f"line_{i} = {i}\n" for i in range(1, 11)),
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat: add 10 lines"], check=True, env=env)
            c1_oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            # Human follow-up commit overwrites 3 of the 10 lines -> 7/10 (70.0%) survive at HEAD
            (repo / "app.py").write_text(
                "".join(f"line_{i} = {i}\n" for i in range(1, 8))
                + "".join(f"rewritten_{i} = {i * 10}\n" for i in range(8, 11)),
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "chore: overwrite 3 lines"], check=True, env=env)

            # AI Commit 2: touches docs.md, then gets reverted via `git revert`
            (repo / "docs.md").write_text("broken doc change\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "docs.md"], check=True, env=env)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "feat: fragile change"], check=True, env=env)
            c2_oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            subprocess.run(["git", "-C", str(repo), "revert", "--no-edit", "HEAD"], check=True, env=env)

            rroot = str(repo.resolve())
            now_ep = dt.datetime.now(dt.timezone.utc).timestamp()
            today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d")

            s_active = SessionRecord(
                session_id="s-surv", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today,
                timestamp="2026-11-26T10:00:00+09:00", epoch_sec=now_ep - 120,
                cwd=rroot, git_sha=c1_oid, buckets=TokenBuckets(visible_output=5000),
            )
            s_reverted = SessionRecord(
                session_id="s-revd", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today,
                timestamp="2026-11-26T10:05:00+09:00", epoch_sec=now_ep - 60,
                cwd=rroot, git_sha=c2_oid, buckets=TokenBuckets(visible_output=4000),
            )

            # rc5 (D-A): an unset allow-list now filters by the repo's git identity (here the developer's global
            # user.email, not the fixture author); this test means "no author filter", so it says so.
            from unittest import mock
            with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "none"}):
                ir = build_observatory_ir(
                    sessions=[s_active, s_reverted],
                    commits=[],
                    episodes=[],
                    repo_map={rroot: ("Projects", "surv-repo")},
                    harvest_stats={},
                    cache_db=Path(td) / "cache.sqlite",
                    extra_scan_roots=[Path(td)],
                    discover_repos=True,
                    compute_survival=True,
                )

            self.assertEqual(s_active.outcome_durability, "ACTIVE")
            self.assertEqual(s_reverted.outcome_durability, "REVERTED")
            dur = ir["totals"]["durability"]
            self.assertEqual(dur["ai_attributed_commits"], 2)
            self.assertEqual(dur["ai_reverted_commits"], 1)
            self.assertEqual(dur["commit_survival_pct"], 50.0)
            self.assertEqual(dur["sampled_30d_added_lines"], 10)
            self.assertEqual(dur["sampled_30d_surviving_lines"], 7)
            self.assertEqual(dur["line_survival_30d_pct"], 70.0)

    def test_high_burn_turn_spike_and_retry_loop_forensics_without_arg_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            jf = Path(td) / "loop.jsonl"
            rows = []
            for i in range(1, 10):
                out_tok = 18_000 if i == 6 else 2_000
                rows.append(json.dumps({
                    "sessionId": "s-loop",
                    "requestId": f"req-{i}",
                    "timestamp": f"2026-11-26T05:0{i}:00Z",
                    "cwd": "/Users/me/projects/demo-repo",
                    "message": {
                        "model": "claude-opus-5-5",
                        "content": [{
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {"command": "pytest /secret/dir/vault --token=TOPSECRET_999"},
                        }],
                        "usage": {
                            "input_tokens": 1000,
                            "cache_read_input_tokens": 5000,
                            "output_tokens": out_tok,
                        },
                    },
                }))
            jf.write_text("\n".join(rows) + "\n", encoding="utf-8")
            recs = parse_claude_jsonl(jf)
            self.assertEqual(len(recs), 1)
            fx = recs[0].forensics
            self.assertIsNotNone(fx)
            self.assertEqual(fx["loop_warning"], "RETRY_LOOP(Bash:pytest x9)")
            self.assertEqual(fx["tool_counts"]["Bash:pytest"], 9)
            self.assertEqual(fx["top_spikes"][0]["turn"], 6)
            self.assertEqual(fx["top_spikes"][0]["out"], 18_000)

            ir = build_observatory_ir(
                sessions=recs,
                commits=[],
                episodes=[],
                repo_map={"/Users/me/projects/demo-repo": ("Projects", "demo-repo")},
                harvest_stats={},
                discover_repos=False,
            )
            ir_dump = json.dumps(ir)
            html_out = render_observatory_html(ir)
            self.assertIn("RETRY_LOOP(Bash:pytest x9)", html_out)
            for forbidden in ("/secret/dir", "vault", "TOPSECRET_999"):
                self.assertNotIn(forbidden, ir_dump)
                self.assertNotIn(forbidden, html_out)

    def test_sqlite_store_fast_filtered_summary_matches_ir(self):
        from tokenblame.store import write_observatory_store

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            out_dir.mkdir()
            today = dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).strftime("%Y-%m-%d")
            now_ep = dt.datetime.now(dt.timezone.utc).timestamp()

            s1 = SessionRecord(
                session_id="s-sql-1", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day=today,
                timestamp="2026-11-26T12:00:00+09:00", epoch_sec=now_ep,
                cwd="/Users/me/projects/alpha-repo",
                buckets=TokenBuckets(uncached_input=2000, cached_read=10000, visible_output=30000),
            )
            s2 = SessionRecord(
                session_id="s-sql-2", provider="codex", model="gpt-6.1-sol",
                status="MEASURED", bucket_fidelity="4_bucket", day="2026-09-01",
                timestamp="2026-09-01T12:00:00+09:00", epoch_sec=now_ep - 80 * 86400,
                cwd="/Users/me/projects/beta-repo",
                buckets=TokenBuckets(uncached_input=1000, cached_read=4000, visible_output=5000),
            )
            commits = [{
                "oid": "f" * 40, "short_oid": "f" * 8, "day": today,
                "epoch_sec": now_ep + 30, "clock_ts": "2026-11-26T12:00:30+09:00",
                "lanes": ["Projects"], "repos": ["beta-repo"], "repo_root": "/Users/me/projects/beta-repo",
                "subject": "feat: beta",
            }]
            repo_map = {
                "/Users/me/projects/alpha-repo": ("Projects", "alpha-repo"),
                "/Users/me/projects/beta-repo": ("Projects", "beta-repo"),
            }
            ir = build_observatory_ir([s1, s2], commits, [], repo_map, {}, discover_repos=False)
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")
            (out_dir / "observatory.html").write_text("<html></html>", encoding="utf-8")
            write_observatory_store(
                out_dir / "observatory.sqlite",
                ir,
                [s1, s2],
                [c for fd in ir["feed"] for c in fd["commit_list"]],
                [],
            )

            with redirect_stdout(io.StringIO()):
                sql_7d = summary_command(out_dir, Path(td), Path(td), days=7, lane="alpha", as_json=True)
            self.assertEqual(sql_7d.get("query_engine"), "sqlite_indexed")

            (out_dir / "observatory.sqlite").unlink()
            with redirect_stdout(io.StringIO()):
                json_7d = summary_command(out_dir, Path(td), Path(td), days=7, lane="alpha", as_json=True)
            self.assertEqual(sql_7d["totals"], json_7d["totals"])
            self.assertEqual(sql_7d["top_models"], json_7d["top_models"])

    def test_shareable_mode_leaks_zero_private_paths_repos_or_subjects(self):
        from tokenblame.redact import build_shareable_ir

        rroot = "/Users/alice/private-vault/stealth-alpha-repo"
        now_ep = dt.datetime.fromisoformat("2026-11-26T12:00:00+09:00").timestamp()
        s = SessionRecord(
            session_id="raw-secret-uuid-1234",
            provider="claude",
            model="claude-opus-5-5",
            status="MEASURED",
            bucket_fidelity="4_bucket",
            day="2026-11-26",
            timestamp="2026-11-26T12:00:00+09:00",
            epoch_sec=now_ep,
            cwd=rroot,
            git_branch="secret-branch-v9",
            git_origin_url="git@github.com:alice-corp/stealth-alpha-repo.git",
            buckets=TokenBuckets(uncached_input=4000, cached_read=20000, visible_output=32000),
            forensics={
                "top_spikes": [{"turn": 2, "out": 15000, "fresh_in": 4000, "cache_read": 20000, "tools": ["Bash:pytest"]}],
                "tool_counts": {"Bash:pytest": 6},
                "loop_warning": "RETRY_LOOP(Bash:pytest x6)",
            },
        )
        c = {
            "oid": "9" * 40,
            "short_oid": "9" * 8,
            "day": "2026-11-26",
            "epoch_sec": now_ep - 86400 * 3,
            "clock_ts": "2026-11-23T12:00:00+09:00",
            "lanes": ["secret-lane-x"],
            "repos": ["stealth-alpha-repo"],
            "repo_root": rroot,
            "subject": "feat: secret trading formula v9",
        }
        ep = {
            "episode_id": "ep-confidential-acme",
            "day": "2026-11-26",
            "created_at": "2026-11-26T03:00:00Z",
            "epoch_sec": now_ep,
            "line": "secret-lane-x",
            "handoff_item": "H99",
            "task": "confidential postmortem for customer-acme",
            "model": "claude-opus-5-5",
            "oracle": "none",
            "d3_burden": {},
            "d3_reexplain": 2.0,
            "d3_corrections": 1.0,
            "d3_blocked_hours": 0.5,
            "d3_manual_cmds": 0.0,
            "shas": ["9" * 40],
            "kind": "episode",
        }
        ir = build_observatory_ir(
            sessions=[s],
            commits=[c],
            episodes=[ep],
            repo_map={rroot: ("secret-lane-x", "stealth-alpha-repo")},
            harvest_stats={},
            discover_repos=False,
        )
        s_ir = build_shareable_ir(ir, salt="fixed-test-salt")
        s_json = json.dumps(s_ir)
        s_html = render_observatory_html(s_ir)

        self.assertEqual(s_ir["schema"], "gwl-token-ledger-shareable/2.0")
        self.assertEqual(s_ir["totals"]["measured_buckets"], ir["totals"]["measured_buckets"])
        self.assertEqual(s_ir["totals"]["api_equiv_cost_usd"], ir["totals"]["api_equiv_cost_usd"])
        self.assertIn("repo-01", s_json)
        self.assertIn("Shareable Redacted Edition", s_html)

        for canary in (
            "stealth-alpha-repo",
            "alice",
            "private-vault",
            "secret-branch-v9",
            "secret-lane-x",
            "secret trading formula",
            "customer-acme",
            "ep-confidential-acme",
            "raw-secret-uuid-1234",
        ):
            self.assertNotIn(canary, s_json)
            self.assertNotIn(canary, s_html)

    def test_squash_merge_line_survival_fallback_and_deleted_ancestor_guard(self):
        import subprocess
        from tokenblame.survival import measure_30d_line_survival

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "squash-repo"
            repo.mkdir()
            def git(*args: str) -> str:
                p = subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True, capture_output=True, text=True,
                )
                return p.stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Dev")
            git("config", "user.email", "dev@example.com")
            (repo / "service.py").write_text("def base_fn():\n    return 1\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "init")

            # Feature branch commit that will be squash-merged into main
            git("checkout", "-b", "feat/ai-feature")
            (repo / "service.py").write_text(
                "def base_fn():\n"
                "    return 1\n\n"
                "def ai_pricing_engine(units, rate):\n"
                "    if units < 0:\n"
                "        raise ValueError('negative units')\n"
                "    subtotal = units * rate\n"
                "    return subtotal\n",
                encoding="utf-8",
            )
            git("add", ".")
            git("commit", "-m", "feat: add ai_pricing_engine")
            feat_oid = git("rev-parse", "HEAD")

            # Squash merge into main (rewrites commit OID!)
            git("checkout", "main")
            git("merge", "--squash", "feat/ai-feature")
            git("commit", "-m", "feat: add ai_pricing_engine (#42)")

            # Also create an ancestor commit whose lines are later completely overwritten
            (repo / "service.py").write_text(
                (repo / "service.py").read_text(encoding="utf-8")
                + "\ndef ephemeral_helper():\n    return 'temporary_only'\n",
                encoding="utf-8",
            )
            git("add", ".")
            git("commit", "-m", "feat: temporary helper")
            deleted_ancestor_oid = git("rev-parse", "HEAD")

            # Overwrite ephemeral_helper completely on main
            (repo / "service.py").write_text(
                "def base_fn():\n"
                "    return 1\n\n"
                "def ai_pricing_engine(units, rate):\n"
                "    if units < 0:\n"
                "        raise ValueError('negative units')\n"
                "    subtotal = units * rate\n"
                "    return subtotal\n",
                encoding="utf-8",
            )
            git("add", ".")
            git("commit", "-m", "refactor: remove ephemeral_helper")

            res = measure_30d_line_survival(str(repo), [feat_oid, deleted_ancestor_oid])
            self.assertEqual(res["per_oid"][feat_oid]["added"], 6)
            self.assertEqual(res["per_oid"][feat_oid]["surviving"], 6)
            self.assertIn(feat_oid, res["squash_fallback_oids"])
            # Ancestor whose lines were deleted must stay 0 (no false fallback)
            self.assertEqual(res["per_oid"][deleted_ancestor_oid]["surviving"], 0)
            self.assertNotIn(deleted_ancestor_oid, res["squash_fallback_oids"])

    def test_init_hooks_install_idempotent_backup_and_uninstall_preserves_user_hooks(self):
        from tokenblame.cli import main as tb_main
        from tokenblame.hooks import init_hooks, run_doctor

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude").mkdir()
            (home / ".gemini").mkdir()
            claude_settings = home / ".claude" / "settings.json"
            existing = {
                "theme": "dark",
                "hooks": {
                    "PostToolUse": [
                        {"matcher": "Edit", "hooks": [{"type": "command", "command": "echo user-hook"}]}
                    ]
                },
            }
            claude_settings.write_text(json.dumps(existing, indent=2), encoding="utf-8")

            # Dry run makes no writes
            dry = init_hooks(home_dir=home, dry_run=True)
            self.assertEqual(set(dry["providers_targeted"]), {"claude", "gemini_cli"})
            self.assertFalse((home / ".claude" / "settings.json.tokenblame.bak").exists())

            # Install creates backup, preserves existing user hook, and is idempotent
            inst1 = init_hooks(home_dir=home)
            statuses1 = {r["provider"]: r["status"] for r in inst1["results"]}
            self.assertEqual(statuses1, {"claude": "installed", "gemini_cli": "installed"})
            self.assertTrue((home / ".claude" / "settings.json.tokenblame.bak").is_file())
            after = json.loads(claude_settings.read_text(encoding="utf-8"))
            self.assertEqual(after["theme"], "dark")
            self.assertEqual(len(after["hooks"]["PostToolUse"]), 2)

            inst2 = init_hooks(home_dir=home)
            statuses2 = {r["provider"]: r["status"] for r in inst2["results"]}
            self.assertEqual(statuses2, {"claude": "already_installed", "gemini_cli": "already_installed"})

            # Doctor sees both hooks installed and honors --tz override
            doc = run_doctor(home_dir=home, out_dir=home / "obs", tz_name="UTC")
            self.assertEqual(doc["timezone"], "UTC")
            self.assertEqual(doc["hooks_status"]["claude"], "installed")
            self.assertEqual(doc["hooks_status"]["gemini_cli"], "installed")

            # Uninstall via CLI removes only tokenblame hooks and preserves user hook
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = tb_main(["init", "--uninstall", "--home-dir", str(home), "--json"])
            self.assertEqual(rc, 0)
            after_un = json.loads(claude_settings.read_text(encoding="utf-8"))
            self.assertEqual(after_un["hooks"]["PostToolUse"], existing["hooks"]["PostToolUse"])

    def test_timezone_override_changes_day_bucket_and_rejects_invalid_tz(self):
        import os
        from tokenblame.cli import main as tb_main
        from tokenblame.harvesters import _to_seoul_time

        old_tz = os.environ.get("TOKENBLAME_TZ")
        try:
            os.environ["TOKENBLAME_TZ"] = "UTC"
            day_utc, _, _ = _to_seoul_time("2026-11-26T20:00:00Z")
            os.environ["TOKENBLAME_TZ"] = "Asia/Seoul"
            day_kst, _, _ = _to_seoul_time("2026-11-26T20:00:00Z")
            self.assertEqual(day_utc, "2026-11-26")
            self.assertEqual(day_kst, "2026-11-27")
        finally:
            if old_tz is None:
                os.environ.pop("TOKENBLAME_TZ", None)
            else:
                os.environ["TOKENBLAME_TZ"] = old_tz

        rc_bad = tb_main(["doctor", "--tz", "Not/A_Real_Zone"])
        self.assertEqual(rc_bad, 2)

    def test_heatmap_month_labels_never_collide_on_partial_month_start(self):
        from tokenblame.render import _heatmap_markup

        # Partial month start: May 30 -> Jun 1 -> Jul 1 -> Aug 1 (previously caused May/Jun "MJay" overlap)
        days = [
            {"day": "2025-05-30", "generated_output": 1000, "fresh_input": 200, "commits": 1, "cost_usd": 0.1},
            {"day": "2025-06-01", "generated_output": 1000, "fresh_input": 200, "commits": 1, "cost_usd": 0.1},
            {"day": "2025-07-15", "generated_output": 1000, "fresh_input": 200, "commits": 1, "cost_usd": 0.1},
            {"day": "2025-08-10", "generated_output": 1000, "fresh_input": 200, "commits": 1, "cost_usd": 0.1},
        ]
        markup, _ = _heatmap_markup(days)
        cols = [int(m.group(1)) for m in re.finditer(r'<span class="month" style="grid-column:(\d+);grid-row:1">([A-Za-z]+)</span>', markup)]
        labels = [m.group(2) for m in re.finditer(r'<span class="month" style="grid-column:(\d+);grid-row:1">([A-Za-z]+)</span>', markup)]
        self.assertGreaterEqual(len(cols), 3)
        self.assertNotIn("May", labels)  # Tiny 2-day May stub replaced by clean Jun
        for prev_c, next_c in zip(cols, cols[1:]):
            self.assertGreaterEqual(next_c - prev_c, 3)

    def test_public_adaptive_view_hides_research_jargon_and_renders_repo_leaderboard(self):
        from tokenblame.redact import build_shareable_ir

        rroot = "/Users/dev/projects/awesome-oss"
        now_ep = dt.datetime.fromisoformat("2026-11-26T12:00:00+00:00").timestamp()
        s = SessionRecord(
            session_id="s-pub", provider="claude", model="claude-opus-5-5",
            status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
            timestamp="2026-11-26T12:00:00+00:00", epoch_sec=now_ep,
            cwd=rroot, buckets=TokenBuckets(uncached_input=5000, cached_read=40000, visible_output=30000),
            forensics={"loop_warning": "RETRY_LOOP(Edit x12)", "top_spikes": [], "tool_counts": {"Edit": 12}},
        )
        ir = build_observatory_ir(
            sessions=[s], commits=[], episodes=[],
            repo_map={rroot: ("Projects", "awesome-oss")},
            harvest_stats={}, discover_repos=False,
            nocheat_verdicts=[{"verdict": "BLOCK", "survived_mutants": 3, "tier0_count": 1}],
        )
        self.assertEqual(len(ir["repo_leaderboard"]), 1)
        self.assertEqual(ir["repo_leaderboard"][0]["repo_name"], "awesome-oss")
        self.assertEqual(ir["nocheat_summary"]["verdicts"]["BLOCK"], 1)

        pub_html = render_observatory_html(ir)
        self.assertIn("Repository Survival &amp; Burn Leaderboard", pub_html)
        self.assertIn("Git Repos / Commits", pub_html)
        self.assertIn("NoCheat Pre-Merge Gate", pub_html)
        for hidden_jargon in ("D3 Burden", "Episodes / Handoffs", "Outcome Ledger", "Legacy Antigravity IDE"):
            self.assertNotIn(hidden_jargon, pub_html)

        # Shareable mode must also redact repo_leaderboard names cleanly and stay in public view
        s_ir = build_shareable_ir(ir, salt="test-salt")
        self.assertEqual(s_ir["repo_leaderboard"][0]["repo_name"], "repo-01")
        s_html = render_observatory_html(s_ir)
        self.assertIn("Repository Survival &amp; Burn Leaderboard", s_html)
        self.assertNotIn("awesome-oss", s_html)
        self.assertNotIn("D3 Burden", s_html)

    def test_cli_help_hides_internal_owner_flags(self):
        from tokenblame.cli import main as tb_main

        buf = io.StringIO()
        with self.assertRaises(SystemExit) as cm:
            with redirect_stdout(buf):
                tb_main(["build", "--help"])
        self.assertEqual(cm.exception.code, 0)
        help_txt = buf.getvalue()
        for internal_flag in ("--gwl-dir", "--wl-root", "--wb-root", "--workspace-dir"):
            self.assertNotIn(internal_flag, help_txt)
        self.assertIn("--shareable", help_txt)
        self.assertIn("--view", help_txt)
        self.assertIn("--json", help_txt)

    def test_unmatched_session_id_and_ambiguous_quiet_commit_never_claim_exact_hook_oid(self):
        import subprocess
        from tokenblame.provenance import record_hook_invocation

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "quiet-repo"
            repo.mkdir()
            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Dev")
            git("config", "user.email", "dev@example.com")
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "commit one")
            oid1 = git("rev-parse", "HEAD")

            (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "commit two")
            oid2 = git("rev-parse", "HEAD")

            spool = Path(td) / "prov.jsonl"
            now_ep = dt.datetime.now(dt.timezone.utc).timestamp()
            recs = record_hook_invocation(
                json.dumps({
                    "session_id": "sess-quiet",
                    "cwd": str(repo),
                    "tool_name": "Bash",
                    "tool_input": {"command": "git commit -q -m 'commit two'"},
                    "tool_response": {"exitCode": 0, "stdout": ""},
                }),
                provider="claude",
                spool_path=spool,
                now_epoch=now_ep,
            )
            self.assertEqual(len(recs), 1)
            self.assertTrue(recs[0]["ambiguous"])
            self.assertEqual(recs[0]["oid_source"], "recency_ambiguous")

            unmatched_rec = {
                "commit_oid": oid1,
                "repo_root": str(repo.resolve()),
                "session_id": "missing-session-id",
                "epoch_sec": now_ep,
                "ambiguous": False,
            }
            s_other = SessionRecord(
                session_id="sess-quiet",
                provider="claude",
                model="claude-opus-5-5",
                status="MEASURED",
                bucket_fidelity="4_bucket",
                day=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
                timestamp=dt.datetime.now(dt.timezone.utc).isoformat(),
                epoch_sec=now_ep - 30,
                cwd=str(repo.resolve()),
                buckets=TokenBuckets(uncached_input=500, cached_read=1000, visible_output=2000),
            )
            commits = [
                {
                    "oid": oid1, "short_oid": oid1[:8], "day": s_other.day,
                    "epoch_sec": now_ep - 10, "clock_ts": s_other.timestamp,
                    "lanes": ["Projects"], "repos": ["quiet-repo"],
                    "repo_root": str(repo.resolve()), "subject": "commit one",
                },
                {
                    "oid": oid2, "short_oid": oid2[:8], "day": s_other.day,
                    "epoch_sec": now_ep, "clock_ts": s_other.timestamp,
                    "lanes": ["Projects"], "repos": ["quiet-repo"],
                    "repo_root": str(repo.resolve()), "subject": "commit two",
                },
            ]
            ir = build_observatory_ir(
                sessions=[s_other],
                commits=commits,
                episodes=[],
                repo_map={str(repo.resolve()): ("Projects", "quiet-repo")},
                harvest_stats={},
                provenance_records=[recs[0], unmatched_rec],
                discover_repos=False,
            )
            self.assertEqual(ir["totals"]["causality_breakdown"]["EXACT_HOOK_OID"], 0)
            self.assertEqual(s_other.causality_tier, "TIME_WINDOW_HEURISTIC")

    def test_blame_failure_separates_unobserved_lines_from_deletions(self):
        import subprocess
        from unittest.mock import patch
        from tokenblame.survival import measure_30d_line_survival

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "blame-fail-repo"
            repo.mkdir()
            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True, capture_output=True, text=True,
                ).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Dev")
            git("config", "user.email", "dev@example.com")
            (repo / "mod.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "add mod.py")
            oid = git("rev-parse", "HEAD")

            real_run = subprocess.run
            def fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and "blame" in cmd:
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: blame error")
                return real_run(cmd, *args, **kwargs)

            with patch("tokenblame.survival.subprocess.run", side_effect=fake_run):
                res = measure_30d_line_survival(str(repo), [oid])
            self.assertEqual(res["added_lines"], 0)
            self.assertEqual(res["surviving_lines"], 0)
            self.assertEqual(res["unobserved_lines"], 3)
            self.assertEqual(res["unobserved_files"], ["mod.py"])

    def test_fixed_horizon_cohort_survival_t30_t60_t90_and_not_yet(self):
        import os
        import subprocess
        from tokenblame.survival import measure_30d_line_survival, measure_cohort_line_survival

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "cohort-repo"
            repo.mkdir()
            def git(*args: str, ep: int | None = None) -> str:
                env = os.environ.copy()
                if ep is not None:
                    dstr = f"{ep} +0000"
                    env["GIT_AUTHOR_DATE"] = dstr
                    env["GIT_COMMITTER_DATE"] = dstr
                return subprocess.run(
                    ["git", "-C", str(repo), *args],
                    check=True, capture_output=True, text=True, env=env,
                ).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Dev")
            git("config", "user.email", "dev@example.com")

            # Audit counterexample: Day 0 add 10 lines -> Day 50 delete all 10 lines -> Day 100 eval
            # True historical fixed-horizon survival MUST be: t+30d=100%, t+60d=0%, t+90d=0%, HEAD=0%!
            day0 = 1_750_000_000
            day50 = day0 + 50 * 86400
            day100 = day0 + 100 * 86400
            (repo / "ephemeral.py").write_text("".join(f"val_{i} = {i}\n" for i in range(10)), encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "day0 add 10 lines", ep=day0)
            oid_day0 = git("rev-parse", "HEAD")

            git("rm", "ephemeral.py")
            git("commit", "-m", "day50 delete all 10 lines", ep=day50)

            cohorts_ce = measure_cohort_line_survival(
                str(repo),
                [{"oid": oid_day0, "epoch_sec": float(day0), "committer_epoch": float(day0)}],
                as_of_epoch=float(day100),
            )
            self.assertEqual(cohorts_ce["t30d"]["retention_pct"], 100.0)
            self.assertEqual(cohorts_ce["t30d"]["surviving_lines"], 10)
            self.assertEqual(cohorts_ce["t60d"]["retention_pct"], 0.0)
            self.assertEqual(cohorts_ce["t90d"]["retention_pct"], 0.0)
            head_ce = measure_30d_line_survival(str(repo), [oid_day0])
            self.assertEqual(head_ce["surviving_lines"], 0)

            # Working-tree isolation counterexample: file exists in HEAD but deleted on disk (uncommitted)
            (repo / "keep.py").write_text("k1 = 1\nk2 = 2\nk3 = 3\n", encoding="utf-8")
            git("add", "keep.py")
            git("commit", "-m", "add keep.py", ep=day100 - 5 * 86400)
            oid_keep = git("rev-parse", "HEAD")
            (repo / "keep.py").unlink()  # Delete ONLY in working tree, NOT committed!
            head_wt = measure_30d_line_survival(str(repo), [oid_keep])
            self.assertEqual(head_wt["added_lines"], 3)
            self.assertEqual(head_wt["surviving_lines"], 3)

            # Multi-commit matured vs notYet partition check (5d, 35d, 70d, 100d -> 3/1, 2/2, 1/3)
            recs = [
                {"oid": oid_day0, "epoch_sec": float(day0), "committer_epoch": float(day0)},
                {"oid": oid_keep, "epoch_sec": float(day100 - 5 * 86400), "committer_epoch": float(day100 - 5 * 86400)},
            ]
            c_mix = measure_cohort_line_survival(str(repo), recs, as_of_epoch=float(day100))
            self.assertEqual(c_mix["t30d"]["matured_commits"], 1)
            self.assertEqual(c_mix["t30d"]["not_yet_commits"], 1)

            # Survival cache in build_observatory_ir MUST recompute when as_of_epoch day changes on same HEAD
            cache_db = Path(td) / "surv_cache.sqlite"
            s_day0 = SessionRecord(
                session_id="sess-day0", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket", day="2025-06-15",
                timestamp="2025-06-15T00:00:00+00:00", epoch_sec=float(day0),
                cwd=str(repo.resolve()), git_sha=oid_day0,
                buckets=TokenBuckets(uncached_input=100, cached_read=200, visible_output=300),
            )
            c_list = [{
                "oid": oid_day0, "short_oid": oid_day0[:8], "day": "2025-06-15",
                "epoch_sec": float(day0), "committer_epoch": float(day0),
                "clock_ts": "2025-06-15T00:00:00+00:00", "lanes": ["Projects"],
                "repos": ["cohort-repo"], "repo_root": str(repo.resolve()),
                "subject": "day0 add 10 lines",
            }]
            ir_early = build_observatory_ir(
                sessions=[s_day0], commits=c_list, episodes=[],
                repo_map={str(repo.resolve()): ("Projects", "cohort-repo")},
                harvest_stats={}, cache_db=cache_db, discover_repos=False,
                compute_survival=True, as_of_epoch=float(day0 + 10 * 86400),
            )
            ir_matured = build_observatory_ir(
                sessions=[s_day0], commits=c_list, episodes=[],
                repo_map={str(repo.resolve()): ("Projects", "cohort-repo")},
                harvest_stats={}, cache_db=cache_db, discover_repos=False,
                compute_survival=True, as_of_epoch=float(day100),
            )
            self.assertEqual(ir_early["totals"]["durability"]["cohorts"]["t30d"]["matured_commits"], 0)
            self.assertEqual(ir_matured["totals"]["durability"]["cohorts"]["t30d"]["matured_commits"], 1)
            self.assertEqual(ir_matured["totals"]["durability"]["cohorts"]["t30d"]["retention_pct"], 100.0)

    def test_recency_single_quiet_commit_never_claims_exact_hook_oid(self):
        import subprocess
        from tokenblame.provenance import record_hook_invocation

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "single-quiet-repo"
            repo.mkdir()
            def git(*args: str) -> str:
                return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

            git("init", "-b", "main")
            git("config", "user.name", "Dev")
            git("config", "user.email", "dev@example.com")
            (repo / "x.py").write_text("x = 1\n", encoding="utf-8")
            git("add", ".")
            git("commit", "-m", "only commit")
            oid1 = git("rev-parse", "HEAD")

            now_ep = dt.datetime.now(dt.timezone.utc).timestamp()
            recs = record_hook_invocation(
                json.dumps({
                    "session_id": "sess-single-quiet",
                    "cwd": str(repo),
                    "tool_name": "Bash",
                    "tool_input": {"command": "git commit -q -m 'only commit'"},
                    "tool_response": {"exitCode": 0, "stdout": ""},
                }),
                provider="claude",
                spool_path=Path(td) / "prov.jsonl",
                now_epoch=now_ep,
            )
            self.assertEqual(len(recs), 1)
            self.assertEqual(recs[0]["oid_source"], "recency_single")
            self.assertTrue(recs[0]["ambiguous"])

            s = SessionRecord(
                session_id="sess-single-quiet", provider="claude", model="claude-opus-5-5",
                status="MEASURED", bucket_fidelity="4_bucket",
                day=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
                timestamp=dt.datetime.now(dt.timezone.utc).isoformat(),
                epoch_sec=now_ep - 5, cwd=str(repo.resolve()),
                buckets=TokenBuckets(uncached_input=200, cached_read=400, visible_output=500),
            )
            ir = build_observatory_ir(
                sessions=[s],
                commits=[{
                    "oid": oid1, "short_oid": oid1[:8], "day": s.day,
                    "epoch_sec": now_ep, "clock_ts": s.timestamp,
                    "lanes": ["Projects"], "repos": ["single-quiet-repo"],
                    "repo_root": str(repo.resolve()), "subject": "only commit",
                }],
                episodes=[],
                repo_map={str(repo.resolve()): ("Projects", "single-quiet-repo")},
                harvest_stats={},
                provenance_records=recs,
                discover_repos=False,
            )
            self.assertEqual(ir["totals"]["causality_breakdown"]["EXACT_HOOK_OID"], 0)
            self.assertEqual(s.causality_tier, "TIME_WINDOW_HEURISTIC")

    def test_exit_code_aware_failure_loop_vs_iteration_loop_without_arg_leaks(self):
        from tokenblame.harvesters import _classify_tool_outcome, parse_claude_jsonl
        from tokenblame.store import write_observatory_store

        # Numeric HTTP status=200 and plain strings without explicit exit status MUST stay "unknown"
        self.assertEqual(_classify_tool_outcome({"status": 200}), "unknown")
        self.assertEqual(_classify_tool_outcome({"exitCode": 200}), "error")
        self.assertEqual(_classify_tool_outcome("some output without exit code"), "unknown")
        self.assertEqual(_classify_tool_outcome({"type": "tool_result", "content": "plain text"}), "unknown")
        self.assertEqual(_classify_tool_outcome("Exit code 0: ok"), "success")

        def _write_claude(path: Path, outcomes: list[bool | None], *, reverse_results: bool = False) -> None:
            lines = []
            pending_res = []
            for idx, is_err in enumerate(outcomes, start=1):
                tid = f"toolu_{idx}"
                lines.append(json.dumps({
                    "sessionId": path.stem,
                    "requestId": f"req_{idx}",
                    "timestamp": f"2026-11-26T05:0{idx}:00Z",
                    "cwd": "/tmp/demo",
                    "message": {
                        "model": "claude-opus-5-5",
                        "content": [{
                            "type": "tool_use",
                            "id": tid,
                            "name": "Bash",
                            "input": {"command": "pytest tests/secret_case.py --token=SUPER_SECRET_ARG"},
                        }],
                        "usage": {"input_tokens": 500, "cache_read_input_tokens": 2000, "output_tokens": 1200},
                    },
                }))
                if is_err is not None:
                    res_line = json.dumps({
                        "sessionId": path.stem,
                        "timestamp": f"2026-11-26T05:0{idx}:05Z",
                        "message": {
                            "role": "user",
                            "content": [{
                                "type": "tool_result",
                                "tool_use_id": tid,
                                "is_error": is_err,
                                "content": "SECRET_STDOUT_LEAK_CANARY exit code 1" if is_err else "SECRET_STDOUT_LEAK_CANARY ok",
                            }],
                        },
                    })
                    if reverse_results:
                        pending_res.append(res_line)
                    else:
                        lines.append(res_line)
            if reverse_results:
                lines.extend(reversed(pending_res))
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            fail_p = Path(td) / "sess-fail.jsonl"
            ok_p = Path(td) / "sess-iter.jsonl"
            unk_p = Path(td) / "sess-unknown.jsonl"
            # Out-of-order parallel results still pair accurately by call ID
            _write_claude(fail_p, [True, True, True, True, True, False], reverse_results=True)
            _write_claude(ok_p, [False, False, False, False, False, False], reverse_results=True)
            # Missing / unobserved results (None) MUST NOT be classified as iteration/success!
            _write_claude(unk_p, [None, None, None, None, None, False])

            rec_fail = parse_claude_jsonl(fail_p)[0]
            rec_iter = parse_claude_jsonl(ok_p)[0]
            rec_unk = parse_claude_jsonl(unk_p)[0]

            self.assertEqual(rec_fail.forensics["loop_kind"], "failure")
            self.assertIn("FAILURE_LOOP(Bash:pytest x6, err=5/6)", rec_fail.forensics["loop_warning"])
            self.assertEqual(rec_fail.forensics["loop_outcomes"]["observed_error"], 5)
            self.assertEqual(rec_fail.forensics["loop_outcomes"]["observed_success"], 1)

            self.assertEqual(rec_iter.forensics["loop_kind"], "iteration")
            self.assertIn("ITERATION_LOOP(Bash:pytest x6, ok=6/6)", rec_iter.forensics["loop_warning"])

            # 5 unknown + 1 ok -> coverage 1/6 (< 50%) -> MUST stay unclassified, NOT iteration!
            self.assertEqual(rec_unk.forensics["loop_kind"], "unclassified")
            self.assertEqual(rec_unk.forensics["loop_outcomes"]["unknown_outcome"], 5)

            # End-to-end secret canary check across IR, HTML, and SQLite
            ir = build_observatory_ir(
                sessions=[rec_fail, rec_iter, rec_unk], commits=[], episodes=[],
                repo_map={}, harvest_stats={}, discover_repos=False,
            )
            html_out = render_observatory_html(ir)
            db_path = Path(td) / "obs.sqlite"
            write_observatory_store(db_path, ir, [rec_fail, rec_iter, rec_unk], [], [])
            db_raw = db_path.read_bytes().decode("utf-8", errors="ignore")
            for canary in ("SUPER_SECRET_ARG", "SECRET_STDOUT_LEAK_CANARY"):
                self.assertNotIn(canary, json.dumps(ir))
                self.assertNotIn(canary, html_out)
                self.assertNotIn(canary, db_raw)


if __name__ == "__main__":
    unittest.main()
