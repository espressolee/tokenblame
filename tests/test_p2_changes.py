"""P2: build, summary and open say what changed since the previous build."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from tokenblame import changes, cli, joiner
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_local_tz


def _sess(sid: str, model: str = "claude-opus-5-5", out: int = 2_000) -> SessionRecord:
    now = dt.datetime.now(resolve_local_tz())
    return SessionRecord(session_id=sid, provider="claude", model=model, status="MEASURED",
                         bucket_fidelity="4_bucket", day=now.date().isoformat(), timestamp=now.isoformat(),
                         epoch_sec=now.timestamp(), cwd=None, request_count=1,
                         buckets=TokenBuckets(uncached_input=100, visible_output=out))


def _build(out: Path, sessions: list[SessionRecord]) -> dict:
    def offline(**kw):
        return joiner.build_observatory_ir(**{**kw, "discover_repos": False, "compute_survival": False})

    with mock.patch.object(cli, "harvest_all", return_value=(sessions, {})), \
            mock.patch.object(cli, "build_observatory_ir", side_effect=offline):
        return cli.build_command(None, None, out, None, None)


class TestSinceLastBuild(unittest.TestCase):
    def test_first_build_then_delta(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            first = _build(out, [_sess("a")])
            self.assertIsNone(first["since_last_build"]["delta"])
            self.assertEqual(first["since_last_build"]["current"]["sessions"], 1)
            p = out / changes.SNAPSHOT_NAME
            if os.name != "nt":  # Windows has no group/other mode bits (ACLs instead)
                self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
            second = _build(out, [_sess("a"), _sess("b", out=3_000), _sess("c", model="unpriced-x", out=40_000)])
        d = second["since_last_build"]["delta"]
        self.assertEqual(d["sessions"], 2)
        self.assertEqual(d["generated_output"], 43_000)
        self.assertGreater(d["api_equiv_cost_usd"], 0.0)
        self.assertEqual(d["commits"], 0)
        self.assertEqual(second["since_last_build"]["previous"]["sessions"], 1)

    def test_cost_delta_is_null_when_a_side_is_unmeasured(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _build(out, [_sess("u1", model="unpriced-x")])
            res = _build(out, [_sess("u1", model="unpriced-x"), _sess("p1")])
        self.assertIsNone(res["since_last_build"]["delta"]["api_equiv_cost_usd"])
        line = changes.changes_line(res["since_last_build"])
        self.assertIn("est. UNMEASURED", line)
        self.assertNotIn("$0.00", line)

    def test_line_wording(self):
        self.assertIn("First build recorded", changes.changes_line({"delta": None, "previous": None,
                                                                    "current": {"generated_at": "x"}}))
        ch = {"previous": {"generated_at": "2026-12-08T10:00:00Z"}, "current": {"generated_at": "2026-12-09T10:00:00Z"},
              "delta": {"sessions": 12, "generated_output": 1_250_000, "api_equiv_cost_usd": 34.1, "commits": 5,
                        "verified_sessions": 0, "high_burn_sessions": -1, "repos": 0, "provenance_receipts": 3}}
        line = changes.changes_line(ch)
        self.assertTrue(line.startswith("Since previous build (2026-12-08T10:00:00Z): "), line)
        for part in ("+12 sessions", "+1.25M output", "+$34.10 est.", "+5 commits", "-1 high-burn", "+3 receipts"):
            self.assertIn(part, line)
        self.assertNotIn("verified", line)  # unchanged counters stay out of the line
        self.assertIsNone(changes.changes_line(None))

    def test_summary_and_open_show_the_line(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            _build(out, [_sess("a")])
            _build(out, [_sess("a"), _sess("b")])
            with redirect_stdout(io.StringIO()):
                payload = cli.summary_command(out, out, out, days=7, as_json=True)
            self.assertEqual(payload["since_last_build"]["delta"]["sessions"], 1)
            with redirect_stdout(io.StringIO()) as buf:
                cli.summary_command(out, out, out, days=None, as_json=False)
            self.assertIn("Since previous build", buf.getvalue())
            with redirect_stdout(io.StringIO()) as buf:
                info = cli.open_command(out, out, out, dry_run=True)
            self.assertIn("Since previous build", buf.getvalue())
            self.assertEqual(info["since_last_build"]["delta"]["sessions"], 1)

    def test_build_text_prints_the_line(self):
        res = {"totals": {"measured_buckets": {"generated_output": 1, "fresh_input": 1, "cached_read": 0},
                          "api_equiv_cost_usd": None, "commits": 0, "durability": {}},
               "discovered_repos_count": 0, "html_path": "/tmp/x.html",
               "since_last_build": {"delta": None, "previous": None, "current": {"generated_at": "x"}}}
        with mock.patch.object(cli, "build_command", return_value=res):
            with redirect_stdout(io.StringIO()) as buf:
                cli.main(["build"])
        self.assertIn("First build recorded", buf.getvalue())

    def test_unreadable_snapshot_is_treated_as_first_build(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            (out / changes.SNAPSHOT_NAME).write_text("{not json", encoding="utf-8")
            res = _build(out, [_sess("a")])
            self.assertIsNone(res["since_last_build"]["delta"])
            self.assertEqual(json.loads((out / changes.SNAPSHOT_NAME).read_text())["current"]["sessions"], 1)


if __name__ == "__main__":
    unittest.main()
