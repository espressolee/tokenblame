"""P2: a warm build spends its time on work, not on pretty-printing the IR or on probing repos one by one."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

from tokenblame import cli, joiner


def _git(repo: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_AUTHOR_NAME="d", GIT_AUTHOR_EMAIL="d@example.com", GIT_COMMITTER_NAME="d",
               GIT_COMMITTER_EMAIL="d@example.com")
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _repos(td: str, n: int) -> list[str]:
    out = []
    for i in range(n):
        repo = Path(td) / f"r{i}"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "commit.gpgsign", "false")
        (repo / "a.py").write_text(f"x = {i}\n")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", f"c{i}")
        out.append(str(repo.resolve()))
    return out


class TestCompactIr(unittest.TestCase):
    def test_ir_files_are_compact_json(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            with mock.patch.object(cli, "harvest_all", return_value=([], {})), \
                    mock.patch.object(cli, "build_observatory_ir",
                                      side_effect=lambda **kw: joiner.build_observatory_ir(
                                          **{**kw, "discover_repos": False, "compute_survival": False})):
                cli.build_command(None, None, out, None, None, shareable=True)
            for name in ("observatory-ir.json", "shareable-ir.json"):
                text = (out / name).read_text(encoding="utf-8")
                self.assertNotIn("\n", text.strip(), name)
                self.assertNotIn(", ", text[:2000], name)
                self.assertIsInstance(json.loads(text)["totals"], dict)
            # the readers still load it
            with mock.patch.object(cli, "query_summary_from_store", return_value=None):
                with mock.patch("sys.stdout"):
                    payload = cli.summary_command(out, out, out, days=None, as_json=True)
            self.assertIn("totals", payload)


class TestParallelRepoProbe(unittest.TestCase):
    def test_probe_keys_equal_the_sequential_cache_keys(self):
        with tempfile.TemporaryDirectory() as td:
            roots = _repos(td, 3)
            probes = joiner._probe_repos(roots + [str(Path(td) / "missing")])
            for r in roots:
                head = _git(Path(r), "rev-parse", "HEAD")
                wt = joiner._worktree_heads(r)
                self.assertEqual(probes[r], (joiner._repo_cache_key(r, head, wt), wt))
                self.assertEqual(wt, [head])
            self.assertIsNone(probes[str(Path(td) / "missing")])

    def test_fetch_with_a_probe_runs_no_probe_commands(self):
        with tempfile.TemporaryDirectory() as td:
            root = _repos(td, 1)[0]
            probe = joiner._probe_repos([root])[root]
            seen = []
            real = joiner._git_run

            def spy(cmd, **kw):
                seen.append(next(c for c in cmd[1:] if not c.startswith("-") and c != root))
                return real(cmd, **kw)

            with mock.patch.object(joiner, "_git_run", side_effect=spy):
                with_probe = joiner._fetch_repo_commits_cached(root, "Projects", "r0", None, probe=probe)
            self.assertNotIn("rev-parse", seen)
            self.assertNotIn("worktree", seen)
            self.assertNotIn("for-each-ref", seen)
            self.assertEqual(len(with_probe), 1)
            self.assertEqual(with_probe, joiner._fetch_repo_commits_cached(root, "Projects", "r0", None))

    def test_probe_runs_repos_concurrently(self):
        def slow(root):
            time.sleep(0.2)
            return f"key-{root}"

        roots = [f"/nonexistent/r{i}" for i in range(8)]
        with mock.patch.object(joiner, "_probe_one_repo", side_effect=slow):
            t = time.perf_counter()
            probes = joiner._probe_repos(roots)
            elapsed = time.perf_counter() - t
        self.assertEqual(probes, {r: f"key-{r}" for r in roots})
        self.assertLess(elapsed, 1.0, "8 x 0.2 s probes ran one after another")

    def test_build_uses_one_probe_per_repo(self):
        with tempfile.TemporaryDirectory() as td:
            roots = _repos(td, 3)
            calls = []
            # rc5 review r3: the build probes through `_probe_one_repo_status` (probe + failed/empty state)
            real = joiner._probe_one_repo_status
            env = {k: v for k, v in os.environ.items()
                   if k not in {"TOKENBLAME_SCAN_ROOTS", "TOKENBLAME_AUTHOR_ALLOW"}}
            # discovery must not see the real home's repos (Path.home() reads USERPROFILE on Windows)
            env["HOME"] = env["USERPROFILE"] = str(Path(td) / "empty-home")
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(joiner, "_probe_one_repo_status",
                                      side_effect=lambda r: calls.append(r) or real(r)):
                ir = joiner.build_observatory_ir([], [], [], {r: ("Projects", Path(r).name) for r in roots}, {},
                                                 discover_repos=True, extra_scan_roots=[], compute_survival=False)
        self.assertEqual(sorted(calls), sorted(roots))
        self.assertEqual(ir["totals"]["commits"], 3)


if __name__ == "__main__":
    unittest.main()
