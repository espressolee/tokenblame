"""P1 docs: README keeps only the core settings and links docs/advanced.md for the rest; the synthetic
shareable demo is reproducible, small, and carries no real path or model name."""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib.util
import io
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
CORE = {"TOKENBLAME_DIR", "TOKENBLAME_TZ", "TOKENBLAME_OPEN_COMMAND", "TOKENBLAME_SCAN_ROOTS"}


def _table_vars(md: str) -> set[str]:
    return set(re.findall(r"^\|\s*`(TOKENBLAME_[A-Z_]+)`\s*\|", md, re.M))


def _source_vars() -> set[str]:
    found: set[str] = set()
    for p in (ROOT / "tokenblame").glob("*.py"):
        found |= set(re.findall(r"TOKENBLAME_[A-Z_]+", p.read_text(encoding="utf-8")))
    return found


class TestReadmeSettingsSplit(unittest.TestCase):
    def setUp(self):
        self.readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.advanced = (ROOT / "docs" / "advanced.md").read_text(encoding="utf-8")

    def test_readme_table_has_only_core_settings(self):
        self.assertEqual(_table_vars(self.readme), CORE)

    def test_readme_links_the_advanced_page(self):
        self.assertIn("](https://github.com/espressolee/tokenblame/blob/main/docs/advanced.md)", self.readme)

    def test_every_setting_the_code_reads_is_documented_once(self):
        src = _source_vars()
        adv = _table_vars(self.advanced)
        self.assertEqual(src - CORE - adv, set(), "settings read by the code but not documented")
        self.assertEqual(adv & CORE, set(), "core settings belong in the README table only")
        self.assertEqual(adv - src, set(), "documented settings the code never reads")


class TestSyntheticDemo(unittest.TestCase):
    DEMO = ROOT / "docs" / "demo" / "shareable-observatory.html"

    def _builder(self):
        spec = importlib.util.spec_from_file_location("make_demo", ROOT / "docs" / "demo" / "make_demo.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_committed_demo_is_small_and_redacted(self):
        data = self.DEMO.read_bytes()
        self.assertLess(len(data), 500_000)
        html = data.decode("utf-8")
        from tokenblame.schema import MODEL_RATE_CARD_PER_1M
        for real in MODEL_RATE_CARD_PER_1M:
            self.assertNotIn(real, html)
        for leak in ("/home/", "/Users/", "/tmp/", "/var/folders", "demo-service", "demo-web", "demo-cli",
                     "dev@example.com", "claude-", "gpt-", "gemini-"):
            self.assertNotIn(leak, html)
        self.assertIn("shareable", html)
        self.assertRegex(html, r"<code>demo-[a-z]+-model</code>")

    def test_demo_regenerates_byte_identical(self):
        mod = self._builder()
        with tempfile.TemporaryDirectory() as td:
            mod.main(["make_demo.py", td])
            fresh = (Path(td) / mod.OUT_NAME).read_bytes()
        self.assertEqual(fresh, self.DEMO.read_bytes(),
                         "docs/demo is stale: run `python docs/demo/make_demo.py` and commit the result")

    def test_the_sample_in_the_readme_is_what_the_program_prints(self):
        """The first screen of plain `tokenblame` for the sessions of the demo, on the day the demo is made for."""
        from tokenblame import cli, store
        mod = self._builder()
        join, printed = mod.build_observatory_ir, io.StringIO()

        class Clock(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return mod.AS_OF.astimezone(tz)

        def join_and_print(sessions, commits, *args, **kwargs):
            ir = join(sessions, commits, *args, **kwargs)
            with tempfile.TemporaryDirectory() as td:
                out = Path(td)
                store.write_observatory_store(out / "observatory.sqlite", ir, sessions, commits, [])
                with mock.patch.object(dt, "datetime", Clock), contextlib.redirect_stdout(printed):
                    cli.summary_command(out, out, out, days=7, first_screen=True)
            return ir

        with mock.patch.object(mod, "build_observatory_ir", join_and_print):
            mod.build_demo_html()
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        sample = re.search(r"made-up data:\n\n```text\n(.*?)```", readme, re.S)
        self.assertIsNotNone(sample)
        self.assertEqual(sample[1], printed.getvalue())

    def test_demo_ignores_ambient_git_config_and_env(self):
        """CI run 48712319128: a user-level `diff.algorithm=histogram` changed the sampled-line count
        (1441 vs 1439) because survival's git children read $HOME/.gitconfig. The demo must not."""
        mod = self._builder()
        keys = ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "TOKENBLAME_TZ")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            outputs = []
            for body in ("", "[diff]\n\talgorithm = histogram\n[core]\n\tautocrlf = input\n"):
                with tempfile.TemporaryDirectory() as home:
                    (Path(home) / ".gitconfig").write_text(body, encoding="utf-8")
                    os.environ["HOME"] = os.environ["USERPROFILE"] = home
                    os.environ["XDG_CONFIG_HOME"] = str(Path(home) / "xdg")
                    os.environ["TOKENBLAME_TZ"] = "America/Los_Angeles"
                    outputs.append(mod.build_demo_html())
                    self.assertEqual(os.environ["TOKENBLAME_TZ"], "America/Los_Angeles",
                                     "build_demo_html must not leave its fixed timezone in the environment")
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertEqual(outputs[0], outputs[1], "demo output depends on the ambient git config")

    def test_readme_links_the_demo(self):
        self.assertIn("docs/demo/shareable-observatory.html", (ROOT / "README.md").read_text(encoding="utf-8"))


class TestWindowsExperimentalSupport(unittest.TestCase):
    def test_ci_workflow_marks_only_windows_continue_on_error(self):
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        m_os = re.search(r"^\s*os:\s*\[([^\]]+)\]", ci, re.M)
        self.assertIsNotNone(m_os, "CI matrix os list missing")
        os_legs = [item.strip().strip("'\"") for item in m_os.group(1).split(",")]
        self.assertEqual(os_legs, ["ubuntu-latest", "macos-latest", "windows-latest"])
        self.assertIsNone(
            re.search(r"^ {4}continue-on-error:", ci, re.M),
            "job-level continue-on-error marks GitHub check-runs failure; use step-level continue-on-error",
        )
        coe = re.findall(r"^ {8}continue-on-error:\s*(.+?)\s*$", ci, re.M)
        self.assertEqual(
            coe,
            ["${{ runner.os == 'Windows' }}", "${{ runner.os == 'Windows' }}"],
            "step-level continue-on-error must apply solely to Windows test/smoke steps while Linux/macOS block",
        )
        self.assertNotIn("os.fchmod", ci)
        self.assertRegex(ci, r"(?i)#.*windows.*experimental")

    def test_readme_documents_macos_linux_primary_and_windows_experimental(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertRegex(readme, r"(?is)macOS\s+and\s+Linux\s+are\s+(?:the\s+)?primary\s+supported\s+platforms")
        self.assertRegex(readme, r"(?is)Windows\s+support\s+is\s+(?:currently\s+)?experimental")


if __name__ == "__main__":
    unittest.main()
