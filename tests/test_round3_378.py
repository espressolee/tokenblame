"""#378 round 3: the r2 re-check findings, each from the review's recipe: B1 (the worker header must open the
prompt; whole harness blocks; a bound worker quoting a dispatch keeps its owner), M2 (an accepted --next-reset is
the provider's reset), M3 (a saved provider-wide rate does not calibrate --model spend), M4 (the original rate
source survives re-saves) and Minor 2 (anchor hint only for the selected window member and reset)."""
from __future__ import annotations

import datetime as dt
import json
import re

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
from tokenblame.cli import _resolve_quota_opts
from tokenblame.quota import calibrate_quota, parse_iso_dt
from tokenblame.render import _quota_section

REVIEW = "Please review this transcript:"
AGENTS = "# AGENTS.md instructions for /w/c\n\n<INSTRUCTIONS>x</INSTRUCTIONS>"


def _curly(preamble: str) -> str:
    return "\n".join([REVIEW, "\u201c", preamble, "\u201d"])


def _blocks_codex(ts: str, texts: list[str]) -> str:
    return json.dumps({"timestamp": ts, "type": "response_item",
                       "payload": {"type": "message", "role": "user",
                                   "content": [{"type": "input_text", "text": t} for t in texts]}})


class B1HeaderMustOpenThePrompt(_Case):
    def codex(self, name: str, first: str) -> None:
        tok = _Tok()
        self.codex_file(name, [
            _codex_meta(name, "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _codex_user("2026-12-20T03:00:01Z", AGENTS),
            first,
            tok.line("2026-12-20T03:01:00Z", 100, 30, 19),
        ])

    # -- the four negative cases from the review --
    def test_curly_quote(self):
        sid = "c0ffee00-0000-0000-0000-0000000003b1"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _curly(_preamble(SID_B, CTX_B))),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_introduced_paste(self):
        self.codex("p1", _codex_user("2026-12-20T03:00:02Z", REVIEW + "\n" + _preamble(SID_B, CTX_B)))
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 19)

    def test_bound_quote(self):
        sid = "c0ffee00-0000-0000-0000-0000000003b2"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _claude_user(sid, "2026-12-20T02:00:00Z", _curly(_preamble(SID_A, CTX_B))),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 22})

    def test_later_context(self):
        self.codex("p2", _blocks_codex("2026-12-20T03:00:02Z", [
            "<environment_context></environment_context>\n" + REVIEW, _preamble(SID_B, CTX_B)]))
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 19)

    # -- controls: genuine preambles still bind --
    def test_control_genuine_claude_first_message(self):
        sid = "c0ffee00-0000-0000-0000-0000000003b3"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 17})

    def test_control_genuine_codex_after_whole_harness_blocks(self):
        self.codex("p3", _blocks_codex("2026-12-20T03:00:02Z", [
            "<environment_context>\n  <cwd>/w/c</cwd>\n</environment_context>", _preamble(SID_A, CTX_A)]))
        self.assertEqual(self.by_item(self.report()), {315: 19})

    def test_control_header_variant_without_coordinator_session_line(self):
        sid = "c0ffee00-0000-0000-0000-0000000003b4"
        text = re.sub(r"Your coordinator's Hub session ID is: \S+",
                      "Your coordinator receives mail you send with no recipient.", _preamble(SID_A, CTX_A))
        self.assertIn("\nYour coordinator receives mail", text)
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", text),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 17})

    def test_control_same_session_follow_up(self):
        sid = "c0ffee00-0000-0000-0000-0000000003b5"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _claude_user(sid, "2026-12-20T02:00:00Z", _preamble(SID_A, CTX_B)),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 5, 316: 17})


class M2AcceptedOverrideIsTheProviderReset(_Q):
    def test_one_second(self):
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0)])
        self.codex_log(used=30.0, ts="2026-12-26T23:59:59.500Z")
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, q, err = self.run_quota(provider="codex", next_reset="2026-12-26T23:59:59Z",
                                    as_of="2026-12-26T23:59:59.500Z")
        if rc == 0:
            reset_ep = parse_iso_dt(q["next_reset"]).timestamp()
            self.assertEqual(reset_ep, CODEX_RESETS, "an accepted override must be the provider's own reset")
            self.assertLess(parse_iso_dt(q["as_of"]).timestamp(), reset_ep)
        else:
            self.assertEqual(rc, 2, err)

    def test_two_seconds_still_suppressed(self):
        self.rollout("a", [_codex_rl("2026-12-20T01:00:00.000Z", 10.0)])
        self.codex_log(used=30.0, ts="2026-12-26T23:59:59.500Z")
        self.ir([_row("codex", dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 20.0)])
        rc, _q, err = self.run_quota(provider="codex", next_reset="2026-12-26T23:59:58Z",
                                     as_of="2026-12-26T23:59:59.500Z")
        self.assertEqual(rc, 2, err)


class _SavedClaude(_Q):
    def saved_claude(self, **save_kw) -> list[dict]:
        self.claude_log()
        prev_start = dt.datetime.fromtimestamp(CLAUDE_RESETS - 7 * 86400, UTC)
        cur_start = dt.datetime.fromtimestamp(CLAUDE_RESETS + 7 * 86400, UTC)
        other = _row("claude", cur_start + dt.timedelta(hours=4), 10.0)
        other["model"] = "other"
        rows = [_row("claude", prev_start + dt.timedelta(days=1), 100.0),
                _row("claude", cur_start + dt.timedelta(hours=3), 20.0), other]
        self.ir(rows)
        rc, _q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z", save=True, **save_kw)
        self.assertEqual(rc, 0, err)
        return rows

    def drop_logs(self) -> None:
        for p in self.claude_root.rglob("*.jsonl"):
            p.unlink()


class M3SavedProviderRateWithModel(_SavedClaude):
    def test_model_saved(self):
        self.saved_claude()
        self.drop_logs()
        rc, q, err = self.run_quota(provider="claude", model="m", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(q["usd_per_1pct"])
        self.assertIsNone(q["used_pct"])
        self.assertEqual(q["status"], "UNCALIBRATED")
        self.assertIn("--model", q["uncalibrated_reason"])

    def test_control_unfiltered_saved_rate_still_applies(self):
        self.saved_claude()
        self.drop_logs()
        rc, q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["status"], "CALIBRATED")
        self.assertAlmostEqual(q["used_pct"], 30.0)

    def test_control_model_scoped_saved_rate_applies(self):
        self.saved_claude()
        self.drop_logs()
        rc, _q, err = self.run_quota(provider="claude", model="m", usd_per_pct=2.0, as_of="2026-12-21T06:00:00Z",
                                     save=True)
        self.assertEqual(rc, 0, err)
        rc, q, err = self.run_quota(provider="claude", model="m", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["status"], "CALIBRATED")
        self.assertAlmostEqual(q["usd_per_1pct"], 2.0)

    def test_model_filter_with_an_automatic_saved_source_is_not_model_scoped(self):
        """A file whose filters.model matches but whose rate came from a provider-wide source (e.g. written by older
        code or by hand) is not an explicitly model-scoped rate."""
        self.saved_claude()
        self.drop_logs()
        rc, _q, err = self.run_quota(provider="claude", model="m", usd_per_pct=2.0, as_of="2026-12-21T06:00:00Z",
                                     save=True)
        self.assertEqual(rc, 0, err)
        path = self.out / "quota_calibration.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["anchor_source"]["usd_per_pct"] = "claude_429_first_rejection_100pct"
        path.write_text(json.dumps(saved), encoding="utf-8")
        rc, q, err = self.run_quota(provider="claude", model="m", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertIsNone(q["usd_per_1pct"])
        self.assertEqual(q["status"], "UNCALIBRATED")
        opts = _resolve_quota_opts(quota_file=path, quota_opts={"as_of": "2026-12-21T06:00:00Z", "model": "m"})
        self.assertIsNone(opts["usd_per_pct"])

    def test_dashboard_route_with_model(self):
        rows = self.saved_claude()
        opts = _resolve_quota_opts(quota_file=self.out / "quota_calibration.json",
                                   quota_opts={"as_of": "2026-12-21T06:00:00Z", "model": "m"})
        q = calibrate_quota(rows, **opts)
        self.assertIsNone(q["usd_per_1pct"])
        self.assertEqual(q["status"], "UNCALIBRATED")


class M4ReSaveKeepsTheRateSource(_SavedClaude):
    def test_reload(self):
        rows = self.saved_claude()
        self.drop_logs()
        rc, _q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z", save=True)
        self.assertEqual(rc, 0, err)
        rc, q, err = self.run_quota(provider="claude", as_of="2026-12-21T06:00:00Z")
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["anchor_source"]["saved_rate_source"], "claude_429_first_rejection_100pct")
        opts = _resolve_quota_opts(quota_file=self.out / "quota_calibration.json",
                                   quota_opts={"as_of": "2026-12-21T06:00:00Z"})
        self.assertEqual(opts["rate_origin"]["saved_rate_source"], "claude_429_first_rejection_100pct")
        self.assertIn("inferred from the first refusal", _quota_section(calibrate_quota(rows, **opts)))


class Minor2SelectedMemberAndReset(_Q):
    def test_same_duration(self):
        expired = int(dt.datetime(2026, 12, 20, 2, 0, tzinfo=UTC).timestamp())
        rl = {"plan_type": "pro",
              "primary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": CODEX_RESETS},
              "secondary": {"used_percent": 75.0, "window_minutes": 10080, "resets_at": expired}}
        self.rollout("a", [json.dumps({"timestamp": "2026-12-20T01:00:00.000Z", "type": "event_msg",
                                       "payload": {"type": "token_count", "info": None, "rate_limits": rl}})])
        self.ir([])
        rc, text = self.table(provider="codex", as_of="2026-12-21T02:00:00Z")
        self.assertEqual(rc, 0, text)
        self.assertIn("--used-pct 10.0", text)
        self.assertNotIn("--used-pct 75.0", text)

    def test_same_duration_swapped(self):
        """The valid weekly member is selected even when it is the secondary one."""
        expired = int(dt.datetime(2026, 12, 20, 2, 0, tzinfo=UTC).timestamp())
        rl = {"plan_type": "pro",
              "primary": {"used_percent": 75.0, "window_minutes": 10080, "resets_at": expired},
              "secondary": {"used_percent": 10.0, "window_minutes": 10080, "resets_at": CODEX_RESETS}}
        self.rollout("a", [json.dumps({"timestamp": "2026-12-20T01:00:00.000Z", "type": "event_msg",
                                       "payload": {"type": "token_count", "info": None, "rate_limits": rl}})])
        self.ir([])
        rc, text = self.table(provider="codex", as_of="2026-12-21T02:00:00Z")
        self.assertEqual(rc, 0, text)
        self.assertIn("Used: 10.0%", text)
        self.assertIn("--used-pct 10.0", text)
        self.assertNotIn("--used-pct 75.0", text)


if __name__ == "__main__":
    import unittest

    unittest.main()
