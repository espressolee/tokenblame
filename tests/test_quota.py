"""Tests for TokenBlame v2.5 subscription quota & runway calibrator (`tokenblame quota`)."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
import zoneinfo

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tokenblame import cli  # noqa: E402
from tokenblame import quota  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.redact import build_shareable_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402
from tokenblame.schema import SessionRecord, TokenBuckets  # noqa: E402


def _make_session(
    sid: str,
    ts_iso: str,
    *,
    provider: str = "claude",
    model: str = "claude-opus-4-6",
    uncached_input: int = 10_000,
    cache_write: int = 20_000,
    cached_read: int = 200_000,
    visible_output: int = 8_000,
    reasoning_output: int = 2_000,
    status: str = "MEASURED",
    bucket_fidelity: str = "4_bucket",
) -> SessionRecord:
    d = dt.datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
    return SessionRecord(
        session_id=sid,
        provider=provider,
        model=model,
        status=status,
        bucket_fidelity=bucket_fidelity,
        day=d.date().isoformat(),
        timestamp=d.isoformat(),
        epoch_sec=d.timestamp(),
        cwd="/home/dev/projects/app",
        request_count=5,
        buckets=TokenBuckets(
            uncached_input=uncached_input,
            cache_write=cache_write,
            cached_read=cached_read,
            visible_output=visible_output,
            reasoning_output=reasoning_output,
        ),
    )


def _write_ir(out_dir: Path, sessions: list[SessionRecord]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    ir = build_observatory_ir(
        sessions=sessions,
        commits=[],
        episodes=[],
        repo_map={},
        harvest_stats={},
        discover_repos=False,
        compute_survival=False,
    )
    ir_path = out_dir / "observatory-ir.json"
    ir_path.write_text(json.dumps(ir), encoding="utf-8")
    return ir_path


class TestQuotaCalibrationMath(unittest.TestCase):
    def test_4bucket_calibration_iso_anchor_and_exhaustion_runway(self):
        # claude-opus-4-6 rates per 1M: in=$5, cw=$6.25, cr=$0.50, out=$25
        # Each session with 1M uncached_in ($5) + 0 cw + 2M cr ($1) + 0.56M out ($14) = $20.00
        # Two sessions inside window: s1 (36h ago), s2 (6h ago) -> window = $40.00, 24h = $20.00
        # One session before anchor (s0) must be excluded.
        # One unexposed session inside window must be excluded.
        s0 = _make_session(
            "s0-old",
            "2026-12-05T17:00:00+08:00",
            uncached_input=1_000_000, cache_write=0, cached_read=2_000_000,
            visible_output=560_000, reasoning_output=0,
        )
        s1 = _make_session(
            "s1-win",
            "2026-12-06T12:00:00+08:00",
            uncached_input=1_000_000, cache_write=0, cached_read=2_000_000,
            visible_output=500_000, reasoning_output=60_000,
        )
        s2 = _make_session(
            "s2-24h",
            "2026-12-08T12:00:00+08:00",
            uncached_input=1_000_000, cache_write=0, cached_read=2_000_000,
            visible_output=560_000, reasoning_output=0,
        )
        s_unexp = _make_session(
            "s-unexp",
            "2026-12-08T13:00:00+08:00",
            status="UNEXPOSED_LOCALLY",
            bucket_fidelity="estimated_transcript",
            uncached_input=9_999_999,
            visible_output=9_999_999,
        )
        rows = [s.to_dict() for s in (s0, s1, s2, s_unexp)]

        res = quota.calibrate_quota(
            rows,
            reset_anchor="2026-12-05T18:00:00+08:00",
            next_reset="2026-12-12T18:00:00+08:00",
            used_pct=40.0,
            as_of="2026-12-08T18:00:00+08:00",
        )
        self.assertEqual(res["status"], "CALIBRATED")
        self.assertEqual(res["window_sessions"], 2)
        self.assertEqual(res["window_buckets"]["uncached_input"], 2_000_000)
        self.assertEqual(res["window_buckets"]["cache_write"], 0)
        self.assertEqual(res["window_buckets"]["cache_read"], 4_000_000)
        self.assertEqual(res["window_buckets"]["generated_output"], 1_120_000)
        self.assertAlmostEqual(res["window_api_equiv_usd"], 40.0, places=4)
        self.assertAlmostEqual(res["estimated_100pct_usd"], 100.0, places=4)
        self.assertAlmostEqual(res["usd_per_1pct"], 1.0, places=4)
        self.assertAlmostEqual(res["remaining_pct"], 60.0, places=4)
        self.assertAlmostEqual(res["remaining_api_equiv_usd"], 60.0, places=4)
        # 24h spend = $20.00 -> 20/24 = 0.833333 USD/hr; remaining $60 / (20/24) = 72.0h
        # 2026-12-08T18:00 + 72h = 2026-12-11T18:00 < next_reset (2026-12-12T18:00)
        self.assertAlmostEqual(res["burn_rate_24h_usd_per_hour"], 20.0 / 24.0, places=4)
        self.assertAlmostEqual(res["runway_hours"], 72.0, places=2)
        self.assertEqual(res["projected_exhaustion_at"], "2026-12-11T18:00:00+08:00")

    def test_weekday_anchor_and_clears_reset(self):
        # Reference time: Tue 2026-12-08 18:00 +08:00.
        # "Sat 18:00 +08:00" resolves to Sat 2026-12-05 18:00 +08:00, next_reset 2026-12-12 18:00 +08:00.
        # Window spend = $50.00 at used_pct = 20% -> 100% = $250.00, remaining = $200.00.
        # 24h spend = $10.00 -> burn = $10/24 hr -> runway = 480h > 96h to reset -> CLEARS_RESET.
        s1 = _make_session(
            "s1",
            "2026-12-06T10:00:00+08:00",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=1_600_000, reasoning_output=0,  # $40.00 at $25/1M
        )
        s2 = _make_session(
            "s2",
            "2026-12-08T10:00:00+08:00",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=400_000, reasoning_output=0,  # $10.00 at $25/1M
        )
        res = quota.calibrate_quota(
            [s1.to_dict(), s2.to_dict()],
            reset_anchor="Sat 18:00 +08:00",
            used_pct=20.0,
            as_of="2026-12-08T18:00:00+08:00",
        )
        self.assertEqual(res["window_start"], "2026-12-05T18:00:00+08:00")
        self.assertEqual(res["next_reset"], "2026-12-12T18:00:00+08:00")
        self.assertAlmostEqual(res["estimated_100pct_usd"], 250.0, places=4)
        self.assertAlmostEqual(res["usd_per_1pct"], 2.5, places=4)
        self.assertEqual(res["projected_exhaustion_at"], "CLEARS_RESET")

    def test_usd_per_pct_constant_infers_used_and_remaining(self):
        s1 = _make_session(
            "s1",
            "2026-12-07T10:00:00Z",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=1_000_000, reasoning_output=0,  # $25.00
        )
        res = quota.calibrate_quota(
            [s1.to_dict()],
            reset_anchor="2026-12-06T00:00:00Z",
            usd_per_pct=2.0,  # 100% = $200.00 -> $25 used = 12.5%
            as_of="2026-12-07T12:00:00Z",
        )
        self.assertEqual(res["status"], "CALIBRATED")
        self.assertAlmostEqual(res["estimated_100pct_usd"], 200.0, places=4)
        self.assertAlmostEqual(res["used_pct"], 12.5, places=4)
        self.assertAlmostEqual(res["remaining_pct"], 87.5, places=4)
        self.assertAlmostEqual(res["remaining_api_equiv_usd"], 175.0, places=4)

    def test_zero_used_pct_without_usd_per_pct_is_uncalibrated(self):
        s1 = _make_session("s1", "2026-12-07T10:00:00Z")
        res = quota.calibrate_quota(
            [s1.to_dict()],
            reset_anchor="2026-12-06T00:00:00Z",
            used_pct=0.0,
            as_of="2026-12-07T12:00:00Z",
        )
        self.assertEqual(res["status"], "UNCALIBRATED")
        self.assertIsNone(res["estimated_100pct_usd"])
        self.assertIsNone(res["usd_per_1pct"])
        self.assertIsNone(res["remaining_api_equiv_usd"])

    def test_portable_timezone_parsing_without_tzdata(self):
        def _no_db(key, *a, **k):
            raise zoneinfo.ZoneInfoNotFoundError(key)

        s1 = _make_session("s1", "2026-12-07T10:00:00+08:00")
        with mock.patch.object(zoneinfo, "ZoneInfo", _no_db):
            res = quota.calibrate_quota(
                [s1.to_dict()],
                reset_anchor="Sat 18:00 +08:00",
                used_pct=10.0,
                as_of="2026-12-08T18:00:00+08:00",
            )
        self.assertEqual(res["status"], "CALIBRATED")
        self.assertEqual(res["window_start"], "2026-12-05T18:00:00+08:00")


class TestQuotaCLIAndDashboard(unittest.TestCase):
    def test_cli_quota_json_and_human_table_and_save(self):
        s1 = _make_session(
            "s1",
            "2026-12-07T12:00:00+08:00",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=1_000_000, reasoning_output=0,  # $25.00
        )
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            _write_ir(out_dir, [s1])

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc = cli.main([
                    "quota",
                    "--out-dir", str(out_dir),
                    "--reset-anchor", "Sat 18:00 +08:00",
                    "--used-pct", "25",
                    "--as-of", "2026-12-08T12:00:00+08:00",
                    "--save",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["status"], "CALIBRATED")
            self.assertAlmostEqual(payload["estimated_100pct_usd"], 100.0, places=2)
            self.assertTrue((out_dir / "quota_calibration.json").is_file())

            # Re-run without --used-pct using saved calibration constant + human-readable table
            buf_txt = io.StringIO()
            with redirect_stdout(buf_txt):
                rc2 = cli.main([
                    "quota",
                    "--out-dir", str(out_dir),
                    "--as-of", "2026-12-08T12:00:00+08:00",
                ])
            self.assertEqual(rc2, 0)
            txt = buf_txt.getvalue()
            self.assertIn("Subscription Quota", txt)
            self.assertIn("$100.00", txt)
            self.assertIn("25.0%", txt)

    def test_cli_invalid_percentages_exit_code_2(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            _write_ir(out_dir, [])
            for bad in ("-1", "100.5", "nan"):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = cli.main([
                        "quota",
                        "--out-dir", str(out_dir),
                        "--reset-anchor", "2026-12-05T18:00:00Z",
                        "--used-pct", bad,
                    ])
                self.assertEqual(rc, 2, f"expected exit 2 for --used-pct {bad}")

    def test_cli_zero_used_pct_without_usd_per_pct_exits_0_uncalibrated(self):
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            _write_ir(out_dir, [_make_session("s1", "2026-12-07T12:00:00Z")])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    "quota",
                    "--out-dir", str(out_dir),
                    "--reset-anchor", "2026-12-05T18:00:00Z",
                    "--used-pct", "0",
                    "--as-of", "2026-12-08T12:00:00Z",
                    "--json",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "UNCALIBRATED")

    def test_dashboard_quota_card_is_opt_in_only(self):
        s1 = _make_session("s1", "2026-12-07T12:00:00Z", visible_output=1_000_000, reasoning_output=0)
        ir = build_observatory_ir(
            sessions=[s1], commits=[], episodes=[], repo_map={}, harvest_stats={},
            discover_repos=False, compute_survival=False,
        )
        default_html = render_observatory_html(ir)
        self.assertNotIn('id="quota-runway"', default_html)

        q = quota.calibrate_quota(
            [s1.to_dict()],
            reset_anchor="2026-12-05T18:00:00Z",
            used_pct=25.0,
            as_of="2026-12-08T12:00:00Z",
        )
        ir["quota"] = q
        with_quota_html = render_observatory_html(ir)
        self.assertIn('id="quota-runway"', with_quota_html)
        self.assertIn("Subscription Quota", with_quota_html)
        self.assertIn("75.0%", with_quota_html)

    def test_cli_build_quota_file_opt_in(self):
        s1 = _make_session("s1", "2026-12-07T12:00:00Z", visible_output=1_000_000, reasoning_output=0)
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENBLAME_")}
            env.update({"HOME": td, "USERPROFILE": td, "TOKENBLAME_TZ": "UTC"})
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(cli, "harvest_all", return_value=([s1], {"files_scanned": 1})), \
                    mock.patch.object(cli, "load_git_worklog", return_value=([], {})), \
                    mock.patch.object(cli, "load_episodes", return_value=[]):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc_def = cli.main(["build", "--out-dir", str(out_dir)])
                self.assertEqual(rc_def, 0)
                self.assertNotIn('id="quota-runway"', (out_dir / "observatory.html").read_text(encoding="utf-8"))

                qfile = out_dir / "quota_calibration.json"
                qfile.write_text(json.dumps({
                    "reset_anchor": "2026-12-05T18:00:00Z",
                    "usd_per_1pct": 2.0,
                    "plan": "Pro Plan",
                }), encoding="utf-8")
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc_opt = cli.main(["build", "--out-dir", str(out_dir), "--quota-file", str(qfile)])
                self.assertEqual(rc_opt, 0)
                html_opt = (out_dir / "observatory.html").read_text(encoding="utf-8")
                self.assertIn('id="quota-runway"', html_opt)
                self.assertIn("Pro Plan", html_opt)


class TestQuotaPublicHygieneAndPortability(unittest.TestCase):
    def test_public_hygiene_new_files_and_docs(self):
        import owner_scan

        targets = [
            ROOT / "tokenblame" / "quota.py",
            ROOT / "docs" / "quota-calibration.md",
            ROOT / "tests" / "test_quota.py",
        ]
        private_aliases = ("claude-fable-", "gemini-4-", "gpt-daybreak", "gpt-5.6-sol", "gpt-6")
        for p in targets:
            self.assertTrue(p.is_file(), f"missing deliverable: {p}")
            text = p.read_text(encoding="utf-8")
            rx = owner_scan.TEST_BANNED if p.parent.name == "tests" else owner_scan.SHIPPED_BANNED
            for n, line in enumerate(text.splitlines(), 1):
                if p.name == "test_quota.py" and "private_aliases" in line:
                    continue
                self.assertIsNone(rx.search(line), f"{p.name}:{n} matched owner_scan banned pattern")
                for alias in private_aliases:
                    self.assertNotIn(alias, line, f"{p.name}:{n} contains private/unreleased alias {alias!r}")

    def test_quota_module_imports_without_posix_modules(self):
        code = (
            "import importlib, sys\n"
            "for n in ('fcntl', 'termios', 'resource', 'grp', 'pwd'):\n"
            "    sys.modules[n] = None\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "importlib.import_module('tokenblame.quota')\n"
        )
        res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertEqual(res.returncode, 0, res.stderr)


class TestQuotaReviewRound1(unittest.TestCase):
    def test_shareable_redacts_quota_plan_provider_and_path_model(self):
        s1 = _make_session(
            "s-priv-1",
            "2026-12-07T12:00:00Z",
            provider="private-corp",
            model="/Users/alice/weights/custom.gguf",
        )
        s1.cwd = "/home/alice/secret-repo"
        ir = build_observatory_ir(
            sessions=[s1], commits=[], episodes=[], repo_map={}, harvest_stats={},
            discover_repos=False, compute_survival=False,
        )
        ir["quota"] = quota.calibrate_quota(
            [s1.to_dict()],
            reset_anchor="2026-12-05T18:00:00Z",
            usd_per_pct=2.0,
            as_of="2026-12-08T12:00:00Z",
            provider="private-corp",
            plan="Acme Internal Plan",
            model="/Users/alice/weights/custom.gguf",
        )
        s_ir = build_shareable_ir(ir, salt="quota-redaction-salt")
        s_json = json.dumps(s_ir)
        s_html = render_observatory_html(s_ir)
        for leak in ("Acme Internal Plan", "Acme", "private-corp", "/Users/alice", "alice", "custom.gguf", "secret-repo"):
            self.assertNotIn(leak, s_json, f"{leak!r} leaked into shareable-ir.json")
            self.assertNotIn(leak, s_html, f"{leak!r} leaked into shareable HTML")
        self.assertIsNone(s_ir["quota"]["plan"])
        self.assertEqual(s_ir["quota"]["filters"]["provider"], "custom")
        self.assertTrue(str(s_ir["quota"]["filters"]["model"]).startswith("local-model-"))
        self.assertEqual(s_ir["quota"]["filters"]["model"], s_ir["models"][0]["model"])

        # Generic public plan, known public provider, and plain public model ID remain readable
        s_pub = _make_session("s-pub-1", "2026-12-07T12:00:00Z", provider="claude", model="claude-opus-4-6")
        ir_pub = build_observatory_ir(
            sessions=[s_pub], commits=[], episodes=[], repo_map={}, harvest_stats={},
            discover_repos=False, compute_survival=False,
        )
        ir_pub["quota"] = quota.calibrate_quota(
            [s_pub.to_dict()],
            reset_anchor="2026-12-05T18:00:00Z",
            usd_per_pct=2.0,
            as_of="2026-12-08T12:00:00Z",
            provider="claude",
            plan="Pro Plan",
            model="claude-opus-4-6",
        )
        s_ir_pub = build_shareable_ir(ir_pub, salt="quota-redaction-salt")
        self.assertEqual(s_ir_pub["quota"]["plan"], "Pro Plan")
        self.assertEqual(s_ir_pub["quota"]["filters"]["provider"], "claude")
        self.assertEqual(s_ir_pub["quota"]["filters"]["model"], "claude-opus-4-6")

    def test_boolean_inputs_raise_value_error(self):
        base_row = _make_session("s1", "2026-12-07T12:00:00Z").to_dict()
        for kw in (
            {"used_pct": True},
            {"used_pct": False},
            {"usd_per_pct": True},
            {"usd_per_pct": False},
            {"as_of": True},
            {"reset_anchor": True},  # type: ignore[dict-item]
            {"next_reset": True},  # type: ignore[dict-item]
        ):
            params: dict = {
                "reset_anchor": "2026-12-05T18:00:00Z",
                "as_of": "2026-12-08T12:00:00Z",
                **kw,
            }
            with self.subTest(kw=kw):
                with self.assertRaises(ValueError):
                    quota.calibrate_quota([base_row], **params)

        bad_ep = {**base_row, "epoch_sec": True}
        with self.assertRaises(ValueError):
            quota.calibrate_quota([bad_ep], reset_anchor="2026-12-05T18:00:00Z", usd_per_pct=2.0, as_of="2026-12-08T12:00:00Z")

        bad_ts = {**base_row, "epoch_sec": None, "timestamp": True}
        with self.assertRaises(ValueError):
            quota.calibrate_quota([bad_ts], reset_anchor="2026-12-05T18:00:00Z", usd_per_pct=2.0, as_of="2026-12-08T12:00:00Z")

        bad_cost = {**base_row, "api_equiv_cost_usd": True}
        with self.assertRaises(ValueError):
            quota.calibrate_quota([bad_cost], reset_anchor="2026-12-05T18:00:00Z", usd_per_pct=2.0, as_of="2026-12-08T12:00:00Z")

        # Stored quota_calibration.json with boolean usd_per_1pct must also fail closed (exit 2)
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            _write_ir(out_dir, [_make_session("s1", "2026-12-07T12:00:00Z")])
            qfile = out_dir / "quota_calibration.json"
            qfile.write_text(json.dumps({
                "reset_anchor": "2026-12-05T18:00:00Z",
                "usd_per_1pct": True,
            }), encoding="utf-8")
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main(["quota", "--out-dir", str(out_dir), "--as-of", "2026-12-08T12:00:00Z"])
            self.assertEqual(rc, 2)

    def test_inverted_or_future_window_bounds_raise_value_error(self):
        # next_reset < reset_anchor
        with self.assertRaises(ValueError):
            quota.calibrate_quota(
                [],
                reset_anchor="2026-12-10T00:00:00Z",
                next_reset="2026-12-09T00:00:00Z",
                usd_per_pct=2.0,
                as_of="2026-12-11T00:00:00Z",
            )
        # next_reset == reset_anchor
        with self.assertRaises(ValueError):
            quota.calibrate_quota(
                [],
                reset_anchor="2026-12-10T00:00:00Z",
                next_reset="2026-12-10T00:00:00Z",
                usd_per_pct=2.0,
                as_of="2026-12-11T00:00:00Z",
            )
        # explicit ISO reset_anchor > as_of
        with self.assertRaises(ValueError):
            quota.calibrate_quota(
                [],
                reset_anchor="2026-12-10T00:00:00Z",
                usd_per_pct=2.0,
                as_of="2026-12-08T00:00:00Z",
            )
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            _write_ir(out_dir, [])
            err = io.StringIO()
            with redirect_stderr(err):
                rc = cli.main([
                    "quota",
                    "--out-dir", str(out_dir),
                    "--reset-anchor", "2026-12-10T00:00:00Z",
                    "--next-reset", "2026-12-09T00:00:00Z",
                    "--usd-per-pct", "2.0",
                    "--as-of", "2026-12-11T00:00:00Z",
                ])
            self.assertEqual(rc, 2)

    def test_quota_html_escapes_projected_exhaustion_at_once(self):
        s1 = _make_session("s1", "2026-12-07T12:00:00Z")
        ir = build_observatory_ir(
            sessions=[s1], commits=[], episodes=[], repo_map={}, harvest_stats={},
            discover_repos=False, compute_survival=False,
        )
        xss_proj = '<script>alert("xss")</script>'
        for rh in (12.5, None):
            html_out = render_observatory_html(ir, quota={
                "status": "CALIBRATED",
                "runway_status": "EXHAUSTS_BEFORE_RESET",
                "plan": "<b>Plan</b>",
                "window_start": "2026-12-05T18:00:00Z",
                "next_reset": "2026-12-12T18:00:00Z",
                "window_sessions": 1,
                "window_api_equiv_usd": 25.0,
                "used_pct": 25.0,
                "remaining_pct": 75.0,
                "estimated_100pct_usd": 100.0,
                "remaining_api_equiv_usd": 75.0,
                "burn_rate_24h_usd_per_hour": 1.5,
                "runway_hours": rh,
                "projected_exhaustion_at": xss_proj,
                "window_buckets": {"uncached_input": 1, "cache_write": 2, "cache_read": 3, "generated_output": 4},
                "lower_bound_note": "note <tag>",
            })
            self.assertNotIn(xss_proj, html_out)
            self.assertNotIn("<b>Plan</b>", html_out)
            self.assertNotIn("note <tag>", html_out)
            self.assertIn('&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;', html_out)
            self.assertNotIn('&amp;lt;script&amp;gt;', html_out, "projected_exhaustion_at must not be double-escaped")

    def test_dst_spring_forward_wall_clock_and_real_elapsed_hours(self):
        try:
            ny = zoneinfo.ZoneInfo("America/New_York")
        except zoneinfo.ZoneInfoNotFoundError:
            self.skipTest("IANA tzdata not available on this host")

        # US Spring Forward 2026-03-08 02:00 EST (-05:00) -> 03:00 EDT (-04:00).
        # Sat 2026-03-07 18:00 EST (-05:00) -> Sat 2026-03-14 18:00 EDT (-04:00) is 167 real hours (not 168).
        # One session right at anchor spending $24.00 (960,000 output tokens on claude-opus-4-6 @ $25/1M)
        # gives 24h burn rate = $1.00/hr. With usd_per_pct=0.48 (100% = $48.00), remaining = $24.00 -> 24.0 real hours.
        # 24 real hours after 2026-03-07T18:00:00-05:00 across the skipped hour is 2026-03-08T19:00:00-04:00.
        s1 = _make_session(
            "s-dst",
            "2026-03-07T18:00:00-05:00",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=960_000, reasoning_output=0,
        )
        as_of_ny = dt.datetime(2026, 3, 7, 18, 0, tzinfo=ny)
        res = quota.calibrate_quota(
            [s1.to_dict()],
            reset_anchor="Sat 18:00",
            usd_per_pct=0.48,
            as_of=as_of_ny,
        )
        self.assertEqual(res["window_start"], "2026-03-07T18:00:00-05:00")
        self.assertEqual(res["next_reset"], "2026-03-14T18:00:00-04:00")
        self.assertAlmostEqual(res["hours_to_reset"], 167.0, places=2)
        self.assertAlmostEqual(res["runway_hours"], 24.0, places=2)
        self.assertEqual(res["projected_exhaustion_at"], "2026-03-08T19:00:00-04:00")

        # Also verify TOKENBLAME_TZ=America/New_York with a UTC ISO --as-of and offset-less weekday anchor
        with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "America/New_York"}):
            res_env = quota.calibrate_quota(
                [s1.to_dict()],
                reset_anchor="Sat 18:00",
                usd_per_pct=0.48,
                as_of="2026-03-10T16:00:00Z",  # Tue 12:00 EDT (-04:00) -> 102.0h until Sat 18:00 EDT
            )
        self.assertEqual(res_env["window_start"], "2026-03-07T18:00:00-05:00")
        self.assertEqual(res_env["next_reset"], "2026-03-14T18:00:00-04:00")
        self.assertAlmostEqual(res_env["hours_to_reset"], 102.0, places=2)


if __name__ == "__main__":
    unittest.main()
