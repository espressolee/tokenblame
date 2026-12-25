"""3.1.1: a build where a folder cannot be opened (Windows, Python 3.13)."""
from __future__ import annotations

import contextlib
import errno
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_tb1_incremental import World
from tokenblame import cli, fsutil, harvesters, store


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


if __name__ == "__main__":
    unittest.main()
