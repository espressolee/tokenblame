"""#332: latest Codex rate_limits as the quota calibration anchor (read from rollouts, never auth files)."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tokenblame.quota import format_quota_table, latest_codex_rate_limits


def _ev(ts: str, primary: dict, secondary: dict | None = None) -> str:
    rl = {"plan_type": "plus", "primary": primary}
    if secondary:
        rl["secondary"] = secondary
    return json.dumps({"timestamp": ts, "type": "event_msg",
                       "payload": {"type": "token_count", "info": None, "rate_limits": rl}})


class LatestRateLimits(unittest.TestCase):
    def _root(self) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        d = Path(td.name) / "sessions" / "2026" / "12" / "12"
        d.mkdir(parents=True)
        # older file: 5h primary + weekly secondary; newer file (a later timestamp): weekly-only primary
        (d / "rollout-a.jsonl").write_text(_ev(
            "2026-12-12T05:00:00.000Z",
            {"used_percent": 4.0, "window_minutes": 300, "resets_at": 1797070785},
            {"used_percent": 1.0, "window_minutes": 10080, "resets_at": 1797657585}) + "\n", encoding="utf-8")
        (d / "rollout-b.jsonl").write_text(
            "not json\n" + _ev("2026-12-12T07:00:00.000Z",
                               {"used_percent": 12.5, "window_minutes": 10080, "resets_at": 1797657585}) + "\n",
            encoding="utf-8")
        return Path(td.name)

    def test_returns_the_newest_snapshot_only(self):
        rl = latest_codex_rate_limits(self._root())
        self.assertEqual(rl["observed_at"], "2026-12-12T07:00:00.000Z")
        self.assertEqual(rl["primary"]["window_minutes"], 10080)
        self.assertEqual(rl["primary"]["used_percent"], 12.5)
        self.assertNotIn("secondary", rl)  # not merged from the older, different snapshot
        self.assertTrue(rl["primary"]["resets_at_iso"].endswith("Z"))
        # window start = resets_at - window: usable as --reset-anchor
        self.assertEqual(rl["primary"]["window_start_epoch"], 1797657585 - 10080 * 60)

    def test_absent_when_no_rollouts_or_no_rate_limits(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(latest_codex_rate_limits(Path(td)))
            d = Path(td) / "sessions"
            d.mkdir()
            (d / "rollout-x.jsonl").write_text('{"type":"turn_context","payload":{}}\n', encoding="utf-8")
            self.assertIsNone(latest_codex_rate_limits(Path(td)))

    def test_quota_command_attaches_it_only_for_the_codex_provider(self):
        from tokenblame.cli import quota_command

        root = self._root()
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "observatory-ir.json").write_text(json.dumps({"feed": []}), encoding="utf-8")
            res = {}
            for prov in ("codex", "claude"):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = quota_command(out, None, None, reset_anchor="2026-12-09T00:00:00+00:00",
                                       as_of="2026-12-12T08:00:00+00:00", provider=prov, no_refresh=True,
                                       as_json=True, codex_root=root)
                self.assertEqual(rc, 0)
                res[prov] = json.loads(buf.getvalue())
            self.assertEqual(res["codex"]["codex_rate_limits"]["primary"]["window_minutes"], 10080)
            self.assertNotIn("codex_rate_limits", res["claude"])

    def test_table_shows_anchor_line(self):
        rl = latest_codex_rate_limits(self._root())
        q = {"status": "UNCALIBRATED", "window_start": "a", "next_reset": "b", "as_of": "c", "window_sessions": 0,
             "priced_sessions": 0, "window_buckets": {}, "lower_bound_note": "n", "codex_rate_limits": rl}
        out = format_quota_table(q)
        self.assertIn("Codex rate_limits primary", out)
        self.assertIn("used 12.5% of 10080min", out)
        self.assertIn("--used-pct 12.5", out)


if __name__ == "__main__":
    unittest.main()
