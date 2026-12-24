"""The two workflows and their guards: each guard is seen to refuse. Everything is made up; nothing is downloaded."""
from __future__ import annotations

import ast
import io
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile

import release_check

ROOT = Path(__file__).resolve().parents[1]
FLOWS = {n: (ROOT / ".github" / "workflows" / n).read_text(encoding="utf-8") for n in ("ci.yml", "publish.yml")}


class Guards(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name) / "repo"
        for name, text in {"pyproject.toml": '[project]\nversion = "1.2.3"\n', "README.md": "# TokenBlame (`v1.2.3`)\n",
                           "tokenblame/__init__.py": '__version__ = "1.2.3"\n', "tokenblame/cli.py": "",
                           "tests/test_a.py": ""}.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_text(text, encoding="utf-8")
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.dist = self.root / "dist"
        self.wheel = {"tokenblame/__init__.py": "", "tokenblame/cli.py": "",
                      **{f"tokenblame-1.2.3.dist-info/{n}": "" for n in ("METADATA", "RECORD", "WHEEL", "licenses/LICENSE")}}
        self.sdist = {n: "" for n in ("PKG-INFO", "README.md", "pyproject.toml", "setup.cfg", "LICENSE",
                                      "tokenblame/__init__.py", "tokenblame/cli.py", "tests/test_a.py",
                                      "tokenblame.egg-info/SOURCES.txt")}

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=u", "-c", "user.email=u@example.org", "-c", "commit.gpgsign=false",
                        "-C", str(self.root), *args], check=True, capture_output=True)

    def commit(self) -> None:
        self.git("add", ".")
        self.git("commit", "-q", "--allow-empty", "-m", "c")

    def test_tag(self):
        self.assertEqual(release_check.tag_problems(self.root, "v1.2.3"), [])
        for wrong in ("1.2.3", "v1.2.4", "v1.2.3-rc1", ""):
            self.assertEqual(len(release_check.tag_problems(self.root, wrong)), 1, wrong)

    def test_a_commit_beside_main_is_refused(self):
        self.git("checkout", "-q", "-b", "side")
        self.commit()
        self.assertEqual(release_check.tag_problems(self.root, "v1.2.3"), ["this commit is not on origin/main"])

    def test_one_place_with_another_version_is_refused(self):
        for name in ("README.md", "tokenblame/__init__.py"):
            old = (self.root / name).read_text()
            for text in (old.replace("1.2.3", "1.2.2"), "nothing"):
                (self.root / name).write_text(text)
                self.assertEqual(len(release_check.tag_problems(self.root, "v1.2.3")), 1, (name, text))
            (self.root / name).write_text(old)

    def contents(self, wheel: dict = {}, sdist: dict = {}, link: str = "") -> list[str]:
        shutil.rmtree(self.dist, ignore_errors=True)
        self.dist.mkdir()
        with zipfile.ZipFile(self.dist / "tokenblame-1.2.3-py3-none-any.whl", "w") as z:
            for name, text in {**self.wheel, **wheel}.items():
                if text is not None:
                    z.writestr(name, text)
        with tarfile.open(self.dist / "tokenblame-1.2.3.tar.gz", "w:gz") as t:
            for name, text in {**self.sdist, **sdist}.items():
                if text is not None:
                    info = tarfile.TarInfo("tokenblame-1.2.3/" + name)
                    info.size = len(text)
                    t.addfile(info, io.BytesIO(text.encode()))
            if link:
                info = tarfile.TarInfo("tokenblame-1.2.3/" + link)
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/hosts"
                t.addfile(info)
        return release_check.contents_problems(self.root, self.dist)

    def test_contents(self):
        self.assertEqual(self.contents(), [])
        for name in ("out/REPORT.md", "tokenblame/session.jsonl", "tokenblame/observatory.sqlite", "notes.txt",
                     "tokenblame/not_tracked.py", "tokenblame/sub/cli.py", "tests/helper.py", ".env"):
            self.assertEqual(len(self.contents(sdist={name: "x"})), 1, name)
            self.assertEqual(len(self.contents(wheel={name: "x"})), 1, name)
        self.assertEqual(len(self.contents(wheel={"tests/test_a.py": ""})), 1)
        self.assertEqual(len(self.contents(link="NOTICE")), 1)
        self.assertEqual(len(self.contents(wheel={"tokenblame/cli.py": None})), 1)

    def test_a_third_or_missing_file_and_another_version_are_refused(self):
        self.contents()
        (self.dist / "extra.whl").write_bytes(b"")
        self.assertEqual(len(release_check.contents_problems(self.root, self.dist)), 1)
        self.contents()
        (self.root / "pyproject.toml").write_text('[project]\nversion = "1.2.4"\n')
        self.assertEqual(len(release_check.contents_problems(self.root, self.dist)), 2)

    def test_summary_line(self):
        for text, want in (("Ran 9 tests in 1s\n\nOK (skipped=2)\n", "0 of 9 tests failed, 2 skipped"),
                           ("Ran 9 tests in 1s\n\nFAILED (failures=1, errors=2)\n", "3 of 9 tests failed"),
                           ("test_a ... ok\n", "did not finish"), ("", "did not finish")):
            line = release_check.summary(text, "windows", "failure")
            self.assertIn(want, line)
            self.assertIn("smoke test: failure", line)


class Workflows(unittest.TestCase):
    def test_actions_are_pinned_to_full_hashes_with_the_version_beside(self):
        for name, text in FLOWS.items():
            uses = re.findall(r"uses:\s*(.+)", text)
            self.assertTrue(uses)
            for u in uses:
                if u != "./.github/workflows/ci.yml":
                    self.assertRegex(u, r"^[\w./-]+@[0-9a-f]{40}  # v\d+\.\d+\.\d+$", name)

    def test_read_only_and_a_time_limit_for_every_job(self):
        for name, text in FLOWS.items():
            self.assertRegex(text, r"(?m)^permissions:\n  contents: read\n", name)
            jobs = re.split(r"(?m)^  (?=[\w-]+:$)", text.split("\njobs:\n", 1)[1])[1:]
            for job in jobs:
                if "uses: ./" not in job:
                    self.assertRegex(job, r"(?m)^    timeout-minutes: \d+$", name)
        self.assertEqual(sum(t.count("id-token: write") for t in FLOWS.values()), 1)

    def test_only_a_release_uploads_and_only_after_the_checks(self):
        build, publish = FLOWS["publish.yml"].split("\n  pypi-publish:\n")
        self.assertIn("\n    if: github.event_name == 'release'\n    needs: [ci, build]\n", publish)
        self.assertNotIn("gh-action-pypi-publish", build)
        order = [build.index(s) for s in ("release_check.py version", "release_check.py tag", "python -m build\n",
                                          "release_check.py contents", "smoke_check.py", "sha256sum", "upload-artifact@")]
        self.assertEqual(order, sorted(order))
        self.assertLess(publish.index("sha256sum --check"), publish.index("gh-action-pypi-publish"))

    def test_unittest_in_ci_finds_every_test_that_pytest_finds(self):
        """CI has no pytest: a test function outside a TestCase, or a pytest fixture, would be left out in silence."""
        for f in sorted((ROOT / "tests").glob("*.py")):
            tree = ast.parse(f.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                         [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                self.assertNotIn("pytest", [n.split(".")[0] for n in names], f.name)
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    self.assertFalse(node.name.startswith("test"), f"{f.name}: {node.name}")
                if isinstance(node, ast.ClassDef) and any(getattr(n, "name", "").startswith("test") for n in node.body):
                    self.assertTrue(node.bases, f"{f.name}: {node.name} is no TestCase")
            self.assertFalse(re.fullmatch(r"\w+_test\.py", f.name), f.name)
        self.assertEqual(list((ROOT / "tests").glob("*/test*.py")), [])


if __name__ == "__main__":
    unittest.main()
