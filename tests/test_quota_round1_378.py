"""#378 round 1: review findings M2 (reading validity), M3 (exact spend-end reading), M4 (Claude is an estimate)
and the minor (an allowed event is not a refusal) for `tokenblame quota`, each from the review's recipe."""
from __future__ import annotations

import datetime as dt
import io
import json
import re
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from test_quota_auto_378 import CLAUDE_RESETS, CODEX_RESETS, UTC, _Base, _codex_rl, _row
from tokenblame.cli import quota_command
from tokenblame.quota import calibrate_quota, latest_claude_weekly_limit

ROOT = Path(__file__).resolve().parents[1]


def _codex_window(ts: str, used: float, mins: int, resets: int) -> str:
    return json.dumps({"timestamp": ts, "type": "event_msg", "payload": {
        "type": "token_count", "info": None,
        "rate_limits": {"plan_type": "pro", "primary": {"used_percent": used, "window_minutes": mins,
                                                         "resets_at": resets}, "secondary": None}}})


class _Q(_Base):
    def rollout(self, name: str, lines: list[str]) -> None:
        d = self.codex_root / "sessions" / "2026" / "12" / "20"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"rollout-{name}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def table(self, **kw) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = quota_command(self.out, None, None, no_refresh=True, as_json=False,
                               codex_root=self.codex_root, claude_root=self.claude_root, **kw)
        return rc, out.getvalue() + err.getvalue()


class M2CodexReadingValidity(_Q):
    def test_future(self):
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0), _codex_rl("2026-12-21T02:00:00.000Z", 70.0)])
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-20T02:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["used_pct"], 10.0)              # the 70% reading is after as_of
        self.assertEqual(q["anchor_source"]["rate_limits_observed_at"], "2026-12-20T01:00:00.000Z")

    def test_expired(self):
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0)])
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0),
                 _row("codex", dt.datetime(2026, 12, 28, 1, 0, tzinfo=UTC), 10.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-28T02:00:00Z")
        self.assertEqual(rc, 2, "a reading whose window reset before as_of must not anchor the current window")
        self.assertIn("--reset-anchor", err)

    def test_non_weekly_window_is_not_the_weekly_anchor(self):
        five_h = int(dt.datetime(2026, 12, 20, 5, 0, tzinfo=UTC).timestamp())
        self.rollout("a", [_codex_window("2026-12-20T01:00:00.000Z", 40.0, 300, five_h)])
        self.ir([])
        rc, _q, err = self.run_quota(provider="codex", as_of="2026-12-20T02:00:00Z")
        self.assertEqual(rc, 2)

    def test_spend_at_or_after_next_reset_is_not_in_the_window(self):
        rows = [_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0),
                _row("codex", dt.datetime(2026, 12, 28, 1, 0, tzinfo=UTC), 10.0)]
        q = calibrate_quota(rows, reset_anchor="2026-12-20T00:00:00+00:00", next_reset="2026-12-27T00:00:00+00:00",
                            used_pct=10.0, as_of="2026-12-28T02:00:00+00:00", provider="codex")
        self.assertAlmostEqual(q["window_api_equiv_usd"], 20.0)


class M3ExactSpendEndReading(_Q):
    def _readings(self) -> None:
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0), _codex_rl("2026-12-20T01:10:00.000Z", 20.0)])
        self.codex_log(used=30.0, ts="2026-12-21T02:00:00.000Z")

    def test_align(self):
        self._readings()
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertAlmostEqual(q["usd_per_1pct"], 2.0)
        self.assertAlmostEqual(q["remaining_api_equiv_usd"], 140.0)
        self.assertEqual(q["used_pct"], 30.0)
        self.assertEqual(q["anchor_source"]["rate_used_pct"], 10.0)
        self.assertEqual(q["anchor_source"]["rate_used_pct_observed_at"], "2026-12-20T01:00:00.000Z")

    def test_no_exact_reading_means_no_dollar_calibration(self):
        self._readings()
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 5, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["used_pct"], 30.0)               # the provider's own reading still stands
        self.assertEqual(q["remaining_pct"], 70.0)
        self.assertIsNone(q["usd_per_1pct"])
        self.assertIsNone(q["remaining_api_equiv_usd"])
        self.assertEqual(q["status"], "UNCALIBRATED")
        self.assertIn("no rate_limits reading at the spend end", q["uncalibrated_reason"])
        self.assertIsNone(q["anchor_source"]["usd_per_pct"])
        rc, text = self.table(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0)
        self.assertNotIn("matches it", text)
        self.assertIn("no rate_limits reading at the spend end", text)


class M4ClaudeIsAnEstimate(_Q):
    _WORDS = re.compile(r"lower[ -]bound|\bmeasured\b|\bbounded\b", re.I)

    def _strings(self, obj) -> list[str]:
        if isinstance(obj, dict):
            return [s for v in obj.values() for s in self._strings(v)]
        if isinstance(obj, list):
            return [s for v in obj for s in self._strings(v)]
        return [obj] if isinstance(obj, str) else []

    def test_valid(self):
        self.claude_log()
        prev_start = dt.datetime.fromtimestamp(CLAUDE_RESETS - 7 * 86400, UTC)
        cur_start = dt.datetime.fromtimestamp(CLAUDE_RESETS + 7 * 86400, UTC)
        self.ir([_row("claude", prev_start + dt.timedelta(days=1), 100.0),
                 _row("claude", cur_start + dt.timedelta(hours=3), 20.0)])
        rc, q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertAlmostEqual(q["used_pct"], 20.0)
        self.assertEqual(q["anchor_source"]["used_pct_basis"], "estimate")
        bad = [s for s in self._strings(q) if self._WORDS.search(s)]
        self.assertEqual(bad, [])
        self.assertIn("estimate", q["lower_bound_note"].lower())
        rc, text = self.table(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0)
        self.assertEqual([ln for ln in text.splitlines() if self._WORDS.search(ln)], [])
        self.assertRegex(text, r"Used: 20\.0% \(estimate\)")

    def test_docs_do_not_call_claude_usage_measured_or_a_bound(self):
        doc = (ROOT / "docs" / "quota-calibration.md").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"lower[ -]bound", doc, re.I))
        claude = [ln for ln in doc.splitlines() if "Claude Code:" in ln]
        self.assertTrue(claude)
        self.assertEqual([ln for ln in claude if re.search(r"\bmeasured\b", ln, re.I)], [])


class MinorAllowedEvent(_Q):
    def _allowed_log(self) -> None:
        p = self.claude_root / "-w" / "s.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        info = {"status": "allowed", "resetsAt": CLAUDE_RESETS, "rateLimitType": "seven_day"}
        p.write_text(json.dumps({"type": "assistant", "timestamp": "2026-12-11T20:03:00.000Z", "sessionId": "s",
                                 "quotaLimits": info,
                                 "message": {"model": "<synthetic>", "role": "assistant", "content": []}}) + "\n",
                     encoding="utf-8")

    def test_allowed(self):
        self._allowed_log()
        self.assertIsNone(latest_claude_weekly_limit(self.claude_root))
        self.ir([])
        rc, q, err = self.run_quota(provider="claude", as_of="2026-12-12T06:00:00Z")
        self.assertEqual(rc, 2, "no refusal: nothing to anchor on")
        rc, text = self.table(provider="claude", as_of="2026-12-12T06:00:00Z", reset_anchor="2026-12-05T10:00:00Z")
        self.assertEqual(rc, 0)
        self.assertNotIn("claude_429_resetsAt", text)
        self.assertNotIn("used_pct=derived", text)


if __name__ == "__main__":
    unittest.main()
