"""#378: `tokenblame quota` derives the reset anchor / used % from local logs (no --reset-anchor needed)."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tokenblame.cli import quota_command
from tokenblame.quota import latest_claude_weekly_limit

UTC = dt.timezone.utc
CODEX_RESETS = int(dt.datetime(2026, 12, 27, 0, 0, tzinfo=UTC).timestamp())
CODEX_START = CODEX_RESETS - 10080 * 60          # 2026-12-20T00:00Z
CLAUDE_RESETS = int(dt.datetime(2026, 12, 12, 10, 0, tzinfo=UTC).timestamp())  # Sat 18:00 +08:00


def _row(provider: str, when: dt.datetime, cost: float, out: int = 1000) -> dict:
    return {"session_id": f"{provider}-{when.isoformat()}", "provider": provider, "model": "m",
            "status": "MEASURED", "bucket_fidelity": "4_bucket", "epoch_sec": when.timestamp(),
            "timestamp": when.isoformat(), "api_equiv_cost_usd": cost,
            "buckets": {"uncached_input": 10, "cache_write": 0, "cache_read": 0, "generated_output": out}}


def _codex_rl(ts: str, used: float) -> str:
    return json.dumps({"timestamp": ts, "type": "event_msg", "payload": {
        "type": "token_count", "info": None,
        "rate_limits": {"plan_type": "pro", "primary": {"used_percent": used, "window_minutes": 10080,
                                                         "resets_at": CODEX_RESETS}, "secondary": None}}})


def _claude_429(ts: str, resets_at: int, kind: str = "seven_day") -> str:
    info = {"status": "rejected", "resetsAt": resets_at, "rateLimitType": kind}
    return json.dumps({"type": "assistant", "timestamp": ts, "sessionId": "s", "isApiErrorMessage": True,
                       "error": "rate_limit", "apiErrorParams": {"rate_limit_info": info},
                       "quotaLimits": dict(info, overageStatus="rejected"),
                       "message": {"model": "<synthetic>", "role": "assistant", "content": []}})


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.codex_root = self.tmp / ".codex"
        self.claude_root = self.tmp / ".claude" / "projects"
        self.claude_root.mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Asia/Shanghai"})
        env.start()
        self.addCleanup(env.stop)

    def ir(self, rows: list[dict]) -> None:
        (self.out / "observatory-ir.json").write_text(json.dumps({"feed": [{"session_list": rows}]}),
                                                      encoding="utf-8")

    def codex_log(self, used: float = 25.0, ts: str = "2026-12-21T02:00:00.000Z") -> None:
        d = self.codex_root / "sessions" / "2026" / "12" / "21"
        d.mkdir(parents=True, exist_ok=True)
        (d / "rollout-x.jsonl").write_text(_codex_rl(ts, used) + "\n", encoding="utf-8")

    def claude_log(self) -> None:
        p = self.claude_root / "-w" / "s.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join([
            '{"type":"user","timestamp":"2026-12-11T19:00:00Z"}',
            _claude_429("2026-12-11T20:03:00.000Z", CLAUDE_RESETS),
            _claude_429("2026-12-11T21:00:00.000Z", CLAUDE_RESETS),
            _claude_429("2026-12-11T21:05:00.000Z", CLAUDE_RESETS + 3600, kind="five_hour"),
        ]) + "\n", encoding="utf-8")

    def run_quota(self, **kw) -> tuple[int, dict | None, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = quota_command(self.out, None, None, no_refresh=True, as_json=True,
                               codex_root=self.codex_root, claude_root=self.claude_root, **kw)
        return rc, (json.loads(out.getvalue()) if rc == 0 else None), err.getvalue()


class CodexAutoAnchor(_Base):
    def test_codex_window_and_used_pct_come_from_rate_limits(self):
        self.codex_log(used=25.0)
        start = dt.datetime.fromtimestamp(CODEX_START, UTC)
        # round 1 (M3): $/1% needs a reading taken when the stored spend ends (here 05:00Z, also 25%)
        d = self.codex_root / "sessions" / "2026" / "12" / "20"
        d.mkdir(parents=True, exist_ok=True)
        (d / "rollout-end.jsonl").write_text(_codex_rl("2026-12-20T05:00:00.000Z", 25.0) + "\n", encoding="utf-8")
        self.ir([_row("codex", start + dt.timedelta(hours=5), 30.0),
                 _row("codex", start - dt.timedelta(hours=5), 999.0),       # previous window: excluded
                 _row("claude", start + dt.timedelta(hours=6), 500.0)])     # other provider: excluded
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(dt.datetime.fromisoformat(q["window_start"]).timestamp(), CODEX_START)
        self.assertEqual(dt.datetime.fromisoformat(q["next_reset"]).timestamp(), CODEX_RESETS)
        self.assertEqual(q["used_pct"], 25.0)
        self.assertEqual(q["status"], "CALIBRATED")
        self.assertAlmostEqual(q["estimated_100pct_usd"], 120.0)
        self.assertEqual(q["remaining_pct"], 75.0)
        self.assertEqual(q["anchor_source"]["reset_anchor"], "codex_rate_limits")
        self.assertEqual(q["anchor_source"]["used_pct"], "codex_rate_limits")

    def test_used_pct_is_read_at_the_time_the_spend_data_ends(self):
        d = self.codex_root / "sessions" / "2026" / "12" / "20"
        d.mkdir(parents=True, exist_ok=True)
        (d / "rollout-a.jsonl").write_text("\n".join([
            _codex_rl("2026-12-20T05:00:00.000Z", 10.0),
            _codex_rl("2026-12-20T06:00:00.000Z", 12.0),
        ]) + "\n", encoding="utf-8")
        self.codex_log(used=25.0, ts="2026-12-21T02:00:00.000Z")   # live reading, after the data ends
        # round 1 (M3): the spend ends at the 05:00Z reading exactly (was 05:30Z, matched with a 900 s allowance)
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 5, 0, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        # $/1% comes from the reading that matches the stored spend ($20 at 10% -> $2/1%) ...
        self.assertAlmostEqual(q["usd_per_1pct"], 2.0)
        self.assertAlmostEqual(q["estimated_100pct_usd"], 200.0)
        # ... while used / remaining are the live provider reading.
        self.assertEqual(q["used_pct"], 25.0)
        self.assertEqual(q["remaining_pct"], 75.0)
        self.assertAlmostEqual(q["remaining_api_equiv_usd"], 150.0)
        src = q["anchor_source"]
        self.assertEqual(src["used_pct"], "codex_rate_limits")
        self.assertEqual(src["usd_per_pct"], "codex_rate_limits_at_data_end")
        self.assertEqual(src["rate_used_pct"], 10.0)
        self.assertEqual(src["data_as_of"], "2026-12-20T05:00:00+00:00")
        # Pace between the provider's own two readings: 15 pp in 21 h; 75% left -> 105 h -> before the reset.
        self.assertAlmostEqual(src["pace_pp_per_hour"], 15.0 / 21.0, places=4)
        self.assertEqual(src["pace_exhaustion_at"], "2026-12-25T11:00:00+00:00")
        self.assertEqual(src["pace_status"], "EXHAUSTS_BEFORE_RESET")

    def test_explicit_flags_still_win(self):
        self.codex_log(used=25.0)
        self.ir([])
        rc, q, err = self.run_quota(provider="codex", reset_anchor="2026-12-19T00:00:00+00:00", used_pct=50.0,
                                    as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["used_pct"], 50.0)
        self.assertEqual(q["anchor_source"]["reset_anchor"], "flag")


class ClaudeAutoAnchor(_Base):
    def test_latest_weekly_limit_reads_429_records(self):
        self.claude_log()
        lim = latest_claude_weekly_limit(self.claude_root)
        self.assertEqual(lim["resets_at"], CLAUDE_RESETS)
        self.assertEqual(lim["first_rejected_at"], "2026-12-11T20:03:00.000Z")
        self.assertEqual(lim["rate_limit_type"], "seven_day")

    def test_claude_anchor_rolls_forward_and_calibrates_from_first_rejection(self):
        self.claude_log()
        prev_start = dt.datetime.fromtimestamp(CLAUDE_RESETS - 7 * 86400, UTC)
        cur_start = dt.datetime.fromtimestamp(CLAUDE_RESETS + 7 * 86400, UTC)
        self.ir([
            _row("claude", prev_start + dt.timedelta(days=1), 200.0),
            _row("claude", prev_start + dt.timedelta(days=5), 100.0),        # before the 12-11 20:03Z rejection
            _row("claude", dt.datetime(2026, 12, 11, 22, 0, tzinfo=UTC), 50.0),  # after it: not in the 100% point
            _row("claude", cur_start + dt.timedelta(hours=3), 60.0),
        ])
        rc, q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(dt.datetime.fromisoformat(q["window_start"]).timestamp(), CLAUDE_RESETS + 7 * 86400)
        self.assertEqual(dt.datetime.fromisoformat(q["next_reset"]).timestamp(), CLAUDE_RESETS + 14 * 86400)
        self.assertAlmostEqual(q["usd_per_1pct"], 3.0)          # $300 spent when the 100% rejection hit
        self.assertAlmostEqual(q["used_pct"], 20.0)             # $60 / $3 per 1%
        self.assertEqual(q["status"], "CALIBRATED")
        src = q["anchor_source"]
        self.assertEqual(src["reset_anchor"], "claude_429_resetsAt")
        self.assertIn("7-day periodicity", src["assumption"])
        self.assertEqual(src["usd_per_pct"], "claude_429_first_rejection_100pct")

    def test_no_logs_and_no_saved_file_still_exits_2_with_reason(self):
        self.ir([])
        rc, _q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 2)
        self.assertIn("--reset-anchor", err)


class StoredFileProviderScope(_Base):
    def test_saved_claude_calibration_is_not_applied_to_codex(self):
        (self.out / "quota_calibration.json").write_text(json.dumps({
            "reset_anchor": "2026-12-19T10:00:00+00:00", "usd_per_1pct": 3.0,
            "filters": {"provider": "claude", "model": None}}), encoding="utf-8")
        self.ir([])
        rc, _q, err = self.run_quota(provider="codex", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 2, "a claude calibration must not anchor the codex window")
        self.codex_log(used=10.0)
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(dt.datetime.fromisoformat(q["window_start"]).timestamp(), CODEX_START)
        self.assertIsNone(q["usd_per_1pct"] if q["status"] != "CALIBRATED" else None)


if __name__ == "__main__":
    unittest.main()
