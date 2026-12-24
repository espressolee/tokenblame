"""Writer v3 reports hook state separately from exact transcript attribution."""
from __future__ import annotations

import datetime as dt
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_integrity import _claude_session, _commit_dict, _receipt  # noqa: E402

from tokenblame import cli  # noqa: E402
from tokenblame.hooks import run_doctor  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.redact import build_shareable_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402

REPO = "/Users/me/projects/vh-repo"
T0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()


def _ir(receipts):
    oid = "e" * 40
    s = _claude_session("s-1", T0, REPO)
    # writer v3 (#330): receipts grant EXACT only via the opt-in, pre-cutover legacy fallback
    return build_observatory_ir([s], [_commit_dict(oid, T0 + 300, REPO)], [], {REPO: ("Projects", "vh-repo")}, {},
                                provenance_records=receipts, discover_repos=False, compute_survival=False,
                                legacy_receipt_fallback=True, legacy_cutover_epoch=4_102_444_800.0)


def _hooked_home(td: str, installed: bool) -> Path:
    home = Path(td) / "home"
    (home / ".claude" / "projects").mkdir(parents=True)
    settings = {"hooks": {"PostToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": "tokenblame record-hook --provider claude"}]}]}} if installed else {}
    (home / ".claude" / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    return home


class TestDoctorExplainsVerifiedZero(unittest.TestCase):
    def test_no_receipts_and_no_hook_is_normal(self):
        with tempfile.TemporaryDirectory() as td:
            rep = run_doctor(home_dir=_hooked_home(td, installed=False), out_dir=Path(td) / "out")
        hint = rep["verified_zero"]
        self.assertEqual(rep["provenance_spool_records"], 0)
        self.assertEqual(hint["cause"], "NO_RECEIPTS_NO_HOOK")
        self.assertIsNone(hint["fix"])
        self.assertIn("EXACT_TRANSCRIPT_OID", hint["why"])

    def test_hook_installed_but_no_receipt_yet(self):
        with tempfile.TemporaryDirectory() as td:
            rep = run_doctor(home_dir=_hooked_home(td, installed=True), out_dir=Path(td) / "out")
        hint = rep["verified_zero"]
        self.assertEqual(hint["cause"], "HOOK_INSTALLED_NO_RECEIPT_YET")
        self.assertIsNone(hint["fix"])

    def test_receipts_present_means_no_hint(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            (out / "commit_provenance.jsonl").write_text(json.dumps({"commit_oid": "a" * 40}) + "\n", encoding="utf-8")
            rep = run_doctor(home_dir=_hooked_home(td, installed=True), out_dir=out)
        self.assertIsNone(rep["verified_zero"])

    def test_text_output_explains_primary_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            home = _hooked_home(td, installed=False)
            with redirect_stdout(io.StringIO()) as buf:
                cli.main(["doctor", "--home-dir", str(home), "--out-dir", str(Path(td) / "out")])
        out = buf.getvalue()
        self.assertIn("EXACT_TRANSCRIPT_OID", out)
        self.assertNotIn("VERIFIED is 0", out)
        self.assertNotIn("Fix: tokenblame init", out)


class TestHtmlBannerExplainsVerifiedZero(unittest.TestCase):
    def test_banner_when_no_receipts(self):
        ir = _ir([])
        self.assertEqual(ir["totals"]["causality_breakdown"]["provenance_receipts_count"], 0)
        for page in (render_observatory_html(ir), render_observatory_html(ir, view_mode="public"),
                     render_observatory_html(build_shareable_ir(ir, salt="s"))):
            self.assertIn('id="verified-zero"', page)
            self.assertIn("0 provenance receipts", page)
            self.assertTrue("EXACT_TRANSCRIPT_OID" in page and "primary exact proof" in page)
            self.assertTrue("<code>tokenblame init</code>" not in page)

    def test_no_banner_with_a_matched_receipt(self):
        oid = "e" * 40
        ir = _ir([_receipt(oid, "s-1", REPO, T0 + 300, oid_source="stdout_oid")])
        self.assertGreater(ir["totals"]["attribution_breakdown"]["VERIFIED_OUTCOME"]["sessions"], 0)
        self.assertNotIn('id="verified-zero"', render_observatory_html(ir))

    def test_receipts_that_matched_nothing_get_their_own_wording(self):
        ir = _ir([_receipt("f" * 40, "s-other", REPO, T0 + 300, oid_source="stdout_oid")])
        page = render_observatory_html(ir)
        self.assertIn('id="verified-zero"', page)
        self.assertIn("1 provenance receipt", page)
        self.assertTrue("hints" in page)
        self.assertNotIn("<code>tokenblame init</code>", page)

    def test_ir_without_the_counter_shows_no_banner(self):
        ir = _ir([])
        ir["totals"]["causality_breakdown"].pop("provenance_receipts_count")
        self.assertNotIn('id="verified-zero"', render_observatory_html(ir))


if __name__ == "__main__":
    unittest.main()
