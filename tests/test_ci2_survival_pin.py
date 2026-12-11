"""Survival numbers must not depend on the user's git config (owner decision 2026-12-11)."""
from __future__ import annotations

import os
import random
import subprocess
import tempfile
import unittest
from pathlib import Path

from tokenblame import gitenv, survival

_VOCAB = ["{", "}", "return x;", "int a = 1;", "int b = 2;", "x++;", "", "if (x) {", "else {", "foo();", "bar();"]


def _versions() -> tuple[str, str]:
    """Seed 3 is a file pair on which `diff.algorithm=histogram` counts 12 added lines and myers counts 7
    (found by a randomized search; deterministic for random.Random)."""
    rng = random.Random(3)
    a = [rng.choice(_VOCAB) for _ in range(30)]
    b = list(a)
    for _ in range(8):
        i = rng.randrange(len(b))
        op = rng.random()
        if op < 0.4:
            b.insert(i, rng.choice(_VOCAB))
        elif op < 0.7 and len(b) > 5:
            del b[i]
        else:
            b[i] = rng.choice(_VOCAB)
    return "\n".join(a) + "\n", "\n".join(b) + "\n"


def _gitconfig_value(s: str) -> str:
    """`s` as a double-quoted git-config value (backslash and quote escaped)."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _git(repo: Path, env: dict, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True).stdout


class SurvivalIgnoresUserDiffConfig(unittest.TestCase):
    def _measure(self, repo: Path, oid: str, gitconfig: str) -> dict:
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".gitconfig").write_text(gitconfig, encoding="utf-8")
            saved = {k: os.environ.get(k) for k in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME")}
            os.environ["HOME"] = os.environ["USERPROFILE"] = home
            os.environ["XDG_CONFIG_HOME"] = str(Path(home) / "xdg")
            try:
                res = survival.measure_30d_line_survival(str(repo), [oid])
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
        return res

    def test_numbers_identical_under_histogram_and_empty_gitconfig(self):
        a, b = _versions()
        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env["HOME"] = env["USERPROFILE"] = td  # empty global config for fixture creation
            env["GIT_CONFIG_NOSYSTEM"] = "1"  # Git for Windows' system config (autocrlf, ...) stays out of the fixture
            repo = Path(td) / "r"
            repo.mkdir()
            _git(repo, env, "init", "-q")
            _git(repo, env, "config", "user.email", "t@example.com")
            _git(repo, env, "config", "user.name", "t")
            # Windows: Git for Windows ships a system-level core.autocrlf=true, and text-mode write_text
            # would turn "\n" into "\r\n". Pin both so the fixture is byte-identical on every OS.
            _git(repo, env, "config", "core.autocrlf", "false")
            (repo / "f.c").write_bytes(a.encode("utf-8"))
            _git(repo, env, "add", ".")
            _git(repo, env, "commit", "-qm", "one")
            (repo / "f.c").write_bytes(b.encode("utf-8"))
            _git(repo, env, "add", ".")
            _git(repo, env, "commit", "-qm", "two")
            oid = _git(repo, env, "rev-parse", "HEAD").strip()

            # A backslash in the directory name (one directory on POSIX, two on Windows) keeps the config
            # escaping below exercised on every OS: an unescaped `C:\Users\...` value is a "bad config line"
            # for git, which then fails every command (Windows CI, 2026-12-11).
            ignore = Path(td) / "cfg\\Users" / "ignore-revs"
            ignore.parent.mkdir(parents=True)
            ignore.write_text(oid + "\n", encoding="utf-8")  # would reattribute every added line away from `oid`
            empty = self._measure(repo, oid, "")
            hist = self._measure(repo, oid, "[diff]\n\talgorithm = histogram\n\tindentHeuristic = false\n"
                                            f"[blame]\n\tignoreRevsFile = {_gitconfig_value(str(ignore))}\n")
            keys = ("added_lines", "surviving_lines", "unobserved_lines", "per_oid")
            self.assertEqual({k: empty[k] for k in keys}, {k: hist[k] for k in keys})
            self.assertGreater(empty["added_lines"], 0)

    def test_pinned_algorithm_is_recorded(self):
        self.assertEqual(gitenv.DIFF_ALGORITHM, "myers")
        cmd = gitenv.pin_diff_config(["git", "--no-optional-locks", "-C", "x", "blame"])
        self.assertEqual(cmd[0], "git")
        self.assertIn("diff.algorithm=myers", cmd)
        self.assertEqual(cmd[-4:], ["--no-optional-locks", "-C", "x", "blame"])
        self.assertEqual(gitenv.pin_diff_config(["echo", "x"]), ["echo", "x"])


if __name__ == "__main__":
    unittest.main()
