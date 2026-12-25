"""3.1.1: a build where a folder cannot be opened (Windows, Python 3.13), and the costs of an imported ledger."""
from __future__ import annotations

import contextlib
import errno
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_tb1_incremental import World
from tokenblame import cli, fsutil, harvesters, ledger, store


@contextlib.contextmanager
def windows_313():
    """What Windows with Python 3.13 does differently here: `os.fchmod` exists, the POSIX open flags do not, and
    `os.open` refuses a folder."""
    real = os.open

    def no_folders(path, *a, **kw):
        if not isinstance(path, int) and os.path.isdir(path):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, *a, **kw)

    names = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")
    saved = {n: getattr(os, n) for n in names if hasattr(os, n)}
    with mock.patch.object(os, "open", no_folders), mock.patch.object(os, "fchmod", getattr(os, "fchmod", os.chmod),
                                                                       create=True), \
            mock.patch.multiple(fsutil, _NOFOLLOW=0, _NONBLOCK=0, _CLOEXEC=0), \
            mock.patch.multiple(harvesters, _O_NOFOLLOW=0, _O_DIRECTORY=0, _O_NONBLOCK=0, _O_CLOEXEC=0):
        for n in saved:
            delattr(os, n)
        try:
            yield
        finally:
            for n, v in saved.items():
                setattr(os, n, v)


class FoldersThatCannotBeOpened(unittest.TestCase):
    def test_the_private_folder_and_file_helpers(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td).resolve() / "a" / "b"
            with windows_313():
                fsutil.ensure_private_dir(folder)
                os.close(fsutil.open_private_file(folder / "x.jsonl"))
            self.assertTrue((folder / "x.jsonl").is_file())

    def test_build_export_and_import(self):
        w = World(self)
        w.commit(w.repos[0])
        (w.claude / "s.jsonl").write_text(w.claude_lines("s", w.repos[0]), encoding="utf-8")
        file = w.home / "ledger.jsonl"
        with windows_313(), contextlib.redirect_stdout(io.StringIO()):
            cli.build_command(None, None, w.out)
            self.assertEqual(cli.main(["export-ledger", "--out-dir", str(w.out), "--output", str(file)]), 0)
            cli.build_command(None, None, w.home / "out2", import_ledgers=[file])
        self.assertEqual(len(store.query_window_rows(w.home / "out2" / "observatory.sqlite")), 1)


class CostsOfAnImport(unittest.TestCase):
    """The parts of a session must cost what the session costs, within the rounding of the export."""

    @staticmethod
    def row(total, *parts) -> str:
        def one(model, usd, n):
            return {"model": model, "started_at": "2026-12-24T10:00:00Z", "ended_at": "2026-12-24T10:00:00Z",
                    "turn_count": n, "uncached_input": n, "cache_write": 0, "cached_read": 0, "visible_output": n,
                    "reasoning_output": 0, "api_equiv_cost_usd": usd}
        return json.dumps({"schema_version": ledger.LEDGER_SCHEMA_VERSION, "provider": "claude", "session_id": "s",
                           "host_tag": None, **one("m0", total, len(parts)),
                           "parts": [one(f"m{i}", usd, 1) for i, usd in enumerate(parts)]})

    def test_a_wrong_sum_is_refused(self):
        for total, parts in ((1.0, (0.4, 0.5)), (1.0, (0.4, 0.6002)), (0.0, (0.4,)), (None, (0.4, None)),
                             (0.4, (None, None)), (0.0, (1e308, 1e308))):
            with self.subTest(total=total, parts=parts), self.assertRaisesRegex(ValueError, "api_equiv_cost_usd"):
                ledger.parse_ledger_row(self.row(total, *parts))

    def test_rounding_and_missing_prices_are_allowed(self):
        for total, parts in ((1.0, (0.4, 0.6)), (0.0001, (0.0000501,)), (0.0, (0.00005,)), (0.4, (0.4, None)),
                             (None, (None, None)), (0.0, (0.0,)), (123456789.1235, (123456789.1234567,))):
            with self.subTest(total=total, parts=parts):
                self.assertEqual(len(ledger.parse_ledger_row(self.row(total, *parts))["parts"]), len(parts))

    def test_what_the_export_writes_always_passes(self):
        for n in (1, 2, 3, 500):
            for usd in (None, 0.0, 0.00004999, 0.12345678, 17.00005):
                recs = [ledger.SessionRecord(
                    session_id="s", provider="claude", model=f"m{i % 3}", status="MEASURED", bucket_fidelity="4_bucket",
                    day="2026-12-24", timestamp="2026-12-24T10:00:00Z", epoch_sec=1.0 + i, request_count=1,
                    imported_cost_usd=None if i % 7 == 3 else usd) for i in range(n)]
                with self.subTest(n=n, usd=usd):
                    (row,) = ledger.export_ledger_records(recs)
                    ledger.parse_ledger_row(json.dumps(row))


if __name__ == "__main__":
    unittest.main()
