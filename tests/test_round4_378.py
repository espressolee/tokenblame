"""#378 round 4: the r3 re-check findings, each from the review's recipe: B1a (a reworded same-session follow-up
header must not keep charging the old owner), B1b (a skipped harness block must consist wholly of harness
elements), M3a (the dashboard path applies the CLI's provider check to a saved file) and M3b (a blank model
override must not widen a model-scoped saved rate)."""
from __future__ import annotations

import datetime as dt
import json

from test_items_378 import (
    CTX_A,
    CTX_B,
    SID_A,
    SID_B,
    _claude_req,
    _claude_user,
    _codex_ctx,
    _codex_meta,
    _preamble,
    _Tok,
)
from test_items_round1_378 import _Case
from test_quota_auto_378 import UTC, _row
from test_quota_round1_378 import _Q
from tokenblame.cli import _resolve_quota_opts

REVIEW = "Please review this transcript:"
CTX = "<environment_context>\n<cwd>/w/c</cwd>\n</environment_context>"


def _reworded(sid: str, ctx: str) -> str:
    return _preamble(sid, ctx).replace("You are a dispatched worker.", "You are an assigned worker.")


def _blocks_claude(sid: str, ts: str, texts: list[str]) -> str:
    return json.dumps({"type": "user", "sessionId": sid, "timestamp": ts, "cwd": "/w/x",
                       "message": {"role": "user", "content": [{"type": "text", "text": t} for t in texts]}})


def _blocks_codex(ts: str, texts: list[str]) -> str:
    return json.dumps({"timestamp": ts, "type": "response_item",
                       "payload": {"type": "message", "role": "user",
                                   "content": [{"type": "input_text", "text": t} for t in texts]}})


class B1aRewordedFollowUp(_Case):
    def bound_then(self, sid: str, later: str) -> dict:
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _claude_user(sid, "2026-12-20T02:00:00Z", later),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        return self.report()

    def test_rewritten_followup(self):
        rep = self.bound_then("c0ffee00-0000-0000-0000-0000000004a1", _reworded(SID_A, CTX_B))
        self.assertEqual(self.by_item(rep), {315: 5})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_rewritten_first(self):
        sid = "c0ffee00-0000-0000-0000-0000000004a2"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _reworded(SID_A, CTX_B)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_rewritten_followup_for_the_current_dispatch_changes_nothing(self):
        rep = self.bound_then("c0ffee00-0000-0000-0000-0000000004a3", _reworded(SID_A, CTX_A))
        self.assertEqual(self.by_item(rep), {315: 22})

    # -- controls --
    def test_control_ordinary_quotation_keeps_owner(self):
        quoted = "\n".join([REVIEW, "\u201c", _preamble(SID_A, CTX_B), "\u201d"])
        self.assertEqual(self.by_item(self.bound_then("c0ffee00-0000-0000-0000-0000000004a4", quoted)), {315: 22})

    def test_control_introduced_quotation_keeps_owner(self):
        quoted = REVIEW + "\n" + _preamble(SID_A, CTX_B)
        self.assertEqual(self.by_item(self.bound_then("c0ffee00-0000-0000-0000-0000000004a5", quoted)), {315: 22})

    def test_control_genuine_follow_up(self):
        rep = self.bound_then("c0ffee00-0000-0000-0000-0000000004a6", _preamble(SID_A, CTX_B))
        self.assertEqual(self.by_item(rep), {315: 5, 316: 17})


class B1bWholeHarnessBlocks(_Case):
    def codex(self, name: str, texts: list[str]) -> dict:
        tok = _Tok()
        self.codex_file(name, [
            _codex_meta(name, "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _blocks_codex("2026-12-20T03:00:02Z", texts),
            tok.line("2026-12-20T03:01:00Z", 100, 30, 19),
        ])
        return self.report()

    def test_two_contexts_around_request(self):
        rep = self.codex("q1", [CTX + "\n" + REVIEW + "\n" + CTX, _preamble(SID_B, CTX_B)])
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 19)

    def test_request_before_a_context(self):
        rep = self.codex("q2", [REVIEW + "\n" + CTX, _preamble(SID_B, CTX_B)])
        self.assertEqual(self.by_item(rep), {})

    def test_context_control(self):
        self.assertEqual(self.by_item(self.codex("q3", [CTX, _preamble(SID_A, CTX_A)])), {315: 19})

    def test_control_two_whole_elements(self):
        both = CTX + "\n<user_instructions>\nbe brief\n</user_instructions>"
        self.assertEqual(self.by_item(self.codex("q4", [both, _preamble(SID_A, CTX_A)])), {315: 19})

    def test_control_agents_md_message(self):
        agents = "# AGENTS.md instructions for /w/c\n\n<INSTRUCTIONS>\nx\n</INSTRUCTIONS>"
        self.assertEqual(self.by_item(self.codex("q5", [agents, _preamble(SID_A, CTX_A)])), {315: 19})


class _Saved(_Q):
    T = dt.datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
    W = "2026-12-21T02:00:00Z"

    def rows(self) -> list[dict]:
        def row(prov: str, model: str, cost: float) -> dict:
            r = _row(prov, self.T, cost)
            r["model"] = model
            return r
        return [row("claude", "m", 20.0), row("claude", "other", 10.0), row("codex", "m", 60.0)]

    def save_scoped(self) -> list[dict]:
        rows = self.rows()
        self.ir(rows)
        rc, saved, err = self.run_quota(provider="claude", model="m", as_of=self.W,
                                        reset_anchor="2026-12-20T00:00:00Z", usd_per_pct=2.0, save=True)
        self.assertEqual(rc, 0, err)
        self.assertEqual(saved["filters"], {"provider": "claude", "model": "m"})
        return rows

    def dashboard(self, **kw):
        return _resolve_quota_opts(quota_file=self.out / "quota_calibration.json", quota_opts=dict(as_of=self.W, **kw))


class M3aDashboardProviderCheck(_Saved):
    def test_codex_m_dashboard(self):
        self.save_scoped()
        with self.assertRaises(ValueError) as cm:
            self.dashboard(provider="codex", model="m")
        self.assertIn("provider", str(cm.exception))

    def test_control_cli_codex_m_exits_2(self):
        self.save_scoped()
        rc, _q, err = self.run_quota(provider="codex", model="m", as_of=self.W)
        self.assertEqual(rc, 2, err)

    def test_control_same_provider_and_model(self):
        self.save_scoped()
        opts = self.dashboard(provider="claude", model="m")
        self.assertEqual(opts["usd_per_pct"], 2.0)


class M3bBlankModelOverride(_Saved):
    def test_blank_cli(self):
        self.save_scoped()
        rc, q, err = self.run_quota(provider="claude", model="", as_of=self.W)
        self.assertEqual(rc, 2, f"a blank --model must not widen the saved model filter: {q}")
        self.assertIn("--model", err)

    def test_blank_dashboard(self):
        self.save_scoped()
        with self.assertRaises(ValueError) as cm:
            self.dashboard(provider="claude", model="  ")
        self.assertIn("model", str(cm.exception))

    def test_control_inherited_model(self):
        self.save_scoped()
        rc, q, err = self.run_quota(provider="claude", as_of=self.W)
        self.assertEqual(rc, 0, err)
        self.assertEqual(q["filters"]["model"], "m")
        self.assertAlmostEqual(q["window_api_equiv_usd"], 20.0)


if __name__ == "__main__":
    import unittest

    unittest.main()
