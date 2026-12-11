"""CI round 2: Windows portability (no os.fchmod, SQLite file: URIs, absolute-path detection)."""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from unittest import mock

from tokenblame import fsutil


class FchmodMissing(unittest.TestCase):
    def test_private_helpers_work_without_fchmod(self):
        with tempfile.TemporaryDirectory() as td:
            # Manual save/restore: on Windows os.fchmod never exists, and mock.patch.object(create=True)
            # then fails on exit trying to delete the attribute this test already removed.
            had = hasattr(os, "fchmod")
            saved = getattr(os, "fchmod", None)
            if had:
                del os.fchmod
            try:
                self.assertFalse(hasattr(os, "fchmod"))
                d = Path(td) / "sub"
                fsutil.ensure_private_dir(d)
                fd = fsutil.open_private_file(d / "f.txt")
                os.close(fd)
                self.assertTrue((d / "f.txt").is_file())
            finally:
                if had:
                    os.fchmod = saved


class SqliteUri(unittest.TestCase):
    def test_uri_helper_opens_path_with_space_hash_percent(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "a b#c%d" / "x.sqlite"
            db.parent.mkdir()
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE t(v)")
            conn.execute("INSERT INTO t VALUES (7)")
            conn.commit()
            conn.close()
            ro = sqlite3.connect(fsutil.sqlite_uri(db, "mode=ro"), uri=True)
            try:
                self.assertEqual(ro.execute("SELECT v FROM t").fetchall(), [(7,)])
                with self.assertRaises(sqlite3.OperationalError):
                    ro.execute("INSERT INTO t VALUES (8)")
            finally:
                ro.close()
            plain = sqlite3.connect(fsutil.sqlite_uri(db), uri=True)
            try:
                self.assertEqual(plain.execute("SELECT count(*) FROM t").fetchone(), (1,))
            finally:
                plain.close()

    def test_optin_candidates_reads_cache_under_odd_path(self):
        from tokenblame import optin

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "o u#t%"
            out.mkdir()
            db = optin.harvest_cache_path(out)
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE file_cache(records_json TEXT)")
            conn.commit()
            conn.close()
            self.assertEqual(optin._candidates(out), [])  # opened fine, no rows


class AbsoluteDetection(unittest.TestCase):
    def test_looks_absolute(self):
        from tokenblame.config import looks_absolute

        self.assertTrue(looks_absolute("/home/u/x"))
        self.assertTrue(looks_absolute("C:\\Users\\u\\x"))
        self.assertTrue(looks_absolute("C:/Users/u/x"))
        self.assertTrue(looks_absolute("\\\\server\\share\\x"))
        self.assertFalse(looks_absolute("rel/path"))
        self.assertFalse(looks_absolute("C:rel"))
        self.assertFalse(looks_absolute(""))
        self.assertTrue(PureWindowsPath("C:/Users/u").is_absolute())

    def test_deliverable_target_accepts_windows_cwd_shape(self):
        from tokenblame import harvesters

        if os.name == "nt":
            self.assertTrue(harvesters.deliverable_target("REPORT.md", "C:\\w\\proj"))
        else:
            self.assertIsNone(harvesters.deliverable_target("REPORT.md", "rel"))
            self.assertTrue(harvesters.deliverable_target("REPORT.md", "/w/proj"))

    def test_decode_file_uri_windows_drive(self):
        from tokenblame import harvesters

        self.assertEqual(harvesters._decode_file_uri("file:///C:/Users/u/p/"), "C:/Users/u/p")
        self.assertEqual(harvesters._decode_file_uri("file:///home/u/p/"), "/home/u/p")
        self.assertEqual(harvesters._decode_file_uri("C:\\Users\\u\\p"), "C:\\Users\\u\\p")


if __name__ == "__main__":
    unittest.main()
