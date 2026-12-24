"""TB-3: the first screen, one version everywhere, and two repairs from TB-2. Everything is made up."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tomllib
import unittest
from unittest import mock

from test_tb1_incremental import World, _iso
from tokenblame import cli, harvesters, log_format

ROOT = Path(__file__).resolve().parents[1]


class FirstScreen(unittest.TestCase):
    """`tokenblame` without a command."""

    def setUp(self):
        import time
        self.w = World(self)
        self.w.now = time.time() - 3600

    def session(self, sid: str, out: int, model: str = "claude-opus-5-5", days_ago: float = 0) -> None:
        row = {"sessionId": sid, "cwd": str(self.w.repos[0]), "requestId": f"r{sid}{model}",
               "timestamp": _iso(self.w.now - 86400 * days_ago),
               "message": {"model": model, "usage": {"input_tokens": 1000, "output_tokens": out,
                                                     "cache_read_input_tokens": 5000}}}
        with open(self.w.claude / f"{sid}.jsonl", "a") as f:
            f.write(json.dumps(row) + "\n")

    def screen(self) -> str:
        said = io.StringIO()
        with mock.patch.object(cli, "DEFAULT_OUT_DIR", self.w.out), contextlib.redirect_stdout(said):
            real = cli.build_command
            with mock.patch.object(cli, "build_command", lambda *a, **k: real(None, None, self.w.out)):
                self.assertEqual(cli.main([]), 0)
        text = said.getvalue()
        self.assertTrue(text.isascii(), text)
        self.assertNotIn("\x1b", text)
        self.assertLessEqual(len(text.splitlines()), 11, text)
        return text

    def test_numbers_come_from_the_summary(self):
        for i in range(5):
            self.session(f"s{i}", 200_000 + i)
        self.session("s0", 10, model="claude-haiku-4-5")  # a second model is not a second session
        self.session("old", 900_000, days_ago=9)
        text = self.screen()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main(["summary", "--days", "7", "--json", "--out-dir", str(self.w.out)])
        s = json.loads(out.getvalue())
        t = s["totals"]
        self.assertIn(f"TokenBlame (last 7 days): 5 sessions, {t['commits']} commits, "
                      f"${t['api_equiv_cost_usd']:,.2f} estimated at API rates", text)
        self.assertIn(f"{t['generated_output']:,} output | {t['fresh_input']:,} fresh input | "
                      f"{t['cached_read']:,} cache read", text)
        burns = s["top_high_burn_no_commit"]
        self.assertGreater(len(burns), 3)
        for n, b in enumerate(burns[:3], 1):
            (line,) = [ln for ln in text.splitlines() if ln.startswith(f"{n}. ")]
            self.assertIn(f"{b['generated_output']:,} output", line)
            self.assertIn(f"${b['cost_usd']:,.2f}", line)
        self.assertNotIn("\n4. ", text)
        self.assertNotIn("900,000", text)

    def test_no_sessions(self):
        text = self.screen()
        self.assertIn("no agent sessions", text)
        self.assertIn("tokenblame doctor", text)
        self.assertNotIn("$", text)
        self.assertNotIn("without a linked commit", text)

    def test_no_commits_and_no_large_session(self):
        self.session("s", 5)
        for repo in self.w.repos:
            (repo / ".git").rename(repo / "gone")
        text = self.screen()
        self.assertIn("1 session, 0 commits, ", text)
        self.assertIn("No high-use session without a linked commit.", text)

    def test_unpriced_models_are_said_and_never_zero_dollars(self):
        self.session("a", 200_000, model="made-up-model-1")
        text = self.screen()
        self.assertIn("1 session, ", text)
        self.assertIn("cost not known", text)
        self.assertNotIn("$", text)
        self.session("b", 200_000)
        text = self.screen()
        self.assertIn("1 of 2 sessions has no price, or only in part, and is not fully in the cost", text)
        self.assertIn("no price", [ln for ln in text.splitlines() if "made-up-model-1" in ln][0])
        self.session("b", 10, model="made-up-model-1")  # the priced session gets a part without a price
        self.assertIn("2 of 2 sessions have no price, or only in part, and are not fully in the cost", self.screen())

    def test_a_changed_log_format_is_still_named(self):
        self.session("a", 200_000)
        path = self.w.claude / "a.jsonl"
        path.write_text(path.read_text().replace('"output_tokens"', '"tokens_out"'))
        self.assertIn("WARNING", self.screen())


class OneVersion(unittest.TestCase):
    def test_every_place_names_the_version_of_pyproject(self):
        want = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        text = {n: (ROOT / n).read_text(encoding="utf-8")
                for n in ("README.md", "tokenblame/__init__.py", "docs/demo/shareable-observatory.html", "Dockerfile")}
        cli_says = subprocess.run([sys.executable, "-B", "-m", "tokenblame.cli", "--version"], cwd=ROOT, check=True,
                                  capture_output=True, text=True).stdout
        found = {
            "package": re.findall(r'__version__ = "([^"]+)"', text["tokenblame/__init__.py"]),
            "README": re.findall(r"TokenBlame\W{1,6}`v([^`]+)`", text["README.md"]),
            "demo": re.findall(r"TokenBlame v(\d[\w.]*)", text["docs/demo/shareable-observatory.html"]),
            "Dockerfile": re.findall(r'image\.version="([^"]+)"', text["Dockerfile"]),
            "--version": re.findall(r"(\d+\.\S+)", cli_says),
        }
        self.assertEqual(len(found["README"]), 2, found)
        for place, versions in found.items():
            self.assertTrue(versions, place)
            self.assertEqual(set(versions), {want}, place)


class RepairsFromTb2(unittest.TestCase):
    def test_a_home_reached_through_a_link_counts_once(self):
        w = World(self)
        for i in range(3):
            (w.claude / f"s{i}.jsonl").write_text(w.claude_lines(f"s{i}", w.repos[0]))
        link = w.home.parent / "link"
        link.symlink_to(w.home)
        cache = w.out / "c.sqlite"

        def run(home: Path) -> list[tuple]:
            recs, _ = harvesters.harvest_all(cache, use_default_roots=False, claude_root=home / ".claude" / "projects")
            return sorted((r.session_id, r.buckets.generated_output) for r in recs)

        first = run(w.home)
        self.assertEqual(len(first), 3)
        self.assertEqual(run(link), first)
        self.assertEqual(run(w.home), first)
        # A session that grew is counted at its new size, and a deleted one is kept once.
        with open(w.claude / "s1.jsonl", "a") as f:
            f.write(w.claude_lines("s1", w.repos[0]))
        grown = run(link)
        self.assertEqual([s for s, _ in grown], ["s0", "s1", "s2"])
        self.assertGreater(grown[1][1], first[1][1])
        for i in range(3):
            os.unlink(w.claude / f"s{i}.jsonl")
        self.assertEqual(run(w.home), grown)
        self.assertEqual(run(link), grown)

    def test_the_note_on_cost_state_says_that_the_requests_hold_less(self):
        src = " ".join((ROOT / "tokenblame" / "log_format.py").read_text(encoding="utf-8").replace("#", " ").split())
        self.assertIn("cost-state", log_format.CLAUDE_TYPES)
        self.assertNotIn("Those with token counts repeat what we already count", src)
        self.assertRegex(src, r"except `cost-state`.{0,120}4\.5 % less than it says")

    def test_docs_call_the_claude_cost_a_lower_bound(self):
        doc = (ROOT / "docs" / "advanced.md").read_text(encoding="utf-8")
        part = doc.split("## Claude cost is a lower bound")[1].split("\n## ")[0]
        for words in ("as a lower bound", "400", "4.5 %", "not in the logs"):
            self.assertIn(words, part)


if __name__ == "__main__":
    unittest.main()
