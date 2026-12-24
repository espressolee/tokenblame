"""P1 portability: Windows-shaped paths, CRLF line endings, and spaces/unicode in repository paths.

Everything here runs on any OS: Windows paths are exercised as transcript strings, CRLF as file
content, and space/unicode paths against a real temporary Git repository.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from tokenblame.harvesters import parse_antigravity_transcript, parse_claude_jsonl
from tokenblame.joiner import build_observatory_ir, discover_local_git_repos, resolve_cwd_to_repo
from tokenblame.provenance import load_commit_provenance
from tokenblame.redact import build_shareable_ir
from tokenblame.render import render_observatory_html
from tokenblame.schema import SessionRecord, TokenBuckets
from tokenblame.survival import measure_30d_line_survival


def _git(repo: Path, *args: str, env: dict | None = None) -> str:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    p = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                       env={**base, **(env or {})})
    return p.stdout.strip()


# --------------------------------------------------------------------------- Windows-shaped paths
class TestWindowsPaths(unittest.TestCase):
    def test_backslash_cwd_matches_forward_slash_root(self):
        rm = {"C:/Users/dev/src/app": ("Projects", "app")}
        self.assertEqual(resolve_cwd_to_repo("C:\\Users\\dev\\src\\app\\pkg\\sub", None, rm),
                         ("C:/Users/dev/src/app", "Projects", "app"))

    def test_backslash_cwd_matches_backslash_root_and_keeps_the_key(self):
        rm = {"C:\\Users\\dev\\src\\app": ("Projects", "app")}
        self.assertEqual(resolve_cwd_to_repo("C:\\Users\\dev\\src\\app\\pkg", None, rm),
                         ("C:\\Users\\dev\\src\\app", "Projects", "app"))
        self.assertEqual(resolve_cwd_to_repo("C:\\Users\\dev\\src\\app\\", None, rm)[0], "C:\\Users\\dev\\src\\app")

    def test_drive_letter_case_and_longest_root_win(self):
        rm = {"C:/src": ("Projects", "src"), "C:/src/app": ("Projects", "app")}
        self.assertEqual(resolve_cwd_to_repo("c:\\src\\app\\x", None, rm)[0], "C:/src/app")

    def test_sibling_prefix_is_not_a_match(self):
        rm = {"C:/src/app": ("Projects", "app")}
        self.assertEqual(resolve_cwd_to_repo("C:\\src\\app-two\\x", None, rm), (None, None, None))

    def test_unc_path(self):
        rm = {"\\\\server\\share\\repo": ("Projects", "repo")}
        self.assertEqual(resolve_cwd_to_repo("\\\\server\\share\\repo\\pkg", None, rm)[0], "\\\\server\\share\\repo")

    def test_posix_backslash_is_a_filename_character(self):
        rm = {"/home/dev/a": ("Projects", "a")}
        self.assertEqual(resolve_cwd_to_repo("/home/dev/a\\b", None, rm), (None, None, None))
        self.assertEqual(resolve_cwd_to_repo("/home/dev/a/b", None, rm)[0], "/home/dev/a")

    def test_windows_session_is_attributed_in_the_ir(self):
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+00:00").timestamp()
        s = SessionRecord(session_id="w1", provider="claude", model="claude-opus-5-5", status="MEASURED",
                          bucket_fidelity="4_bucket", day="2026-11-26", timestamp="2026-11-26T09:00:00+00:00",
                          epoch_sec=t0, cwd="C:\\Users\\dev\\src\\app\\pkg",
                          buckets=TokenBuckets(uncached_input=100, visible_output=2_000))
        ir = build_observatory_ir([s], [], [], {"C:/Users/dev/src/app": ("Projects", "app")}, {},
                                  discover_repos=False, compute_survival=False)
        self.assertEqual(s.canonical_repo_root, "C:/Users/dev/src/app")
        self.assertEqual(ir["repo_leaderboard"][0]["repo_name"], "app")


# --------------------------------------------------------------------------- CRLF
class TestCrlf(unittest.TestCase):
    def test_claude_transcript_with_crlf(self):
        rows = [{"sessionId": "crlf-1", "requestId": f"r{i}", "timestamp": f"2026-11-26T09:0{i}:00Z",
                 "cwd": "/home/dev/src/app",
                 "message": {"model": "claude-opus-5-5", "id": f"m{i}",
                             "usage": {"input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 50}}}
                for i in range(3)]
        with tempfile.TemporaryDirectory() as td:
            lf, crlf = Path(td) / "lf.jsonl", Path(td) / "crlf.jsonl"
            lf.write_bytes("".join(json.dumps(r) + "\n" for r in rows).encode())
            crlf.write_bytes("".join(json.dumps(r) + "\r\n" for r in rows).encode())
            a, b = parse_claude_jsonl(lf), parse_claude_jsonl(crlf)
        self.assertEqual([r.buckets.to_dict() for r in a], [r.buckets.to_dict() for r in b])
        self.assertEqual(sum(r.buckets.visible_output for r in b), 150)
        self.assertEqual({r.cwd for r in b}, {"/home/dev/src/app"})

    def test_antigravity_transcript_with_crlf(self):
        lines = [{"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-20T01:00:00Z",
                  "model": "gemini-3-pro-preview", "input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 20}]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "brain" / "conv-crlf" / ".system_generated" / "logs" / "transcript.jsonl"
            p.parent.mkdir(parents=True)
            p.write_bytes("".join(json.dumps(x) + "\r\n" for x in lines).encode())
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}):
                recs = parse_antigravity_transcript(p, {})
        self.assertEqual([(r.model, r.buckets.visible_output) for r in recs], [("gemini-3-pro-preview", 20)])

    def test_provenance_spool_with_crlf(self):
        recs = [{"commit_oid": "a" * 40, "session_id": "s1", "repo_root": "/home/dev/src/app",
                 "epoch_sec": 1.0, "provider": "claude", "oid_source": "stdout_oid"},
                {"commit_oid": "b" * 40, "session_id": "s2", "repo_root": "/home/dev/src/app",
                 "epoch_sec": 2.0, "provider": "claude", "oid_source": "stdout_oid"}]
        with tempfile.TemporaryDirectory() as td:
            lf, crlf = Path(td) / "lf.jsonl", Path(td) / "crlf.jsonl"
            lf.write_bytes("".join(json.dumps(r) + "\n" for r in recs).encode())
            crlf.write_bytes("".join(json.dumps(r) + "\r\n" for r in recs).encode())
            self.assertEqual(load_commit_provenance(crlf), load_commit_provenance(lf))
            self.assertEqual(len(load_commit_provenance(crlf)), 2)

    def test_crlf_source_file_lines_survive(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "r"
            repo.mkdir()
            _git(repo, "init", "-q", "-b", "main")
            _git(repo, "config", "user.name", "Dev")
            _git(repo, "config", "user.email", "dev@example.com")
            _git(repo, "config", "commit.gpgsign", "false")
            _git(repo, "config", "core.autocrlf", "false")
            (repo / "win.py").write_bytes(b"def alpha_value():\r\n    return 'alpha'\r\n\r\ndef beta_value():\r\n    return 'beta'\r\n")
            _git(repo, "add", ".")
            _git(repo, "commit", "-q", "-m", "crlf file")
            oid = _git(repo, "rev-parse", "HEAD")
            res = measure_30d_line_survival(str(repo), [oid])
        self.assertGreater(res["added_lines"], 0)
        self.assertEqual(res["surviving_lines"], res["added_lines"])


# --------------------------------------------------------------------------- spaces + unicode
class TestSpaceAndUnicodeRepoPaths(unittest.TestCase):
    REPO_DIR = "svc ünï 한글"

    def setUp(self):
        # Run git with git's own defaults (core.quotepath=true), not the developer's ~/.gitconfig.
        self._home = tempfile.TemporaryDirectory()
        patcher = mock.patch.dict(os.environ, {"HOME": self._home.name, "XDG_CONFIG_HOME": self._home.name,
                                               "USERPROFILE": self._home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._home.cleanup)

    def _repo(self, td: str) -> tuple[Path, Path, str]:
        scan = Path(td) / "my projects é"
        repo = scan / self.REPO_DIR
        (repo / "src dir").mkdir(parents=True)
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "Dev")
        _git(repo, "config", "user.email", "dev@example.com")
        _git(repo, "config", "commit.gpgsign", "false")
        (repo / "src dir" / "café notes.py").write_text(
            "def greeting_alpha():\n    return 'hello alpha'\n\ndef greeting_beta():\n    return 'hello beta'\n",
            encoding="utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "feat: add café notes")
        return scan, repo, _git(repo, "rev-parse", "HEAD")

    def test_discovery_and_attribution(self):
        with tempfile.TemporaryDirectory() as td:
            scan, repo, _oid = self._repo(td)
            repos = discover_local_git_repos({}, scan_roots=[scan])
            root = str(repo.resolve())
            self.assertIn(root, repos)
            self.assertEqual(repos[root][1], self.REPO_DIR)
            cwd = str(repo.resolve() / "src dir")
            self.assertEqual(resolve_cwd_to_repo(cwd, None, repos)[0], root)

    def test_unicode_file_lines_are_measured(self):
        with tempfile.TemporaryDirectory() as td:
            _scan, repo, oid = self._repo(td)
            res = measure_30d_line_survival(str(repo), [oid])
        self.assertEqual(res["added_lines"], 5)
        self.assertEqual(res["surviving_lines"], 5)
        self.assertEqual(res["measured_paths"], 1)
        self.assertEqual(res.get("unobserved_lines", 0), 0)

    @mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "dev@example.com"})
    def test_session_in_unicode_repo_builds_and_redacts(self):
        with tempfile.TemporaryDirectory() as td:
            scan, repo, oid = self._repo(td)
            root = str(repo.resolve())
            ep = float(_git(repo, "log", "-1", "--format=%ct"))
            s = SessionRecord(session_id="u1", provider="claude", model="claude-opus-5-5", status="MEASURED",
                              bucket_fidelity="4_bucket", day=dt.date.fromtimestamp(ep).isoformat(),
                              timestamp=dt.datetime.fromtimestamp(ep, dt.timezone.utc).isoformat(), epoch_sec=ep - 60,
                              cwd=str(repo.resolve() / "src dir"),
                              buckets=TokenBuckets(uncached_input=100, visible_output=2_000))
            ir = build_observatory_ir([s], [], [], {}, {}, extra_scan_roots=[scan], discover_repos=True,
                                      compute_survival=True, as_of_epoch=ep + 3600)
            self.assertEqual(s.canonical_repo_root, root)
            self.assertIn(oid, s.linked_oids)
            names = {r["repo_name"] for r in ir["repo_leaderboard"]}
            self.assertIn(self.REPO_DIR, names)
            html = render_observatory_html(ir)
            self.assertIn("svc ünï 한글", html)
            s_ir = build_shareable_ir(ir, salt="t")
            s_html = render_observatory_html(s_ir)
            for leak in (self.REPO_DIR, "café", "my projects é", td):
                self.assertNotIn(leak, json.dumps(s_ir, ensure_ascii=False))
                self.assertNotIn(leak, s_html)


if __name__ == "__main__":
    unittest.main()
