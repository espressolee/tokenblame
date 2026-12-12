"""#281: precheck-burn must hand the decision to the caller BEFORE it writes dedup keys.

Red on 7250dff (state written, then health, then stdout): an interruption between state write and stdout leaves
keys in burn_alert_state.json although the caller never saw the alert, so the retry returns 1 (alert lost).
Green: stdout first; a failed/killed emit leaves no keys and the retry re-emits (at-least-once).
"""
from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tokenblame import cli
from tokenblame.schema import resolve_local_tz


def _session(sid: str, out: int, cost) -> dict:
    today = dt.datetime.now(resolve_local_tz()).date().isoformat()
    return {"session_id": sid, "provider": "claude", "model": "claude-opus-5-5", "day": today,
            "attribution": "HIGH_BURN_NO_COMMIT", "repo_name": "svc", "lane": "Projects",
            "buckets": {"generated_output": out, "fresh_input": 1000}, "api_equiv_cost_usd": cost, "forensics": {}}


def _write_ir(out: Path, sessions: list[dict]) -> None:
    today = dt.datetime.now(resolve_local_tz()).date().isoformat()
    out.mkdir(parents=True, exist_ok=True)
    ir = {"feed": [{"day": today, "session_list": sessions, "commit_list": [], "episode_list": []}]}
    (out / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")


def _check(out: Path, **kw) -> tuple[int, str]:
    with redirect_stdout(io.StringIO()) as buf:
        rc = cli.precheck_burn_command(out, out, out, days=2, min_cost=25.0, min_output=100_000,
                                       no_refresh=True, **kw)
    return rc, buf.getvalue()


class _DyingStdout:
    """stdout that records whether the dedup state existed at emit time, then fails like a closed pipe."""

    def __init__(self, state: Path):
        self.state = state
        self.state_existed_at_emit: bool | None = None

    def write(self, _s: str) -> int:
        if self.state_existed_at_emit is None:
            self.state_existed_at_emit = self.state.exists()
        raise BrokenPipeError("simulated interruption at emit")

    def flush(self) -> None:
        pass


class TestDecisionBeforeDedup(unittest.TestCase):
    def test_failed_emit_writes_no_dedup_keys_and_retry_re_emits(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            _write_ir(out, [_session("a", 150_000, 40.0)])
            dying = _DyingStdout(out / "burn_alert_state.json")
            with mock.patch("sys.stdout", dying), self.assertRaises(BrokenPipeError):
                cli.precheck_burn_command(out, out, out, days=2, min_cost=25.0, min_output=100_000, no_refresh=True)
            self.assertFalse(dying.state_existed_at_emit, "dedup state existed before the decision was emitted")
            self.assertFalse((out / "burn_alert_state.json").exists())
            rc, text = _check(out)
            self.assertEqual(rc, 0, "retry after a failed emit must re-emit the alert, not report no breach")
            self.assertEqual(len(json.loads(text)["candidate_keys"]), 1)

    def test_successful_emit_still_dedups_next_check(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            _write_ir(out, [_session("a", 150_000, 40.0)])
            rc, text = _check(out)
            self.assertEqual(rc, 0)
            keys = json.loads(text)["candidate_keys"]
            state = json.loads((out / "burn_alert_state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["alerted_keys"], keys)
            rc2, _ = _check(out)
            self.assertEqual(rc2, 1)

    def test_defer_ack_writes_no_keys_until_ack(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            _write_ir(out, [_session("a", 150_000, 40.0)])
            rc, text = _check(out, defer_ack=True)
            self.assertEqual(rc, 0)
            self.assertFalse((out / "burn_alert_state.json").exists())
            self.assertEqual(cli.ack_burn_alert_command(out), 0)
            rc2, _ = _check(out)
            self.assertEqual(rc2, 1)


if __name__ == "__main__":
    unittest.main()
