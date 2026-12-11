"""P2: precheck-burn carries a 5-line Korean alert; stdout stays JSON unless --format ko is asked for."""
from __future__ import annotations

import datetime as dt
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from tokenblame import cli
from tokenblame.schema import resolve_local_tz


def _burn(sid: str, out: int, cost, repo="svc-a", loop=None) -> dict:
    today = dt.datetime.now(resolve_local_tz()).date().isoformat()
    return {"session_id": sid, "provider": "claude", "model": "claude-opus-5-5", "day": today,
            "attribution": "HIGH_BURN_NO_COMMIT", "repo_name": repo, "lane": "Projects",
            "buckets": {"generated_output": out, "fresh_input": 1000}, "api_equiv_cost_usd": cost,
            "forensics": {"loop_warning": loop} if loop else {}}


def _ir(sessions: list[dict]) -> dict:
    today = dt.datetime.now(resolve_local_tz()).date().isoformat()
    return {"feed": [{"day": today, "session_list": sessions, "commit_list": [], "episode_list": []}]}


def _run(out: Path, sessions: list[dict], fmt: str = "json") -> tuple[int, str]:
    out.mkdir(parents=True, exist_ok=True)
    (out / "observatory-ir.json").write_text(json.dumps(_ir(sessions)), encoding="utf-8")
    with redirect_stdout(io.StringIO()) as buf:
        rc = cli.precheck_burn_command(out, out, out, days=2, min_cost=25.0, min_output=100_000,
                                       no_refresh=True, out_format=fmt)
    return rc, buf.getvalue()


class TestKoreanBurnAlert(unittest.TestCase):
    def test_payload_has_five_korean_lines_and_stdout_stays_json(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = _run(Path(td), [_burn("a", 90_000, 31.5, loop="FAILURE_LOOP(Bash:pytest x9, err=5)"),
                                      _burn("b", 40_000, None, repo="svc-b")])
        self.assertEqual(rc, 0)
        payload = json.loads(out)  # unchanged contract for anything parsing stdout
        lines = payload["alert_text_ko"].split("\n")
        self.assertEqual(len(lines), 5, lines)
        self.assertTrue(lines[0].startswith("[TokenBlame] 고소모 무커밋 세션 2건"), lines[0])
        self.assertIn("출력 130.0K", lines[1])
        self.assertIn("$31.50", lines[1])
        self.assertIn("가격 있는 세션 1/2", lines[1])
        self.assertIn("svc-a", lines[2])
        self.assertIn("FAILURE_LOOP(Bash:pytest x9, err=5)", lines[2])
        self.assertIn("출력 ≥ 100.0K", lines[3])
        self.assertIn("tokenblame open", lines[4])
        self.assertEqual(payload["priced_sessions_count"], 1)

    def test_unpriced_only_is_unmeasured_not_zero(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = _run(Path(td), [_burn("u", 150_000, None)])
        payload = json.loads(out)
        self.assertEqual(rc, 0)
        self.assertIsNone(payload["new_api_equiv_cost_usd"])
        self.assertIn("추정 비용 미측정", payload["alert_text_ko"])
        self.assertNotIn("$0.00", payload["alert_text_ko"])

    def test_format_ko_prints_exactly_the_five_lines(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = _run(Path(td), [_burn("a", 120_000, 40.0)], fmt="ko")
            pending = json.loads((Path(td) / "pending_burn_alert.json").read_text(encoding="utf-8"))
        self.assertEqual(rc, 0)
        self.assertEqual(out.rstrip("\n").split("\n"), pending["alert_text_ko"].split("\n"))
        self.assertTrue(all(len(line) <= 120 for line in out.splitlines()))

    def test_cost_threshold_wording_when_cost_breaches(self):
        with tempfile.TemporaryDirectory() as td:
            _rc, out = _run(Path(td), [_burn("a", 30_000, 60.0)])
        self.assertIn("비용 ≥ $25.00 초과", json.loads(out)["alert_text_ko"].split("\n")[3])

    def test_no_breach_in_korean(self):
        with tempfile.TemporaryDirectory() as td:
            rc, out = _run(Path(td), [_burn("a", 1_000, 0.5)], fmt="ko")
            rc_json, out_json = _run(Path(td) / "j", [_burn("a", 1_000, 0.5)])
        self.assertEqual(rc, 1)
        self.assertEqual(out.strip(), "[TokenBlame] 새 고소모 기준 초과 없음")
        self.assertEqual(out_json.strip(), "no new high-burn threshold breach")
        self.assertEqual(rc_json, 1)

    def test_cli_flag(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "observatory-ir.json").write_text(json.dumps(_ir([_burn("a", 120_000, 40.0)])), encoding="utf-8")
            with redirect_stdout(io.StringIO()) as buf:
                rc = cli.main(["precheck-burn", "--no-refresh", "--format", "ko", "--out-dir", str(out)])
        self.assertEqual(rc, 0)
        self.assertEqual(len(buf.getvalue().rstrip("\n").split("\n")), 5)


if __name__ == "__main__":
    unittest.main()
