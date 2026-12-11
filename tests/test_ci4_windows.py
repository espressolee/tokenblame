"""CI run 48718173112 (windows 3.12): `fcntl` does not exist on Windows, so 16 test modules failed to import.

Covered here, all runnable on macOS/Linux:
- no `tokenblame` module and no test module imports a POSIX-only module at module scope (a subprocess
  imports them all with `fcntl`, `termios`, `resource`, `grp` and `pwd` blocked in `sys.modules`);
- the portable lock (`tokenblame.filelock`) on its real POSIX path and, with a fake `msvcrt`, on its
  Windows path, including a recorder end to end;
- the ledger read no longer uses `os.pread` (absent on Windows);
- transcript paths keep their own (POSIX or Windows) rules on any host, and Windows paths compare
  case- and slash-insensitively (the 7 test_v23_harvest FAILs);
- the owner-only opener refuses a symlinked file without O_NOFOLLOW (absent on Windows).
"""
from __future__ import annotations

import errno
import json
import ntpath
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from tokenblame import filelock, fsutil, harvesters, provenance
from tokenblame.config import matches_path_pattern, path_key
from tokenblame.harvesters import deliverable_target, parse_claude_jsonl
from tokenblame.joiner import select_result_files
from test_integrity import _hook_payload, _repo_with_commit

ROOT = Path(__file__).resolve().parents[1]
POSIX_ONLY = ("fcntl", "termios", "resource", "grp", "pwd")

_IMPORT_ALL = r"""
import importlib, pkgutil, sys
for name in {blocked!r}:
    sys.modules[name] = None  # `import name` now raises ImportError, as on Windows
sys.path[:0] = [{root!r}, {tests!r}]
import tokenblame
mods = ["tokenblame." + m.name for m in pkgutil.iter_modules(tokenblame.__path__)]
mods += [m.name for m in pkgutil.iter_modules([{tests!r}]) if m.name.startswith("test_") or m.name == "owner_scan"]
for m in mods:
    importlib.import_module(m)
print(len(mods))
"""


class NoPosixOnlyImportAtModuleScope(unittest.TestCase):
    def test_every_product_and_test_module_imports_with_posix_only_modules_blocked(self):
        code = _IMPORT_ALL.format(blocked=POSIX_ONLY, root=str(ROOT), tests=str(ROOT / "tests"))
        res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, cwd=str(ROOT),
                             timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertGreater(int(res.stdout.strip().splitlines()[-1]), 20)

    def test_the_guard_itself_catches_a_top_level_fcntl_import(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "badmod.py").write_text("import fcntl\n", encoding="utf-8")
            code = (f"import sys\nsys.modules['fcntl'] = None\nsys.path.insert(0, {td!r})\nimport badmod\n")
            res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("fcntl", res.stderr)


@unittest.skipIf(os.name == "nt", "the POSIX flock path")
class PosixLock(unittest.TestCase):
    def test_lock_excludes_a_second_descriptor_until_unlocked(self):
        import fcntl

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "l"
            p.write_bytes(b"")
            a, b = os.open(p, os.O_RDWR), os.open(p, os.O_RDWR)
            try:
                with mock.patch.object(filelock, "_WINDOWS", False):
                    filelock.lock_exclusive(a)
                    with self.assertRaises(OSError):
                        fcntl.flock(b, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    filelock.unlock(a)
                    fcntl.flock(b, fcntl.LOCK_EX | fcntl.LOCK_NB)  # free now
                    fcntl.flock(b, fcntl.LOCK_UN)
            finally:
                os.close(a)
                os.close(b)


class _FakeMsvcrt:
    """Byte-range lock table with the CRT's `locking` contract: the range starts at the fd's position;
    LK_NBLCK on a byte another fd holds, or LK_UNLCK on a byte this fd does not hold, raises EACCES."""

    LK_UNLCK, LK_LOCK, LK_NBLCK, LK_RLCK, LK_NBRLCK = 0, 1, 2, 3, 4

    def __init__(self):
        self.held: dict[int, int] = {}  # offset -> fd
        self.calls: list[tuple[int, int, int, int]] = []
        self.mu = threading.Lock()
        self.fail_with: int | None = None

    def locking(self, fd, mode, nbytes):
        off = os.lseek(fd, 0, os.SEEK_CUR)
        with self.mu:
            self.calls.append((fd, mode, nbytes, off))
            if self.fail_with is not None:
                raise OSError(self.fail_with, os.strerror(self.fail_with))
            owner = self.held.get(off)
            if mode == self.LK_NBLCK:
                if owner is not None and owner != fd:
                    raise PermissionError(errno.EACCES, "locked")
                self.held[off] = fd
            elif mode == self.LK_UNLCK:
                if owner != fd:
                    raise PermissionError(errno.EACCES, "not locked")
                del self.held[off]
            else:
                raise AssertionError(f"unexpected mode {mode}")


class WindowsLockPath(unittest.TestCase):
    """The Windows branch of `tokenblame.filelock`, run on any OS against a fake `msvcrt`."""

    def setUp(self):
        self.fake = _FakeMsvcrt()
        mod = types.ModuleType("msvcrt")
        for k in ("LK_UNLCK", "LK_LOCK", "LK_NBLCK", "LK_RLCK", "LK_NBRLCK"):
            setattr(mod, k, getattr(self.fake, k))
        mod.locking = self.fake.locking
        for p in (mock.patch.dict(sys.modules, {"msvcrt": mod}), mock.patch.object(filelock, "_WINDOWS", True),
                  mock.patch.object(filelock, "WIN_RETRY_SEC", 0.01)):
            p.start()
            self.addCleanup(p.stop)
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.path = Path(self.td.name) / "ledger"
        self.path.write_bytes(b"abcdef")

    def _fd(self):
        fd = os.open(self.path, os.O_RDWR)
        self.addCleanup(os.close, fd)
        return fd

    def test_locks_one_byte_far_past_the_data_and_restores_the_position(self):
        fd = self._fd()
        os.lseek(fd, 3, os.SEEK_SET)
        filelock.lock_exclusive(fd)
        self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 3)
        self.assertEqual(self.fake.calls[-1], (fd, self.fake.LK_NBLCK, 1, filelock.WIN_LOCK_OFFSET))
        filelock.unlock(fd)
        self.assertEqual(self.fake.calls[-1], (fd, self.fake.LK_UNLCK, 1, filelock.WIN_LOCK_OFFSET))
        self.assertEqual(os.lseek(fd, 0, os.SEEK_CUR), 3)
        self.assertEqual(self.fake.held, {})
        self.assertEqual(self.path.read_bytes(), b"abcdef")  # nothing written at the lock offset

    def test_second_descriptor_waits_until_the_first_unlocks(self):
        a, b = self._fd(), self._fd()
        filelock.lock_exclusive(a)
        got = threading.Event()
        t = threading.Thread(target=lambda: (filelock.lock_exclusive(b), got.set()))
        t.start()
        time.sleep(0.3)
        self.assertFalse(got.is_set(), "second holder did not wait")
        filelock.unlock(a)
        t.join(5)
        self.assertTrue(got.is_set())
        self.assertEqual(self.fake.held, {filelock.WIN_LOCK_OFFSET: b})
        filelock.unlock(b)

    def test_an_error_other_than_a_held_byte_is_raised(self):
        fd = self._fd()
        self.fake.fail_with = errno.EBADF
        with self.assertRaises(OSError) as cm:
            filelock.lock_exclusive(fd)
        self.assertEqual(cm.exception.errno, errno.EBADF)

    def test_recorder_writes_one_receipt_through_the_windows_lock(self):
        root = Path(self.td.name)
        repo, oid = _repo_with_commit(root)
        spool = root / "commit_provenance.jsonl"
        out = provenance.record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
        self.assertEqual([r["commit_oid"] for r in out], [oid])
        self.assertEqual(self.fake.held, {})
        self.assertTrue(any(c[1] == self.fake.LK_NBLCK for c in self.fake.calls))
        again = provenance.record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
        self.assertEqual(again, [])  # dedup read the ledger back through lseek+read


class _WindowsOs:
    """`os` as a Windows host sees it, as far as path rules go (`os.path` is `ntpath`)."""

    path = ntpath

    def __getattr__(self, name):
        return getattr(os, name)


class PathFlavour(unittest.TestCase):
    """A transcript's path keeps the rules of the OS that wrote it, whatever OS reads it."""

    POSIX_R = "/home/dev/work/deliverables-20261209"
    WIN_R = "C:\\Users\\dev\\work\\deliverables-20261209"

    def test_posix_deliverables_are_unchanged_on_a_windows_host(self):
        # test_v23_harvest failed on Windows CI because os.path.normpath rewrote `/home/x` as `\\home\\x`.
        R = self.POSIX_R
        with mock.patch.object(harvesters, "os", _WindowsOs()):
            self.assertEqual(deliverable_target(f"{R}/1/REPORT.md"), f"{R}/1/REPORT.md")
            self.assertEqual(deliverable_target("stage/REPORT.md", cwd=f"{R}/9"), f"{R}/9/stage/REPORT.md")
            self.assertEqual(deliverable_target(f"{R}/9/x/../REPORT.md"), f"{R}/9/REPORT.md")

    def test_windows_deliverables_normalize_the_same_on_any_host(self):
        W = self.WIN_R
        for host_os in (os, _WindowsOs()):
            with mock.patch.object(harvesters, "os", host_os):
                self.assertEqual(deliverable_target(f"{W}\\1\\REPORT.md"), f"{W}\\1\\REPORT.md")
                self.assertEqual(deliverable_target("C:/Users/dev/work/deliverables-20261209/1/AUTOPSY.md"),
                                 f"{W}\\1\\AUTOPSY.md")
                self.assertEqual(deliverable_target("stage/REPORT.md", cwd=f"{W}\\9"), f"{W}\\9\\stage\\REPORT.md")
                self.assertEqual(deliverable_target("stage\\REPORT.md", cwd=f"{W}\\9"), f"{W}\\9\\stage\\REPORT.md")
                self.assertEqual(deliverable_target(f"{W}\\9\\x\\..\\REVIEW_a.md"), f"{W}\\9\\REVIEW_a.md")
                self.assertEqual(deliverable_target("\\\\srv\\share\\r\\1\\REPORT.md"), "\\\\srv\\share\\r\\1\\REPORT.md")
                self.assertIsNone(deliverable_target(f"{W}\\1\\README.md"))
                self.assertIsNone(deliverable_target("REPORT.md", cwd="relative\\dir"))

    def test_windows_candidate_links_from_a_claude_transcript(self):
        W = self.WIN_R
        line = {"type": "assistant", "requestId": "A", "uuid": "A1", "timestamp": "2026-12-01T01:00:00.000Z",
                "sessionId": "s", "cwd": f"{W}\\3", "isSidechain": False,
                "message": {"model": "claude-opus-5-5", "id": "m", "usage": {"input_tokens": 1, "output_tokens": 1},
                            "content": [{"type": "tool_use", "id": "t1", "name": "Write",
                                         "input": {"file_path": "C:/Users/dev/work/deliverables-20261209/3/REPORT.md"}},
                                        {"type": "tool_use", "id": "t2", "name": "Edit",
                                         "input": {"file_path": "out\\GATE_REPORT.md"}}]}}
        res = {"type": "user", "timestamp": "2026-12-01T01:00:01.000Z", "sessionId": "s",
               "message": {"role": "user", "content": [
                   {"type": "tool_result", "tool_use_id": t, "is_error": False, "content": "ok"} for t in ("t1", "t2")]}}
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "s.jsonl"
            p.write_text(json.dumps(line) + "\n" + json.dumps(res) + "\n", encoding="utf-8")
            recs = parse_claude_jsonl(p)
        self.assertEqual([c["path"] for r in recs for c in r.result_candidates],
                         [f"{W}\\3\\REPORT.md", f"{W}\\3\\out\\GATE_REPORT.md"])

    def test_result_roots_match_windows_paths_case_and_slash_insensitively(self):
        W = self.WIN_R
        pats = ["c:/users/DEV/work/deliverables-*", "/home/dev/work/deliverables-*"]
        self.assertTrue(matches_path_pattern(f"{W}\\1\\REPORT.md", pats, strictly_below=True))
        self.assertTrue(matches_path_pattern("C:/Users/dev/work/deliverables-20261209/1/REPORT.md", pats,
                                             strictly_below=True))
        self.assertFalse(matches_path_pattern(W, pats, strictly_below=True))  # the root itself is not below it
        self.assertTrue(matches_path_pattern(f"{self.POSIX_R}/1/REPORT.md", pats, strictly_below=True))
        # POSIX paths stay case-sensitive.
        self.assertFalse(matches_path_pattern("/HOME/dev/work/deliverables-1/1/REPORT.md", pats, strictly_below=True))
        self.assertEqual(select_result_files([{"path": f"{W}\\1\\REPORT.md", "via": "write"}], roots=pats),
                         [f"{W}\\1\\REPORT.md"])

    def test_path_key_folds_windows_case_and_slashes_only(self):
        self.assertEqual(path_key("C:/Users/Dev/"), path_key("c:\\users\\dev"))
        self.assertNotEqual(path_key("/Users/Dev"), path_key("/users/dev"))
        self.assertEqual(path_key("/home/dev/"), "/home/dev")


class NoFollowFallback(unittest.TestCase):
    """Windows has no O_NOFOLLOW; the owner-only opener must still refuse a symlinked file."""

    def test_symlinked_file_is_refused_without_o_nofollow(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim.bin"
            victim.write_bytes(b"keep")
            link = root / "d" / "ledger.jsonl"
            link.parent.mkdir()
            try:
                os.symlink(victim, link)
            except (OSError, NotImplementedError):
                self.skipTest("cannot create symlinks here")
            with mock.patch.object(fsutil, "_NOFOLLOW", 0):
                with self.assertRaises(OSError):
                    fsutil.open_private_file(link)
                fd = fsutil.open_private_file(root / "d" / "fresh.jsonl")  # a plain new file still opens
                os.close(fd)
            self.assertEqual(victim.read_bytes(), b"keep")

    def test_a_link_swapped_in_after_the_check_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim.bin"
            victim.write_bytes(b"keep")
            path = root / "d" / "ledger.jsonl"
            path.parent.mkdir()
            real_open = os.open

            def racy_open(p, flags, mode=0o777):
                if str(p) == str(path) and not path.is_symlink():
                    try:
                        os.symlink(victim, path)
                    except (OSError, NotImplementedError):
                        self.skipTest("cannot create symlinks here")
                return real_open(p, flags & ~getattr(os, "O_NOFOLLOW", 0), mode)

            with mock.patch.object(fsutil, "_NOFOLLOW", 0), mock.patch.object(fsutil.os, "open", racy_open):
                with self.assertRaises(OSError):
                    fsutil.open_private_file(path)
            self.assertEqual(victim.read_bytes(), b"keep")


class LedgerReadWithoutPread(unittest.TestCase):
    def test_read_all_does_not_need_os_pread(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "l"
            p.write_bytes(b"x" * ((1 << 20) + 5))
            fd = os.open(p, os.O_RDWR | os.O_APPEND)
            try:
                os.lseek(fd, 7, os.SEEK_SET)
                with mock.patch.object(provenance.os, "pread", None, create=True):
                    self.assertEqual(len(provenance._read_all(fd)), (1 << 20) + 5)
            finally:
                os.close(fd)


if __name__ == "__main__":
    unittest.main()
