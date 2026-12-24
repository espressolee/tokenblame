"""#378 round 2: re-check findings B1 (non-fenced quotation), M3 (spend-end pairing), M2 (conflicting
--next-reset), M4 (estimate label on the saved-file route and dashboard) and the two minors, each from the
review's recipe."""
from __future__ import annotations

import datetime as dt
import io
import json
from contextlib import redirect_stderr, redirect_stdout

from test_items_378 import (
    CTX_A,
    CTX_B,
    SID_A,
    SID_B,
    _claude_req,
    _claude_user,
    _codex_ctx,
    _codex_meta,
    _codex_user,
    _preamble,
    _Tok,
)
from test_items_round1_378 import _Case
from test_quota_auto_378 import CLAUDE_RESETS, CODEX_RESETS, UTC, _codex_rl, _row
from test_quota_round1_378 import _Q
from tokenblame.cli import _resolve_quota_opts, quota_command
from tokenblame.quota import calibrate_quota
from tokenblame.render import _quota_section


class B1StructuralBinding(_Case):
    def test_html_blockquote(self):
        sid = "c0ffee00-0000-0000-0000-0000000002b1"
        text = "\n".join(["Please review this transcript", "<blockquote>", _preamble(SID_B, CTX_B), "</blockquote>"])
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", text),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_preamble_that_is_not_the_first_user_message_does_not_bind(self):
        sid = "c0ffee00-0000-0000-0000-0000000002b2"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T00:59:00Z", "hi, can you help me with something?"),
            _claude_req(sid, "2026-12-20T00:59:30Z", "r0", out=5),
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["no_dispatch"]["generated_output"], 5)
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_codex_harness_context_before_the_preamble_still_binds(self):
        tok = _Tok()
        self.codex_file("h1", [
            _codex_meta("h1", "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _codex_user("2026-12-20T03:00:01Z", "# AGENTS.md instructions for /w/c\n\n<INSTRUCTIONS>x</INSTRUCTIONS>"),
            _codex_user("2026-12-20T03:00:01Z", "<environment_context>\n  <cwd>/w/c</cwd>\n</environment_context>"),
            _codex_user("2026-12-20T03:00:02Z", _preamble(SID_A, CTX_A)),
            tok.line("2026-12-20T03:01:00Z", 100, 30, 19),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 19})

    def test_quoted_follow_up_inside_a_bound_worker_does_not_move_ownership(self):
        sid = "c0ffee00-0000-0000-0000-0000000002b3"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _claude_user(sid, "2026-12-20T02:00:00Z",
                         "\n".join(["Please review this transcript", "<blockquote>", _preamble(SID_A, CTX_B),
                                    "</blockquote>"])),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 22})


def _blocks_claude(sid: str, ts: str, texts: list[str]) -> str:
    return json.dumps({"type": "user", "sessionId": sid, "timestamp": ts, "cwd": "/w/x",
                       "message": {"role": "user", "content": [{"type": "text", "text": t} for t in texts]}})


def _blocks_codex(ts: str, texts: list[str]) -> str:
    return json.dumps({"timestamp": ts, "type": "response_item",
                       "payload": {"type": "message", "role": "user",
                                   "content": [{"type": "input_text", "text": t} for t in texts]}})


class B1PreambleInALaterContentBlock(_Case):
    """Final check: "opens the message" means the message's first text block, not any block of it."""

    LEAD = "For reference, this is what the other worker got:"

    def test_claude_first_message_with_the_preamble_in_a_later_block(self):
        sid = "c0ffee00-0000-0000-0000-0000000002b4"
        self.claude_file(sid, [
            _blocks_claude(sid, "2026-12-20T01:00:00Z", [self.LEAD, _preamble(SID_B, CTX_B)]),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_codex_first_message_with_the_preamble_in_a_later_block(self):
        tok = _Tok()
        self.codex_file("h2", [
            _codex_meta("h2", "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _codex_user("2026-12-20T03:00:01Z", "# AGENTS.md instructions for /w/c\n\n<INSTRUCTIONS>x</INSTRUCTIONS>"),
            _blocks_codex("2026-12-20T03:00:02Z", [self.LEAD, _preamble(SID_B, CTX_B)]),
            tok.line("2026-12-20T03:01:00Z", 100, 30, 19),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 19)

    def test_replayed_same_session_preamble_in_a_later_block_keeps_ownership(self):
        sid = "c0ffee00-0000-0000-0000-0000000002b5"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _blocks_claude(sid, "2026-12-20T02:00:00Z", ["The history so far:", _preamble(SID_A, CTX_B)]),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 22})


class B1KeepsControlPlaneCwd(_Case):
    """Regression found on real data while fixing B1: reading the first user message must not lose the Claude
    session's cwd, which classifies coordinator sessions as control plane."""

    def test_claude_coordinator_session_stays_control_plane(self):
        import os
        from unittest import mock

        bot = self.home / "hub" / "bots" / "coord"
        env = mock.patch.dict(os.environ, {"TOKENBLAME_CONTROL_PLANE_PATHS": str(self.home / "hub" / "bots" / "*")})
        env.start()
        self.addCleanup(env.stop)
        sid = "c0ffee00-0000-0000-0000-0000000002c1"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", "dispatch the next item"),
            json.dumps({"type": "assistant", "sessionId": sid, "timestamp": "2026-12-20T01:00:30Z", "cwd": str(bot),
                        "message": {"role": "assistant", "content": [
                            {"type": "text", "text": f"running worker-start ... --dispatch-id {CTX_A}"}]}}),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17, cwd=str(bot)),
        ])
        rep = self.report()
        self.assertEqual(rep["unattributed"]["control_plane"]["generated_output"], 17)


class M3SpendEndPairing(_Q):
    def _iso_row(self, when: dt.datetime, cost: float, model: str = "m") -> dict:
        r = _row("codex", when, cost)
        r["model"] = model
        r.pop("epoch_sec")
        return r

    def test_timestamp_only(self):
        self.codex_log(used=30.0, ts="2026-12-21T02:00:00.000Z")
        self.ir([self._iso_row(dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["used_pct"], 30.0)
        self.assertIsNone(q["usd_per_1pct"])
        self.assertEqual(q["status"], "UNCALIBRATED")
        self.assertEqual(q["anchor_source"]["data_as_of"], "2026-12-20T01:00:00+00:00")

    def test_timestamp_only_row_pairs_with_an_exact_reading(self):
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0)])
        self.codex_log(used=30.0, ts="2026-12-21T02:00:00.000Z")
        self.ir([self._iso_row(dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertAlmostEqual(q["usd_per_1pct"], 2.0)
        self.assertEqual(q["anchor_source"]["usd_per_pct"], "codex_rate_limits_at_data_end")

    def test_model(self):
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0), _codex_rl("2026-12-20T01:10:00.000Z", 20.0)])
        self.codex_log(used=30.0, ts="2026-12-21T02:00:00.000Z")
        other = _row("codex", dt.datetime(2026, 12, 20, 1, 10, tzinfo=UTC), 5.0)
        other["model"] = "other"
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0), other])
        rc, q, err = self.run_quota(provider="codex", model="m", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(q["usd_per_1pct"])
        self.assertIsNone(q["remaining_api_equiv_usd"])
        self.assertEqual(q["status"], "UNCALIBRATED")
        self.assertIn("--model", q["uncalibrated_reason"])
        self.assertIsNone(q["anchor_source"]["usd_per_pct"])


class M2ConflictingResetOverride(_Q):
    def _setup(self) -> None:
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0)])
        self.codex_log(used=30.0, ts="2026-12-21T02:00:00.000Z")
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])

    def test_overridden_reset(self):
        self._setup()
        rc, q, err = self.run_quota(provider="codex", next_reset="2026-12-21T00:00:00Z", as_of="2026-12-21T03:00:00Z")
        self.assertNotEqual((q or {}).get("status"), "CALIBRATED")
        self.assertEqual(rc, 2)
        self.assertIn("--next-reset", err)

    def test_matching_override_is_accepted(self):
        self._setup()
        rc, q, err = self.run_quota(provider="codex", next_reset="2026-12-27T00:00:00Z", as_of="2026-12-21T03:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["status"], "CALIBRATED")
        self.assertEqual(q["used_pct"], 30.0)


class M4EstimateOnSavedFileAndDashboard(_Q):
    def _saved_claude(self) -> dict:
        self.claude_log()
        prev_start = dt.datetime.fromtimestamp(CLAUDE_RESETS - 7 * 86400, UTC)
        cur_start = dt.datetime.fromtimestamp(CLAUDE_RESETS + 7 * 86400, UTC)
        rows = [_row("claude", prev_start + dt.timedelta(days=1), 100.0),
                _row("claude", cur_start + dt.timedelta(hours=3), 20.0)]
        self.ir(rows)
        rc, _q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z", save=True)
        self.assertEqual(rc, 0, err)
        return {"rows": rows}

    def test_dashboard(self):
        ctx = self._saved_claude()
        opts = _resolve_quota_opts(quota_file=self.out / "quota_calibration.json",
                                   quota_opts={"as_of": "2026-12-21T06:00:00Z"})
        q = calibrate_quota(ctx["rows"], **opts)
        html = _quota_section(q)
        self.assertIn("20.0% used (estimate)", html)
        self.assertIn("80.0% remaining (estimate)", html)
        self.assertIn("inferred from the first refusal", html)

    def test_saved_file_route(self):
        self._saved_claude()
        for p in self.claude_root.rglob("*.jsonl"):
            p.unlink()                                     # no 429 record left: the saved file is the only source
        rc, q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["anchor_source"]["usd_per_pct"], "saved_file")
        self.assertEqual(q["anchor_source"]["used_pct_basis"], "estimate")
        self.assertEqual(q["anchor_source"]["saved_rate_source"], "claude_429_first_rejection_100pct")
        rc, text = self.table(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertIn("Used: 20.0% (estimate)", text)
        self.assertIn("inferred from the first refusal", text)


class MinorWindows(_Q):
    def _snap(self, ts: str, windows: list[tuple[str, float, float, int]]) -> str:
        rl = {"plan_type": "pro", "primary": None, "secondary": None}
        for name, used, mins, resets in windows:
            rl[name] = {"used_percent": used, "window_minutes": mins, "resets_at": resets}
        return json.dumps({"timestamp": ts, "type": "event_msg",
                           "payload": {"type": "token_count", "info": None, "rate_limits": rl}})

    def test_fraction(self):
        self.rollout("a", [self._snap("2026-12-20T01:00:00.000Z", [("primary", 10.0, 10080.5, CODEX_RESETS)])])
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, _q, _err = self.run_quota(provider="codex", as_of="2026-12-20T02:00:00Z")
        self.assertEqual(rc, 2)

    def test_mixed(self):
        expired = int(dt.datetime(2026, 12, 20, 0, 30, tzinfo=UTC).timestamp())
        self.rollout("a", [self._snap("2026-12-20T00:20:00.000Z", [("primary", 75.0, 300, expired),
                                                                   ("secondary", 10.0, 10080, CODEX_RESETS)])])
        self.ir([])
        rc, text = self.table(provider="codex", as_of="2026-12-20T02:00:00Z")
        self.assertEqual(rc, 0, text)
        self.assertIn("--used-pct 10.0", text)
        self.assertNotIn("--used-pct 75.0", text)


if __name__ == "__main__":
    import unittest

    unittest.main()
