"""Windows CI round 2 (after dcc5282, windows 3.12: 23 FAILs). Every case here runs on macOS/Linux.

A simulated Windows host (`windows_host`) gives the module under test `ntpath` as `os.path`, `\\` and `;` as
`os.sep` / `os.pathsep`, and a pure-Windows `Path` with no filesystem behind it. Covered:
- settings patterns (`TOKENBLAME_RESULT_ROOTS`, `..._PROTECTIVE_PATHS`, `..._CONTROL_PLANE_PATHS`) keep the
  path rules of the path written, not the host's (`/srv/agents/*` was read as `\\srv\\agents\\*`);
- opt-in suggestions keep POSIX scratch roots and POSIX deliverables POSIX on a Windows host;
- repository resolution applies the container rule to Windows paths (a container repo no longer shadows the
  real repo below it), and to POSIX transcript paths read on a Windows host;
- the dashboard URL is a real `file:///C:/...` URI on Windows;
- git output is decoded as UTF-8, not the Windows ANSI code page, so unicode paths stay measured;
- with no tz database, the commit cache key still names the requested zone, so it never serves a stale day.
"""
from __future__ import annotations

import datetime as dt
import ntpath
import os
from pathlib import Path, PureWindowsPath
import subprocess
import tempfile
import time
import unittest
from contextlib import ExitStack, contextmanager
from unittest import mock
import zoneinfo

from tokenblame import cli, config, joiner, optin, schema, survival
from tokenblame.config import path_patterns
from tokenblame.harvesters import IncrementalCache
from tokenblame.joiner import _prefix_only_root, resolve_cwd_to_repo
from test_integrity import _repo_with_commit

WIN_HOME = "C:\\Users\\dev"


class _WinOs:
    """`os` as a Windows host shows it to path code; everything else is the real module."""

    path = ntpath
    sep = "\\"
    altsep = "/"
    pathsep = ";"
    name = "nt"

    def __getattr__(self, item):
        return getattr(os, item)


class _WinHostPath(PureWindowsPath):
    """Stand-in for `pathlib.WindowsPath` on a POSIX host: Windows path rules and a fake filesystem.

    `dirs` holds the path keys of directories that exist; everything else does not exist."""

    dirs: set[str] = set()

    @classmethod
    def home(cls):
        return cls(WIN_HOME)

    def resolve(self, strict: bool = False):
        return self

    def expanduser(self):
        return self

    def _key(self) -> str:
        return ntpath.normcase(str(self))

    def is_dir(self) -> bool:
        return self._key() in type(self).dirs

    def exists(self) -> bool:
        k = self._key()
        return k in type(self).dirs or any(d.startswith(k + "\\") for d in type(self).dirs)

    def is_file(self) -> bool:
        return False


@contextmanager
def windows_host(*modules, path_cls=_WinHostPath):
    with ExitStack() as st:
        for m in modules:
            st.enter_context(mock.patch.object(m, "os", _WinOs()))
            if hasattr(m, "Path"):
                st.enter_context(mock.patch.object(m, "Path", path_cls))
        yield


class PatternsKeepTheirOwnRules(unittest.TestCase):
    """CI: `['\\\\srv\\\\agents\\\\*'] != ['/srv/agents/*']`, and every TOKENBLAME_RESULT_ROOTS /
    PROTECTIVE_PATHS / CONTROL_PLANE_PATHS test that set the variable (columns, linkage)."""

    def test_posix_pattern_is_not_rewritten_on_a_windows_host(self):
        with windows_host(config), mock.patch.dict(os.environ, {"TOKENBLAME_RESULT_ROOTS": "/srv/agents/*"}):
            self.assertEqual(path_patterns("TOKENBLAME_RESULT_ROOTS"), ["/srv/agents/*"])

    def test_windows_patterns_normalize_in_windows_rules_on_any_host(self):
        env = {"TOKENBLAME_RESULT_ROOTS": "C:/Work/out-*;D:\\a\\..\\b"}
        with windows_host(config), mock.patch.dict(os.environ, env):
            self.assertEqual(path_patterns("TOKENBLAME_RESULT_ROOTS"), ["C:\\Work\\out-*", "D:\\b"])

    def test_posix_pattern_still_normalizes_on_posix(self):
        with mock.patch.dict(os.environ, {"TOKENBLAME_RESULT_ROOTS": "/srv//agents/./x/../*"}):
            self.assertEqual(path_patterns("TOKENBLAME_RESULT_ROOTS"), ["/srv/agents/*"])


class OptinSuggestionsOnAWindowsHost(unittest.TestCase):
    """CI: scratch roots came back as `\\\\tmp`, `\\\\private\\\\var\\\\folders`, ..."""

    def test_scratch_roots_keep_posix_roots_posix_and_add_the_windows_temp_dir(self):
        win_tmp = WIN_HOME + "\\AppData\\Local\\Temp"
        env = {k: v for k, v in os.environ.items() if k != "TMPDIR"}
        with windows_host(optin), mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("tempfile.gettempdir", return_value=win_tmp):
            roots = {str(p) for p in optin._scratch_roots()}
        self.assertTrue({"/tmp", "/var/tmp", "/private/var/folders"} <= roots, roots)
        self.assertIn(win_tmp, roots)

    def test_posix_deliverables_suggest_a_posix_pattern_on_a_windows_host(self):
        cands = [{"path": f"/home/dev/lanes/results-2026120{i}/{i}/REPORT.md", "via": "write"} for i in range(1, 4)]
        with windows_host(optin):
            value, n, _shown = optin._suggest_result_roots(cands, _WinHostPath(WIN_HOME))
        self.assertEqual((value, n), ("/home/dev/lanes/results-*", 3))

    def test_windows_deliverables_under_home_are_shown_with_tilde_whatever_the_case(self):
        cands = [{"path": f"c:\\users\\dev\\lanes\\results-2026120{i}\\{i}\\REPORT.md", "via": "write"}
                 for i in range(1, 4)]
        with windows_host(optin):
            value, n, _shown = optin._suggest_result_roots(cands, _WinHostPath(WIN_HOME))
        self.assertEqual((value, n), ("~\\lanes\\results-*", 3))


class RepoResolutionWithWindowsPaths(unittest.TestCase):
    """CI: `(..\\\\outer, 'outer') != (..\\\\outer\\\\child-repo, 'child-repo')`, `(..\\\\container, 'container') !=
    (..\\\\projects\\\\app-repo, 'app-repo')` and `('/home/dev/projects/container', 'container') != (...app-repo)`."""

    def setUp(self):
        _WinHostPath.dirs = set()

    def test_container_does_not_shadow_a_workspace_slug_repo_in_windows_paths(self):
        repo_map = {"C:\\dev\\container": ("Projects", "container"), "C:\\dev\\app-repo": ("Projects", "app-repo")}
        got = resolve_cwd_to_repo("C:\\dev\\container\\home\\ws\\workspaces\\app-repo\\wt2", None, repo_map)
        self.assertEqual(got[0], "C:\\dev\\app-repo")
        # forward slashes and another drive-letter case name the same directories
        got = resolve_cwd_to_repo("c:/dev/container/home/ws/workspaces/app-repo/wt2", None, repo_map)
        self.assertEqual(got[0], "C:\\dev\\app-repo")

    def test_container_does_not_shadow_a_live_nested_repo_on_a_windows_host(self):
        outer = "C:\\t\\outer"
        child = outer + "\\child-repo"
        _WinHostPath.dirs = {ntpath.normcase(p) for p in (outer, outer + "\\.git", child, child + "\\.git",
                                                         child + "\\deep")}
        with windows_host(joiner):
            got = resolve_cwd_to_repo(child + "\\deep", None, {outer: ("Projects", "outer")})
        self.assertEqual(got[:1] + got[2:], (child, "child-repo"))

    def test_container_itself_and_a_plain_subdir_still_resolve_to_it_on_a_windows_host(self):
        outer = "C:\\t\\outer"
        _WinHostPath.dirs = {ntpath.normcase(p) for p in (outer, outer + "\\.git", outer + "\\notes")}
        with windows_host(joiner):
            self.assertEqual(resolve_cwd_to_repo(outer, None, {outer: ("P", "outer")})[0], outer)
            self.assertEqual(resolve_cwd_to_repo(outer + "\\notes", None, {outer: ("P", "outer")})[0], outer)

    def test_posix_transcript_cwd_on_a_windows_host_uses_the_workspace_repo(self):
        repo_map = {"/home/dev/projects/container": ("Projects", "container"),
                    "/home/dev/projects/app-repo": ("Projects", "app-repo")}
        with windows_host(joiner):
            got = resolve_cwd_to_repo("/home/dev/projects/container/home/ws/workspaces/app-repo/wt2", None, repo_map)
        self.assertEqual(got[:1] + got[2:], ("/home/dev/projects/app-repo", "app-repo"))

    def test_prefix_only_root_understands_windows_separators(self):
        self.assertTrue(_prefix_only_root("C:\\dev\\outer\\gone\\src", "C:\\dev\\outer"))
        self.assertTrue(_prefix_only_root("C:/dev/outer/gone/src", "C:\\dev\\outer"))
        self.assertFalse(_prefix_only_root("C:\\dev\\outer", "C:\\dev\\outer"))
        self.assertFalse(_prefix_only_root("C:\\dev\\outer-2\\src", "C:\\dev\\outer"))


class _ExistingWinPath(_WinHostPath):
    def exists(self) -> bool:
        return True


class DashboardUrlOnWindows(unittest.TestCase):
    """CI: test_cli_summary_json_and_open_dry_run (`url` did not start with `file:///`)."""

    def test_open_dry_run_gives_a_file_uri_for_a_windows_path(self):
        with windows_host(cli, path_cls=_ExistingWinPath), mock.patch("builtins.print"), \
                mock.patch.dict(os.environ, {"TOKENBLAME_OPEN_COMMAND": ""}):
            info = cli.open_command(_ExistingWinPath(WIN_HOME + "\\obs dir"), _ExistingWinPath("C:\\n"),
                                    _ExistingWinPath("C:\\n"), dry_run=True)
        self.assertEqual(info["url"], "file:///C:/Users/dev/obs%20dir/observatory.html")

    def test_posix_url_is_unchanged(self):
        with tempfile.TemporaryDirectory() as td, mock.patch("builtins.print"):
            out = Path(td) / "o b"
            out.mkdir()
            (out / "observatory.html").write_text("<html></html>", encoding="utf-8")
            info = cli.open_command(out, Path(td), Path(td), dry_run=True)
        self.assertEqual(info["url"], (out / "observatory.html").resolve().as_uri())
        self.assertIn("o%20b", info["url"])


def _git(repo: Path, *args: str, env: dict) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


class GitOutputIsUtf8(unittest.TestCase):
    """CI: test_p1_portability.test_unicode_file_lines_are_measured. Without an explicit encoding, Python on
    Windows decodes a child's output with the ANSI code page (cp1252): `café` comes back as `cafÃ©`, the path
    given back to `git blame` no longer exists, and its lines leave the measurement."""

    def test_unicode_path_lines_are_measured_when_the_default_decoding_is_cp1252(self):
        real_run = subprocess.run

        def ansi_default(cmd, *a, **kw):
            if kw.get("text") and not kw.get("encoding"):
                kw["encoding"] = "cp1252"  # what text=True means on a Windows host
            return real_run(cmd, *a, **kw)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            home.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(HOME=str(home), USERPROFILE=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="D", GIT_AUTHOR_EMAIL="d@e", GIT_COMMITTER_NAME="D", GIT_COMMITTER_EMAIL="d@e")
            repo = Path(td) / "r"
            (repo / "src dir").mkdir(parents=True)
            _git(repo, "init", "-q", "-b", "main", env=env)
            (repo / "src dir" / "café notes.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
            _git(repo, "add", ".", env=env)
            _git(repo, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x", env=env)
            oid = _git(repo, "rev-parse", "HEAD", env=env)
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(survival.subprocess, "run", side_effect=ansi_default):
                res = survival.measure_30d_line_survival(str(repo), [oid])
        self.assertEqual((res["added_lines"], res["surviving_lines"], res.get("unobserved_lines", 0)), (3, 3, 0))


@contextmanager
def _no_tz_database_and_utc_os_clock():
    """Windows without `tzdata`, on a runner whose OS clock is UTC (as GitHub's Windows runners are)."""
    saved = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        with mock.patch.object(schema.zoneinfo, "ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("none")), \
                mock.patch.object(schema, "_TZ_NOTE_SHOWN", True):
            yield
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()


@unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset to set the OS clock zone")
class TimezoneWithoutATzDatabase(unittest.TestCase):
    """CI: test_timezone_is_part_of_the_cache_key, `('2026-11-26', '2026-11-26') != ('2026-11-26', '2026-11-27')`.

    Product behaviour (round 3): with no tz database a named zone falls back to the OS offset, so on a UTC
    runner `Asia/Seoul` days are UTC days. The key keeps the requested name and the resolved zone, so the
    fallback result is never served once the zone really resolves."""

    def test_fallback_days_are_os_offset_days_and_never_reused_once_the_zone_resolves(self):
        with tempfile.TemporaryDirectory() as td:
            when = dt.datetime(2026, 11, 26, 20, 0, tzinfo=dt.timezone.utc).timestamp()
            repo, _oid = _repo_with_commit(Path(td), "r", when=when)
            cache = IncrementalCache(Path(td) / "c.sqlite")
            with _no_tz_database_and_utc_os_clock(), mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Asia/Seoul"}):
                fallback = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Asia/Seoul"}):
                real = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
            cache.close()
        self.assertEqual((fallback[0]["day"], real[0]["day"]), ("2026-11-26", "2026-11-27"))


if __name__ == "__main__":
    unittest.main()
