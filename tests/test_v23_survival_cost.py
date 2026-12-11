"""v2.3: unmerged-branch commits leave the survival denominator (PENDING_UNMERGED), and spend with
no priced session is reported as UNMEASURED instead of $0.00."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import tempfile
import unittest

from tokenblame.cli import summary_command
from tokenblame.joiner import build_observatory_ir
from tokenblame.render import render_observatory_html
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_local_tz
from tokenblame.store import write_observatory_store
from tokenblame.survival import measure_30d_line_survival, measure_cohort_line_survival


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    p = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                       env={**base, **(env or {})})
    return p.stdout.strip()


class TestPendingUnmerged(unittest.TestCase):
    def _repo(self, td: str):
        repo = Path(td) / "r"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "Dev")
        _git(repo, "config", "user.email", "dev@example.com")
        _git(repo, "config", "commit.gpgsign", "false")
        old = "2026-09-01T10:00:00+00:00"
        env = {"GIT_AUTHOR_DATE": old, "GIT_COMMITTER_DATE": old}
        (repo / "base.py").write_text("def base_function_one():\n    return 'base value'\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "init", env=env)
        (repo / "merged.py").write_text("def merged_helper_alpha():\n    return 'merged alpha value'\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "merged work", env=env)
        merged_oid = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", "-b", "feat/unmerged")
        (repo / "pending.py").write_text(
            "def pending_feature_gamma(x):\n    total_value = x * 3\n    return total_value\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "unmerged work", env=env)
        pending_oid = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", "main")
        return repo, merged_oid, pending_oid

    def test_unmerged_branch_commit_is_pending_not_zero_percent(self):
        with tempfile.TemporaryDirectory() as td:
            repo, merged_oid, pending_oid = self._repo(td)
            res = measure_30d_line_survival(str(repo), [merged_oid, pending_oid])
        self.assertEqual(res["added_lines"], 2)
        self.assertEqual(res["surviving_lines"], 2)
        self.assertEqual(res["pending_unmerged_oids"], [pending_oid])
        self.assertEqual(res["pending_unmerged_lines"], 3)
        self.assertEqual(res["pending_unmerged_commits"], 1)
        self.assertNotIn(pending_oid, res["per_oid"])
        self.assertEqual(res["measured_commits"], 1)
        # v2.2.4 coverage accounting is kept: the commit is still eligible and selected
        self.assertEqual((res["eligible_commits"], res["selected_commits"]), (2, 2))

    def test_cohort_keeps_unmerged_out_of_denominator(self):
        with tempfile.TemporaryDirectory() as td:
            repo, _merged, pending_oid = self._repo(td)
            ep = dt.datetime.fromisoformat("2026-09-01T10:00:00+00:00").timestamp()
            res = measure_cohort_line_survival(
                str(repo), [{"oid": pending_oid, "epoch_sec": ep}], as_of_epoch=ep + 40 * 86400, horizons_days=(30,))
        t30 = res["t30d"]
        self.assertEqual(t30["added_lines"], 0)
        self.assertEqual(t30["pending_unmerged_commits"], 1)
        self.assertEqual(t30["pending_unmerged_lines"], 3)
        self.assertIsNone(t30["retention_pct"])
        self.assertEqual(t30["status"], "PENDING_UNMERGED")
        self.assertEqual(t30["matured_commits"], 1)

    def test_cohort_status_measured_and_unmeasured(self):
        with tempfile.TemporaryDirectory() as td:
            repo, merged_oid, _pending = self._repo(td)
            ep = dt.datetime.fromisoformat("2026-09-01T10:00:00+00:00").timestamp()
            res = measure_cohort_line_survival(
                str(repo), [{"oid": merged_oid, "epoch_sec": ep}], as_of_epoch=ep + 40 * 86400, horizons_days=(30, 60))
        self.assertEqual(res["t30d"]["status"], "MEASURED")
        self.assertEqual(res["t60d"]["status"], "UNMEASURED")


def _sess(sid: str, model: str, out: int = 1000) -> SessionRecord:
    now = dt.datetime.now(resolve_local_tz())
    return SessionRecord(session_id=sid, provider="claude", model=model, status="MEASURED",
                         bucket_fidelity="4_bucket", day=now.date().isoformat(), timestamp=now.isoformat(),
                         epoch_sec=now.timestamp(), cwd=None, request_count=1,
                         buckets=TokenBuckets(uncached_input=100, visible_output=out))


class TestHonestNullCost(unittest.TestCase):
    def _ir(self, sessions):
        return build_observatory_ir(sessions, [], [], {}, {}, discover_repos=False, compute_survival=False)

    def test_ir_cost_is_none_when_nothing_is_priced(self):
        ir = self._ir([_sess("u1", "unpriced-preview-model")])
        self.assertIsNone(ir["totals"]["api_equiv_cost_usd"])
        self.assertIsNone(ir["totals"]["attribution_breakdown"]["NON_GIT_WORKSPACE"]["api_equiv_cost_usd"])
        self.assertIsNone(ir["feed"][0]["cost_usd"])
        self.assertIsNone(ir["heatmap"][0]["cost_usd"])
        html = render_observatory_html(ir)
        self.assertIn("UNMEASURED", html)
        self.assertNotIn("$0.00</strong>", html)

    def test_ir_cost_is_a_number_when_something_is_priced(self):
        ir = self._ir([_sess("p1", "claude-opus-5-5"), _sess("u1", "unpriced-preview-model")])
        self.assertIsInstance(ir["totals"]["api_equiv_cost_usd"], float)
        self.assertGreater(ir["totals"]["api_equiv_cost_usd"], 0.0)
        # an empty category reports no spend measured, not $0.00
        self.assertIsNone(ir["totals"]["attribution_breakdown"]["HIGH_BURN_NO_COMMIT"]["api_equiv_cost_usd"])

    def test_store_summary_reports_unmeasured_for_unpriced_window(self):
        s = _sess("u1", "unpriced-preview-model")
        ir = self._ir([s])
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            write_observatory_store(out / "observatory.sqlite", ir, [s], [], [])
            with redirect_stdout(io.StringIO()):
                filtered = summary_command(out, out, out, days=7, as_json=True)
                all_time = summary_command(out, out, out, days=None, as_json=True)
            with redirect_stdout(io.StringIO()) as buf:
                summary_command(out, out, out, days=7, as_json=False)
        self.assertIsNone(filtered["totals"]["api_equiv_cost_usd"])
        self.assertIsNone(filtered["top_models"][0]["api_equiv_cost_usd"])
        self.assertIsNone(all_time["totals"]["api_equiv_cost_usd"])
        self.assertIn("Est. Cost: UNMEASURED", buf.getvalue())

    def test_build_text_output_prints_unmeasured(self):
        from unittest import mock
        from tokenblame import cli
        res = {"totals": {"measured_buckets": {"generated_output": 1, "fresh_input": 1, "cached_read": 0},
                          "api_equiv_cost_usd": None, "commits": 0, "durability": {}},
               "discovered_repos_count": 0, "html_path": "/tmp/x.html"}
        with mock.patch.object(cli, "build_command", return_value=res):
            with redirect_stdout(io.StringIO()) as buf:
                rc = cli.main(["build"])
        self.assertEqual(rc, 0)
        self.assertIn("Est. UNMEASURED", buf.getvalue())

    def test_ir_fallback_summary_reports_unmeasured(self):
        s = _sess("u1", "unpriced-preview-model")
        ir = self._ir([s])
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                filtered = summary_command(out, out, out, days=7, as_json=True)
        self.assertIsNone(filtered["totals"]["api_equiv_cost_usd"])
        self.assertIsNone(filtered["top_models"][0]["api_equiv_cost_usd"])


if __name__ == "__main__":
    unittest.main()
