"""#332: compressed Codex rollouts (`rollout-*.jsonl.zst`). Fixtures are the key/usage-only rollouts in
tests/fixtures/codex332, compressed at test time (no message text; no binary fixture committed)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokenblame import harvesters
from tokenblame.harvesters import ZstUnavailable, harvest_all, parse_codex_rollout

FIX = Path(__file__).parent / "fixtures" / "codex332"


def _zst_bytes(data: bytes) -> bytes | None:
    try:
        from compression import zstd  # Python 3.14+
        return zstd.compress(data)
    except ImportError:
        pass
    try:
        import zstandard
        return zstandard.ZstdCompressor().compress(data)
    except ImportError:
        pass
    cli = shutil.which("zstd")
    if cli:
        return subprocess.run([cli, "-q", "-c"], input=data, capture_output=True, check=True).stdout
    return None


def _need_writer(tc: unittest.TestCase) -> None:
    if _zst_bytes(b"x") is None:
        tc.skipTest("no zstd writer (3.14 compression.zstd, zstandard, or zstd CLI)")


def _put(codex_root: Path, name: str, *, zst: bool, day: str = "12") -> Path:
    d = codex_root / "sessions" / "2026" / "12" / day
    d.mkdir(parents=True, exist_ok=True)
    src = FIX / f"rollout-{name}.jsonl"
    if zst:
        out = d / f"rollout-{name}.jsonl.zst"
        out.write_bytes(_zst_bytes(src.read_bytes()))
    else:
        out = d / f"rollout-{name}.jsonl"
        shutil.copy(src, out)
    return out


def _harvest(td: str, root: Path):
    return harvest_all(Path(td) / "cache.sqlite", claude_root=None, codex_root=root, use_default_roots=False)


class ParseZst(unittest.TestCase):
    def setUp(self):
        _need_writer(self)
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name) / ".codex"

    def test_zst_rollout_parses_to_the_same_records_as_plain(self):
        plain = parse_codex_rollout(FIX / "rollout-astra_vscode.jsonl")
        z = parse_codex_rollout(_put(self.root, "astra_vscode", zst=True))
        self.assertTrue(plain)
        key = lambda r: (r.session_id, r.model, r.day, r.request_count, r.buckets.to_dict())  # noqa: E731
        self.assertEqual([key(r) for r in z], [key(r) for r in plain])
        self.assertTrue(all(r.status == "MEASURED" and r.bucket_fidelity == "4_bucket" for r in z))

    def test_stem_helper_strips_both_suffixes(self):
        self.assertEqual(harvesters._rollout_stem(Path("a/rollout-x.jsonl.zst")), "rollout-x")
        self.assertEqual(harvesters._rollout_stem(Path("a/rollout-x.jsonl")), "rollout-x")

    def test_harvest_reads_zst_next_to_plain_and_counts_it(self):
        _put(self.root, "astra_vscode", zst=False)
        _put(self.root, "sol_vscode", zst=True)
        recs, stats = _harvest(self.td.name, self.root)
        self.assertEqual(stats["codex_zst_parsed"], 1)
        self.assertEqual(stats["codex_zst_skipped"], 0)
        self.assertEqual({r.model for r in recs}, {"gpt-6.3-astra", "gpt-6.2-sol"})

    def test_plain_wins_when_both_exist(self):
        _put(self.root, "astra_vscode", zst=False)
        _put(self.root, "astra_vscode", zst=True)
        recs, stats = _harvest(self.td.name, self.root)
        self.assertEqual(stats["codex_zst_parsed"], 0)
        self.assertEqual(len(recs), len(parse_codex_rollout(FIX / "rollout-astra_vscode.jsonl")))

    def test_compressing_a_cached_rollout_in_place_does_not_double_count(self):
        plain = _put(self.root, "astra_vscode", zst=False)
        first, _ = _harvest(self.td.name, self.root)
        plain.unlink()
        _put(self.root, "astra_vscode", zst=True)
        second, stats = _harvest(self.td.name, self.root)
        self.assertEqual(stats["codex_zst_parsed"], 1)
        self.assertEqual(sum(r.request_count for r in second), sum(r.request_count for r in first))
        self.assertEqual(len(second), len(first))

    def test_unreadable_zst_is_counted_not_fatal(self):
        bad = self.root / "sessions" / "2026" / "12" / "12"
        bad.mkdir(parents=True)
        (bad / "rollout-bad.jsonl.zst").write_bytes(b"not zstd data" * 5)
        _put(self.root, "sol_vscode", zst=False)
        recs, stats = _harvest(self.td.name, self.root)
        self.assertEqual(stats["codex_zst_errors"], 1)
        self.assertEqual({r.model for r in recs}, {"gpt-6.2-sol"})


class NoZstReader(unittest.TestCase):
    def setUp(self):
        _need_writer(self)
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name) / ".codex"

    def test_missing_reader_is_counted_and_falls_back_to_sqlite_then_recovers(self):
        _put(self.root, "astra_vscode", zst=True)
        sid = "fixture-astra_vscode-0000-0000-000000000000"
        conn = sqlite3.connect(str(self.root / "state_5.sqlite"))
        conn.execute("CREATE TABLE threads (id TEXT, model TEXT, tokens_used INTEGER, created_at INTEGER, cwd TEXT,"
                     " git_sha TEXT, git_branch TEXT, git_origin_url TEXT, source TEXT)")
        conn.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?)",
                     (sid, "gpt-6.3-astra", 123_456, 1796900000, "/fixture/x", None, None, None, "vscode"))
        conn.commit()
        conn.close()
        # v3 merge: writer v3's streaming reader is the single zstd seam; "no reader" == no backend
        with mock.patch.object(harvesters, "_zstd_backend", return_value=None):
            recs, stats = _harvest(self.td.name, self.root)
        self.assertEqual(stats["codex_zst_skipped"], 1)
        self.assertEqual(stats["codex_zst_parsed"], 0)
        self.assertEqual([(r.bucket_fidelity, r.sqlite_reported_total) for r in recs], [("total_only", 123_456)])
        # a later run with a reader parses it (the skip was not cached as an empty result)
        recs2, stats2 = _harvest(self.td.name, self.root)
        self.assertEqual(stats2["codex_zst_parsed"], 1)
        self.assertTrue(all(r.bucket_fidelity == "4_bucket" for r in recs2))

    def test_unreadable_zst_keeps_the_cached_plain_record(self):
        plain = _put(self.root, "astra_vscode", zst=False)
        first, _ = _harvest(self.td.name, self.root)
        plain.unlink()
        _put(self.root, "astra_vscode", zst=True)
        with mock.patch.object(harvesters, "_zstd_backend", return_value=None):
            second, stats = _harvest(self.td.name, self.root)
        self.assertEqual(stats["codex_zst_skipped"], 1)
        self.assertEqual(len(second), len(first))
        self.assertTrue(second and all(r.bucket_fidelity == "4_bucket" for r in second))
        self.assertEqual(sum(r.request_count for r in second), sum(r.request_count for r in first))

    def test_cli_fallback_when_no_python_reader(self):
        if not shutil.which("zstd"):
            self.skipTest("no zstd CLI")
        z = _put(self.root, "sol_vscode", zst=True)
        real_import = __import__

        def no_py_zstd(name, *a, **k):
            if name in ("zstandard", "compression") or name.startswith("compression"):
                raise ImportError(name)
            return real_import(name, *a, **k)

        with mock.patch("builtins.__import__", side_effect=no_py_zstd):
            self.assertEqual(harvesters._zstd_backend(), "cli")
            first = next(harvesters.iter_jsonl_lines(z))
        self.assertIn("session_meta", first)

    def test_parser_raises_zst_unavailable_instead_of_returning_empty(self):
        z = _put(self.root, "sol_vscode", zst=True)
        with mock.patch.object(harvesters, "_zstd_backend", return_value=None):
            with self.assertRaises(ZstUnavailable):
                parse_codex_rollout(z)


class MadeUpReader(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "a made-up program is a shell script")
    def test_reader_that_ends_a_little_after_its_output(self):
        # It has written everything and closed its output, but is still on its way out: that is no damaged file.
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "x.jsonl.zst"
            log.write_bytes(b"x")
            for code, corrupt in ((0, None), (1, 1)):
                exe = Path(td) / f"bin{code}" / "zstd"
                exe.parent.mkdir()
                exe.write_text(f"#!/bin/sh\necho whole line\nexec >&-\nsleep 0.3\nexit {code}\n", encoding="utf-8")
                exe.chmod(0o755)
                diag: dict = {}
                with mock.patch.object(harvesters, "_zstd_backend", return_value="cli"), \
                        mock.patch.object(harvesters.shutil, "which", return_value=str(exe)):
                    self.assertEqual(list(harvesters.iter_jsonl_lines(log, diag)), ["whole line"])
                self.assertEqual(diag.get("zst_corrupt"), corrupt)


if __name__ == "__main__":
    unittest.main()
