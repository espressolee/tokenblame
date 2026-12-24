"""#339 rc5: red-first tests for the four defects left open after rc4.

D-A  author filter when TOKENBLAME_AUTHOR_ALLOW is unset: tri-state (opt-out / env / per-repo git-config
     auto-discovery) plus a loud UNFILTERED/UNCONFIGURED state that reaches doctor, the CLI build summary, the
     IR `author_filter` metadata and observatory.html.
D-B  hub cwd inference for repos OUTSIDE the session cwd (fail closed on a tie or a split below the threshold).
D-C  SHA_META reads the session start from `first_request_ts` (fallback `timestamp`).
D-D  LICENSE keeps the Apache-2.0 terms verbatim without the unfilled appendix placeholder; NOTICE names the
     copyright holder; version 3.1.0.

Fixtures are synthetic (placeholder names and addresses, temp-dir git repos with an isolated git config).
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tokenblame import config as C
from tokenblame import joiner as J
from tokenblame import render as R
from tokenblame.schema import SessionRecord, TokenBuckets

HAVE_GIT = shutil.which("git") is not None
E_NOW = 1796119200.0  # 2026-12-01T10:00:00Z
ROOT = Path(__file__).resolve().parent.parent


def _iso(ep: float) -> str:
    return dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).isoformat()


def _git(repo: Path, *args: str, env_extra: dict | None = None) -> str:
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _mk_repo(root: Path, email: str | None = "dev@example.com") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Dev")
    if email is not None:
        _git(root, "config", "user.email", email)  # per-repo identity (the fixture the spec asks for)
    _git(root, "config", "commit.gpgsign", "false")
    return root


def _commit(root: Path, name: str, ep: float, author=("Dev", "dev@example.com")) -> str:
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(name + "\n", encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", name, env_extra={
        "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
        "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1],
        "GIT_AUTHOR_DATE": f"{int(ep)} +0000", "GIT_COMMITTER_DATE": f"{int(ep)} +0000"})
    return _git(root, "rev-parse", "HEAD")


def _sess(sid: str, cwd: str, ep: float, **kw) -> SessionRecord:
    return SessionRecord(session_id=sid, provider="claude", model="claude-opus-4-5", status="MEASURED",
                         bucket_fidelity="4_bucket", day=_iso(ep)[:10], timestamp=_iso(ep), epoch_sec=ep, cwd=cwd,
                         request_count=3, buckets=TokenBuckets(uncached_input=1000, visible_output=500), **kw)


def _identity_discover(repo_map, scan_roots=None, extra_paths=None, **_kw):
    return dict(repo_map)


def _rc4_commit_cache_tag(allow: list[str]) -> str:
    """The 8-hex suffix rc4 (and rc5 before review r2) appended to a repo's commit-cache key."""
    import hashlib
    bots = C.bot_authors()
    allow = [a.lower() for a in allow]
    return hashlib.sha256(
        f"2025-10-01|{os.environ.get('TOKENBLAME_TZ', '')}|{J.resolve_local_tz()}|fmt2|"
        f"{json.dumps(sorted(allow))}|{json.dumps(sorted(bots)) if allow else ''}".encode("utf-8")).hexdigest()[:8]


class _Iso(unittest.TestCase):
    """Isolated env: tmp HOME, empty global git config, no system config, no GIT_AUTHOR_EMAIL, no TOKENBLAME_*
    author settings. Without this the developer's own global user.email would make 'unconfigured' pass vacuously."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(os.path.realpath(self._td.name))
        home = self.tmp / "home"
        home.mkdir()
        empty_cfg = self.tmp / "empty.gitconfig"
        empty_cfg.write_text("", encoding="utf-8")
        self._env = mock.patch.dict(os.environ, {
            "HOME": str(home), "GIT_CONFIG_GLOBAL": str(empty_cfg), "GIT_CONFIG_NOSYSTEM": "1",
            "TOKENBLAME_DIR": str(self.tmp / "tbdata"), "XDG_CONFIG_HOME": str(home / ".config")})
        self._env.start()
        self.addCleanup(self._env.stop)
        for k in ("TOKENBLAME_AUTHOR_ALLOW", "TOKENBLAME_BOT_AUTHORS", "TOKENBLAME_REPO_TYPES", "GIT_AUTHOR_EMAIL",
                  "EMAIL", "GIT_COMMITTER_EMAIL"):
            os.environ.pop(k, None)
        self.home = home


# =============================================================================================
# D-A: author filter tri-state
# =============================================================================================
@unittest.skipUnless(HAVE_GIT, "git required")
class DAConfigTriState(_Iso):
    def test_opt_out_words(self):
        for word in ("none", "NONE", "off", "0", "false", " False "):
            with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": word}):
                self.assertEqual(C.resolve_author_allow(None), ([], "opt_out_none"), word)

    def test_env_list_is_rc4_behaviour(self):
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": " A@x.example , *owner* "}):
            pats, src = C.resolve_author_allow(None)
        self.assertEqual(src, "env")
        self.assertEqual(pats, ["a@x.example", "*owner*"])  # env entries keep wildcards; no `@` requirement

    def test_unset_reads_per_repo_user_email(self):
        repo = _mk_repo(self.tmp / "r", email="Dev.Person@Example.COM")
        for raw in (None, "", "   "):
            env = {} if raw is None else {"TOKENBLAME_AUTHOR_ALLOW": raw}
            with mock.patch.dict(os.environ, env):
                pats, src = C.resolve_author_allow(str(repo))
            self.assertEqual(src, "git_config_auto", raw)
            self.assertIn("dev.person@example.com", pats)
            for bot in C.DEFAULT_LOCAL_BOT_AUTHORS:
                self.assertIn(bot, pats)

    def test_git_author_email_is_added_and_entries_need_at(self):
        repo = _mk_repo(self.tmp / "r", email="not-an-email")
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_EMAIL": "Agent@Example.org"}):
            pats, src = C.resolve_author_allow(str(repo))
        self.assertEqual(src, "git_config_auto")
        self.assertIn("agent@example.org", pats)
        self.assertNotIn("not-an-email", pats)

    def test_invalid_discovered_entries_rejected(self):
        for bad in ("no-at-sign", "two words@x.example", "*@wild.example", "a@b,c@d", "@x.example", "x@"):
            self.assertFalse(C.valid_author_email(bad), bad)
        self.assertTrue(C.valid_author_email("dev@example.com"))

    def test_unset_and_no_valid_email_is_unconfigured(self):
        repo = _mk_repo(self.tmp / "r", email=None)
        self.assertEqual(C.resolve_author_allow(str(repo)), ([], "unconfigured"))
        bad = _mk_repo(self.tmp / "r2", email="nobody")
        self.assertEqual(C.resolve_author_allow(str(bad)), ([], "unconfigured"))
        # no repo at all (doctor): global config only, which is empty here
        self.assertEqual(C.resolve_author_allow(None), ([], "unconfigured"))


@unittest.skipUnless(HAVE_GIT, "git required")
class DABuild(_Iso):
    def setUp(self):
        super().setUp()
        self.repo = _mk_repo(self.tmp / "own", email="Dev@Example.COM")
        self.c_dev = _commit(self.repo, "dev.txt", E_NOW - 3000)  # dev@example.com: case-insensitive match
        self.c_bot = _commit(self.repo, "bot.txt", E_NOW - 2000, author=("Axiom", "axiom@local"))
        self.c_ext = _commit(self.repo, "ext.txt", E_NOW - 1000, author=("Dev", "upstream@oss.example"))
        self.bare = _mk_repo(self.tmp / "bare", email=None)
        self.c_bare = _commit(self.bare, "b.txt", E_NOW - 1500, author=("Other", "other@oss.example"))

    def _ir(self, repos, sess):
        rm = {str(r): ("Projects", r.name) for r in repos}
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=sess, commits=[], episodes=[], repo_map=rm, harvest_stats={},
                                          discover_repos=True, compute_survival=False)

    def test_auto_filters_by_per_repo_email(self):
        s = _sess("A", str(self.repo), E_NOW - 900)
        ir = self._ir([self.repo], [s])
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["source"], "git_config_auto")
        self.assertTrue(af["configured"])
        self.assertEqual(af["status"], "FILTERED")
        self.assertIsNone(af["warning"])
        self.assertIn(self.c_dev, s.linked_oids)
        self.assertNotIn(self.c_ext, s.linked_oids)  # name "Dev" matches, email does not: dropped
        oids = {c["oid"] for fd in ir["feed"] for c in fd.get("commit_list", [])}
        self.assertNotIn(self.c_ext, oids)
        self.assertNotIn("dev@example.com", json.dumps(ir).lower())  # no raw identity in the IR

    def test_unconfigured_is_loud_everywhere(self):
        s = _sess("A", str(self.bare), E_NOW - 900)
        ir = self._ir([self.bare], [s])
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["source"], "unconfigured")
        self.assertFalse(af["configured"])
        self.assertEqual(af["status"], "UNFILTERED")
        self.assertIn("UNCONFIGURED", af["warning"])
        self.assertIn("UNFILTERED", af["warning"])
        self.assertEqual(af["repos_by_source"], {"unconfigured": 1})
        oids = {c["oid"] for fd in ir["feed"] for c in fd.get("commit_list", [])}
        self.assertIn(self.c_bare, oids)  # counted, but never silently: the warning travels with it
        for view in ("workbench", "public"):
            html = R.render_observatory_html(ir, view_mode=view)
            self.assertIn("UNFILTERED", html, view)
            self.assertIn("UNCONFIGURED", html, view)
        from tokenblame import cli
        line = cli.author_filter_line(ir["totals"])
        self.assertIn("UNFILTERED", line)
        self.assertIn("UNCONFIGURED", line)

    def test_partial_auto_names_the_unconfigured_repos(self):
        s = _sess("A", str(self.repo), E_NOW - 900)
        ir = self._ir([self.repo, self.bare], [s])
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["source"], "git_config_auto")
        self.assertEqual(af["repos_by_source"], {"git_config_auto": 1, "unconfigured": 1})
        self.assertIn("UNCONFIGURED", af["warning"])
        self.assertIn("1 of 2 repos", af["warning"])
        html = R.render_observatory_html(ir, view_mode="workbench")
        self.assertIn("UNCONFIGURED", html)

    def test_opt_out_keeps_everything_and_says_so(self):
        s = _sess("A", str(self.repo), E_NOW - 900)
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "none"}):
            ir = self._ir([self.repo], [s])
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["source"], "opt_out_none")
        self.assertFalse(af["configured"])
        self.assertEqual(af["status"], "UNFILTERED")
        self.assertIn("opt-out", af["warning"])
        oids = {c["oid"] for fd in ir["feed"] for c in fd.get("commit_list", [])}
        self.assertIn(self.c_ext, oids)

    def test_env_list_unchanged_from_rc4(self):
        s = _sess("A", str(self.repo), E_NOW - 900)
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "upstream@oss.example"}):
            ir = self._ir([self.repo], [s])
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["source"], "env")
        self.assertEqual(af["allow_patterns"], 1)
        self.assertTrue(af["configured"])
        oids = {c["oid"] for fd in ir["feed"] for c in fd.get("commit_list", [])}
        self.assertIn(self.c_ext, oids)
        self.assertNotIn(self.c_dev, oids)

    def test_no_repo_fetched_is_not_applicable_and_quiet(self):
        # Nothing reaches a filter decision, so the IR (and the committed demo page) must not depend on the
        # machine's git identity.
        for env in ({}, {"GIT_AUTHOR_EMAIL": "me@x.example"}):
            with mock.patch.dict(os.environ, env):
                ir = J.build_observatory_ir(sessions=[], commits=[], episodes=[], repo_map={}, harvest_stats={},
                                            discover_repos=False, compute_survival=False)
            af = ir["totals"]["author_filter"]
            self.assertEqual((af["source"], af["status"], af["warning"]), ("no_repos", "NOT_APPLICABLE", None))

    def test_env_cache_key_is_not_rc4s(self):
        # Review r2 M2: rc5 changed which author fields match (an address is required), so an rc4 commit-cache
        # entry (key tag `fmt2`) must never be reused: the key is versioned and differs from rc4's.
        from tokenblame.harvesters import IncrementalCache
        cache = IncrementalCache(self.tmp / "c.sqlite")
        seen = []
        orig = cache.get_repo_commits
        cache.get_repo_commits = lambda root, key: (seen.append(key), orig(root, key))[1]
        try:
            J._fetch_repo_commits_cached(str(self.repo), "Projects", "own", cache, author_allow=["a@x.example"])
        finally:
            cache.close()
        self.assertTrue(seen)
        self.assertFalse(seen[0].endswith(":" + _rc4_commit_cache_tag(["a@x.example"])), seen)


@unittest.skipUnless(HAVE_GIT, "git required")
class DADoctor(_Iso):
    def test_doctor_unconfigured_warns(self):
        from tokenblame.hooks import run_doctor
        rep = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")
        af = rep["author_filter"]
        self.assertEqual(af["source"], "unconfigured")
        self.assertEqual(af["status"], "UNFILTERED")
        self.assertTrue(any("UNCONFIGURED" in w for w in rep["warnings"]))
        self.assertNotIn("@", json.dumps(af))  # counts only

    def test_doctor_env_and_auto(self):
        from tokenblame.hooks import run_doctor
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "a@x.example,b@x.example"}):
            af = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")["author_filter"]
        self.assertEqual((af["source"], af["allow_patterns"], af["status"]), ("env", 2, "FILTERED"))
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_EMAIL": "me@x.example"}):
            rep = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")
        self.assertEqual(rep["author_filter"]["source"], "git_config_auto")
        self.assertEqual(rep["warnings"], [])

    def test_doctor_reads_git_identity_without_a_git_subprocess(self):
        # test_review_r2 "suspicion 1": doctor never spawns git. The identity comes from the config FILES git
        # itself would read for the global scope (GIT_CONFIG_GLOBAL, else ~/.gitconfig and XDG git/config).
        import subprocess as sp
        from tokenblame.hooks import run_doctor
        boom = AssertionError("git called")
        # review r1 M1: like the build (git runs without inherited GIT_* variables), GIT_CONFIG_GLOBAL is ignored
        Path(os.environ["GIT_CONFIG_GLOBAL"]).write_text("[user]\n\temail = foreign@x.example\n", encoding="utf-8")
        with mock.patch.object(sp, "run", side_effect=boom), mock.patch.object(sp, "Popen", side_effect=boom):
            af = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")["author_filter"]
        self.assertEqual(af["source"], "unconfigured")
        (self.home / ".gitconfig").write_text("[core]\n\tx = 1\n[user]\n\tname = Me\n\temail = Me@X.example\n",
                                              encoding="utf-8")
        with mock.patch.object(sp, "run", side_effect=boom), mock.patch.object(sp, "Popen", side_effect=boom):
            af = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")["author_filter"]
        self.assertEqual((af["source"], af["status"], af["allow_patterns"]), ("git_config_auto", "FILTERED", 1))
        (self.home / ".gitconfig").write_text('[user]\n  email = "two@x.example"\n', encoding="utf-8")
        with mock.patch.object(sp, "run", side_effect=boom), mock.patch.object(sp, "Popen", side_effect=boom):
            af = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")["author_filter"]
        self.assertEqual(af["source"], "git_config_auto")
        (self.home / ".gitconfig").write_text("[user]\n  name = only-a-name\n", encoding="utf-8")
        with mock.patch.object(sp, "run", side_effect=boom), mock.patch.object(sp, "Popen", side_effect=boom):
            af = run_doctor(home_dir=self.home, out_dir=self.tmp / "out")["author_filter"]
        self.assertEqual(af["source"], "unconfigured")

    def test_doctor_cli_text_is_loud(self):
        from tokenblame import cli
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["doctor", "--home-dir", str(self.home), "--out-dir", str(self.tmp / "out")])
        self.assertIn("UNCONFIGURED", buf.getvalue())
        buf = io.StringIO()
        with redirect_stdout(buf):
            cli.main(["doctor", "--json", "--home-dir", str(self.home), "--out-dir", str(self.tmp / "out")])
        self.assertEqual(json.loads(buf.getvalue())["author_filter"]["source"], "unconfigured")


# =============================================================================================
# D-B: hub cwd -> one repo OUTSIDE the cwd
# =============================================================================================
class DBOutsideVote(unittest.TestCase):
    """Pure vote function: `own` is the cwd's own resolution, `repo_of` maps a path to its deepest repo."""
    REPOS = ("/w/x", "/w/y", "/hub")

    def _repo_of(self, p):
        best = None
        for r in self.REPOS:
            if p == r or p.startswith(r + "/"):
                if best is None or len(r) > len(best):
                    best = r
        return best

    def _v(self, counts, base="/hub", own="/hub"):
        return J.infer_outside_repo(base, own, counts, self._repo_of)

    def test_unambiguous_outside_repo_wins(self):
        self.assertEqual(self._v({"/w/x/a.py": 5, "/w/x/b.py": 2, "/hub/notes.md": 1}), "/w/x")

    def test_home_cwd_without_own_repo(self):
        self.assertEqual(self._v({"/w/x/a.py": 4}, base="/home", own=None), "/w/x")

    def test_tie_abstains(self):
        self.assertIsNone(self._v({"/w/x/a.py": 3, "/w/y/a.py": 3}))
        self.assertIsNone(self._v({"/w/x/a.py": 4, "/hub/a.md": 4}))

    def test_threshold_boundaries(self):
        k = J.HUB_OUTSIDE_MIN_SHARE  # 0.6
        self.assertEqual(k, 0.6)
        # just below: 5 of 9 = 0.556
        self.assertIsNone(self._v({"/w/x/a.py": 5, "/w/y/a.py": 2, "/hub/a.md": 2}))
        # at: 6 of 10 = 0.6 -> wins
        self.assertEqual(self._v({"/w/x/a.py": 6, "/w/y/a.py": 2, "/hub/a.md": 2}), "/w/x")
        # just above: 7 of 10
        self.assertEqual(self._v({"/w/x/a.py": 7, "/w/y/a.py": 1, "/hub/a.md": 2}), "/w/x")

    def test_min_votes(self):
        self.assertEqual(J.HUB_OUTSIDE_MIN_VOTES, 3)
        self.assertIsNone(self._v({"/w/x/a.py": 2}))
        self.assertEqual(self._v({"/w/x/a.py": 3}), "/w/x")

    def test_no_repo_paths_count_against(self):
        # 4 votes in /w/x, 4 paths in no repo (/tmp scratch, agent config): 0.5 < 0.6 -> abstain (fail closed)
        self.assertIsNone(self._v({"/w/x/a.py": 4, "/tmp/s.txt": 2, "/etc/z": 2}))

    def test_own_repo_is_never_a_target(self):
        self.assertIsNone(self._v({"/hub/a.py": 9}))
        # cwd below its own repo root: paths elsewhere in the same repo vote for it
        self.assertIsNone(self._v({"/hub/sub2/a.py": 9}, base="/hub/sub", own="/hub"))

    def test_temp_repo_never_a_target(self):
        self.REPOS = ("/w/x", "/tmp/fixture")
        self.assertIsNone(J.infer_outside_repo("/hub", None, {"/tmp/fixture/a.py": 9}, self._repo_of,
                                               temp_prefixes=("/tmp",)))

    def test_agent_config_repo_never_a_target(self):
        # rc5 narrowing (#339 follow-up): ~/.claude, ~/.codex, ~/.gemini never absorb a session; their paths vote
        # "none" (fail closed), so a split with them can also not hand the session to another repo.
        self.REPOS = ("/w/x", "/home/.claude")
        self.assertIsNone(J.infer_outside_repo("/home", None, {"/home/.claude/skills/a.md": 9}, self._repo_of,
                                               excluded_prefixes=("/home/.claude",)))
        self.assertIsNone(J.infer_outside_repo("/home", None, {"/home/.claude/a.md": 5, "/w/x/a.py": 4},
                                               self._repo_of, excluded_prefixes=("/home/.claude",)))


@unittest.skipUnless(HAVE_GIT, "git required")
class DBOutsideJoin(_Iso):
    """D-B applies only to a HUB cwd: one inside no git work tree (spec: "sessions started in a hub folder")."""

    def setUp(self):
        super().setUp()
        self.hub = self.tmp / "hub"  # a plain directory, not a repo
        self.hub.mkdir()
        (self.hub / "readme.md").write_text("notes\n", encoding="utf-8")
        self.x = _mk_repo(self.tmp / "work" / "x")
        self.cx = _commit(self.x, "a.py", E_NOW - 600)
        self.y = _mk_repo(self.tmp / "work" / "y")
        self.cy = _commit(self.y, "b.py", E_NOW - 700)
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "none"

    def _ir(self, sessions, temp_prefixes=("/nonexistent-temp-root",)):
        # The fixtures live under the OS temp dir, which the real prefixes exclude as targets (see the last test).
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover), \
                mock.patch.object(J, "TEMP_PATH_PREFIXES", temp_prefixes):
            return J.build_observatory_ir(sessions=sessions, commits=[], episodes=[],
                                          repo_map=dict(getattr(self, "repo_map", {})), harvest_stats={},
                                          discover_repos=True, compute_survival=False)

    def test_temp_fixture_repo_is_never_a_target_with_real_prefixes(self):
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 5, str(self.hub / "readme.md"): 1}
        prefixes = J.TEMP_PATH_PREFIXES + (os.path.realpath(tempfile.gettempdir()),)
        self._ir([s], temp_prefixes=prefixes)
        self.assertIsNone(s.canonical_repo_root)

    def test_repo_cwd_pointing_into_another_repo_does_not_move(self):
        # A session started inside a git work tree is not a hub session, however many paths it has elsewhere.
        own = _mk_repo(self.tmp / "own")
        _commit(own, "o.py", E_NOW - 90000)
        self.repo_map = {str(own): ("Projects", "own")}
        s = _sess("A", str(own), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 9, str(own / "o.py"): 1}
        ir = self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(own))
        self.assertNotIn(self.cx, s.linked_oids)
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["outside_records_reassigned"], 0)
        # also below the repo root: a sub-directory of a work tree is still inside it
        sub = own / "sub"
        sub.mkdir()
        s2 = _sess("B", str(sub), E_NOW)
        s2.tool_path_counts = {str(self.x / "a.py"): 9}
        self._ir([s2])
        self.assertEqual(s2.canonical_repo_root, str(own))

    def test_hub_cwd_pointing_into_one_repo_moves(self):
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 5, str(self.hub / "readme.md"): 1}
        self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(self.x))
        self.assertIn(self.cx, s.linked_oids)

    def test_hub_cwd_pointing_into_agent_config_repo_does_not_move(self):
        cfg = _mk_repo(self.home / ".claude")
        _commit(cfg, "skills/s.md", E_NOW - 400)
        s = _sess("A", str(self.home), E_NOW)
        s.tool_path_counts = {str(cfg / "skills" / "s.md"): 9, str(cfg / "CLAUDE.md"): 3}
        ir = self._ir([s])
        self.assertIsNone(s.canonical_repo_root)
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["outside_records_reassigned"], 0)
        for d in (".codex", ".gemini"):
            r = _mk_repo(self.home / d)
            s3 = _sess("C" + d, str(self.home), E_NOW)
            s3.tool_path_counts = {str(r / "x.toml"): 9}
            self._ir([s3])
            self.assertIsNone(s3.canonical_repo_root, d)

    def test_unambiguous_resolves_outside_repo(self):
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 5, str(self.hub / "readme.md"): 1}
        ir = self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(self.x))
        self.assertIn(self.cx, s.linked_oids)
        hi = ir["totals"]["hub_cwd_inference"]
        self.assertEqual(hi["outside_records_reassigned"], 1)
        self.assertEqual(hi["outside_abstained"], 0)

    def test_tie_abstains_keeps_hub(self):
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 3, str(self.y / "b.py"): 3}
        ir = self._ir([s])
        self.assertIsNone(s.canonical_repo_root)
        self.assertNotIn(self.cx, s.linked_oids)
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["outside_abstained"], 1)

    def test_below_threshold_abstains(self):
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 5, str(self.y / "b.py"): 2, str(self.hub / "r.md"): 2}
        self._ir([s])
        self.assertIsNone(s.canonical_repo_root)

    def test_linked_worktree_target_is_the_main_repo_and_keeps_exact(self):
        # Real-data finding (U4 run 1): a target inside a linked worktree was registered as its own repo, so the
        # evidence resolver (which checks the live .git owner) turned EXACT evidence there into no_repo
        # (EXACT 967 -> 899). The target must be the canonical (main) repo, as for a cwd.
        from tokenblame.schema import CommitEvidence
        wt = self.tmp / "work" / "x-wt"
        _git(self.x, "worktree", "add", "-q", "-b", "feat", str(wt))
        c_wt = _commit(wt, "w.py", E_NOW - 300)
        s = _sess("A", str(self.hub), E_NOW)
        s.session_start_epoch, s.session_end_epoch = E_NOW - 3600, E_NOW
        s.tool_path_counts = {str(wt / "w.py"): 6}
        s.commit_evidence = [CommitEvidence(oid_token=c_wt, is_full_oid=True, evidence_kind="full_oid",
                                            evidence_cwd=str(wt), call_epoch=E_NOW - 310, result_epoch=E_NOW - 290)]
        self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(self.x))
        self.assertIn(c_wt, s.exact_oids)

    def test_nested_rule_still_wins_first(self):
        inner = _mk_repo(self.hub / "inner")
        ci = _commit(inner, "i.py", E_NOW - 500)
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(inner / "i.py"): 3, str(self.x / "a.py"): 2}
        self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(inner))
        self.assertIn(ci, s.linked_oids)


# =============================================================================================
# D-C: SHA_META session start = first request
# =============================================================================================
@unittest.skipUnless(HAVE_GIT, "git required")
class DCShaMetaStart(_Iso):
    def setUp(self):
        super().setUp()
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "none"
        self.repo = _mk_repo(self.tmp / "r")
        _commit(self.repo, "base.txt", E_NOW - 90000)
        # authored inside the session: after its first request (E_NOW-3600), before its last (E_NOW)
        self.mid = _commit(self.repo, "mid.txt", E_NOW - 1800)

    def _ir(self, sessions):
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=sessions, commits=[], episodes=[],
                                          repo_map={str(self.repo): ("Projects", "r")}, harvest_stats={},
                                          discover_repos=True, compute_survival=False)

    def test_start_helper_prefers_first_request(self):
        s = _sess("A", str(self.repo), E_NOW)
        self.assertEqual(J.session_start_epoch(s), E_NOW)  # fallback: timestamp
        s.note_request(E_NOW - 3600, _iso(E_NOW - 3600))
        self.assertEqual(J.session_start_epoch(s), E_NOW - 3600)
        # Z-suffixed and naive forms go through the same parser as `timestamp`
        s.first_request_ts = "2026-12-01T09:00:00.000Z"
        self.assertEqual(J.session_start_epoch(s), E_NOW - 3600)
        s.first_request_ts = "2026-12-01T09:00:00"
        self.assertEqual(J.session_start_epoch(s), E_NOW - 3600)

    def test_sha_authored_after_first_request_is_linked(self):
        s = _sess("A", str(self.repo), E_NOW, git_sha=self.mid)
        s.note_request(E_NOW - 3600, _iso(E_NOW - 3600))
        ir = self._ir([s])
        self.assertIn(self.mid, s.linked_oids)
        self.assertEqual(s.causality_tier, "GIT_SHA_META")
        self.assertGreaterEqual(ir["totals"]["commit_stage_counts"]["SHA_META"], 1)

    def test_sha_before_first_request_stays_a_base(self):
        s = _sess("A", str(self.repo), E_NOW, git_sha=self.mid)
        s.note_request(E_NOW - 600, _iso(E_NOW - 600))  # the commit predates the first request
        self._ir([s])
        self.assertNotEqual(s.causality_tier, "GIT_SHA_META")
        self.assertNotIn(self.mid, s.linked_oids)


# =============================================================================================
# D-D: LICENSE / NOTICE / version
# =============================================================================================
class DDLicenseRelease(unittest.TestCase):
    def test_license_terms_verbatim_and_no_placeholder(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertNotIn("[yyyy]", text)
        self.assertNotIn("[name of copyright owner]", text)
        self.assertTrue(text.startswith("\n                                 Apache License\n"))
        self.assertIn("Version 2.0, January 2004", text)
        end = "   END OF TERMS AND CONDITIONS\n"
        self.assertTrue(text.endswith(end), "LICENSE ends at the end of the terms")
        import hashlib
        # sha256 of the Apache-2.0 text through END OF TERMS AND CONDITIONS as shipped at 6b93d26
        self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(), TERMS_SHA256)

    def test_notice_names_holder(self):
        self.assertIn("Copyright 2026 espressolee", (ROOT / "NOTICE").read_text(encoding="utf-8"))

    def test_version_rc5(self):
        from tokenblame import __version__
        self.assertEqual(__version__, "3.1.0")


# Pinned from `git show 6b93d26:LICENSE`, cut after "END OF TERMS AND CONDITIONS\n" (harness/license_terms_sha.py).
TERMS_SHA256 = "0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594"


# =============================================================================================
# Codex cross-review round 1 (339/codex_review/REVIEW.md, sha 3aebf9ca): each finding as a red-first claim.
# =============================================================================================
@unittest.skipUnless(HAVE_GIT, "git required")
class ReviewR1Symlinks(_Iso):
    """B1 (agent-config exclusion bypassed by a symlink alias) and M4 (a symlink cwd into a work tree treated as
    a hub)."""

    def setUp(self):
        super().setUp()
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "none"
        self.x = _mk_repo(self.tmp / "work" / "x")
        self.cx = _commit(self.x, "a.py", E_NOW - 600)

    def _ir(self, sessions, repo_map=None):
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover), \
                mock.patch.object(J, "TEMP_PATH_PREFIXES", ("/nonexistent-temp-root",)):
            return J.build_observatory_ir(sessions=sessions, commits=[], episodes=[], repo_map=repo_map or {},
                                          harvest_stats={}, discover_repos=True, compute_survival=False)

    def test_B1_nested_pass_alias_into_claude_does_not_move(self):
        cfg = _mk_repo(self.home / ".claude")
        _commit(cfg, "a.py", E_NOW - 400)
        (self.home / "alias").symlink_to(cfg)
        s = _sess("A", str(self.home), E_NOW)
        s.tool_path_counts = {str(self.home / "alias" / "a.py"): 9}
        ir = self._ir([s])
        self.assertIsNone(s.canonical_repo_root)
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["records_reassigned"], 0)

    def test_B1_outside_pass_alias_into_codex_does_not_move(self):
        cfg = _mk_repo(self.home / ".codex")
        _commit(cfg, "c.toml", E_NOW - 400)
        hub = self.tmp / "hub"
        hub.mkdir()
        alias = self.tmp / "cfg-alias"
        alias.symlink_to(cfg)
        s = _sess("A", str(hub), E_NOW)
        s.tool_path_counts = {str(alias / "c.toml"): 9}
        ir = self._ir([s])
        self.assertIsNone(s.canonical_repo_root)
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["outside_records_reassigned"], 0)

    def test_B1_alias_into_gemini_also_split_votes_fail_closed(self):
        cfg = _mk_repo(self.home / ".gemini")
        hub = self.tmp / "hub"
        hub.mkdir()
        alias = self.tmp / "g-alias"
        alias.symlink_to(cfg)
        s = _sess("A", str(hub), E_NOW)
        # 6 alias votes (agent config -> "none") + 4 for x: x has 0.4 < 0.6 -> abstain
        s.tool_path_counts = {str(alias / "settings.json"): 6, str(self.x / "a.py"): 4}
        self._ir([s])
        self.assertIsNone(s.canonical_repo_root)

    def test_M4_symlink_cwd_into_a_work_tree_is_not_a_hub(self):
        own = _mk_repo(self.tmp / "own")
        _commit(own, "o.py", E_NOW - 90000)
        (own / "sub").mkdir()
        cwd_alias = self.tmp / "cwd-alias"
        cwd_alias.symlink_to(own / "sub")
        s = _sess("A", str(cwd_alias), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 9}
        ir = self._ir([s])
        self.assertNotEqual(s.canonical_repo_root, str(self.x))
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["outside_records_reassigned"], 0)

    def test_real_hub_still_moves_with_aliases_present(self):
        # guard: the fix must not stop a genuine hub -> repo move
        hub = self.tmp / "hub"
        hub.mkdir()
        s = _sess("A", str(hub), E_NOW)
        s.tool_path_counts = {str(self.x / "a.py"): 9}
        self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(self.x))


@unittest.skipUnless(HAVE_GIT, "git required")
class ReviewR1AuthorFilter(_Iso):
    """M1 (foreign git environment), M2 (author field without `@`), M3 (baseline commits bypass the filter)."""

    def setUp(self):
        super().setUp()
        self.r = _mk_repo(self.tmp / "r", email="dev@example.com")
        self.c_dev = _commit(self.r, "dev.txt", E_NOW - 3000)
        self.c_up = _commit(self.r, "up.txt", E_NOW - 2000, author=("Upstream", "upstream@oss.example"))
        self.f = _mk_repo(self.tmp / "foreign", email="upstream@oss.example")

    def _ir(self, sess, commits=(), repo_map=None):
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=sess, commits=list(commits), episodes=[],
                                          repo_map=repo_map or {str(self.r): ("Projects", "r")}, harvest_stats={},
                                          discover_repos=True, compute_survival=False)

    def _feed(self, ir):
        return {c["oid"] for fd in ir["feed"] for c in fd.get("commit_list", [])}

    def test_M1_foreign_GIT_DIR_does_not_supply_the_identity(self):
        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.f / ".git")}):
            pats, src = C.resolve_author_allow(str(self.r))
            ir = self._ir([_sess("A", str(self.r), E_NOW - 900)])
        self.assertEqual(src, "git_config_auto")
        self.assertIn("dev@example.com", pats)
        self.assertNotIn("upstream@oss.example", pats)
        self.assertNotIn(self.c_up, self._feed(ir))

    def test_M1_injected_git_config_env_is_ignored(self):
        bare = _mk_repo(self.tmp / "bare", email=None)
        foreign_cfg = self.tmp / "foreign.gitconfig"
        foreign_cfg.write_text("[user]\n\temail = upstream@oss.example\n", encoding="utf-8")
        for env in ({"GIT_CONFIG_GLOBAL": str(foreign_cfg)},
                    {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "user.email",
                     "GIT_CONFIG_VALUE_0": "upstream@oss.example"},
                    {"GIT_CONFIG_PARAMETERS": "'user.email'='upstream@oss.example'"}):
            with mock.patch.dict(os.environ, env):
                self.assertEqual(C.resolve_author_allow(str(bare)), ([], "unconfigured"), env)

    def test_M1_GIT_AUTHOR_EMAIL_is_still_honoured(self):
        bare = _mk_repo(self.tmp / "bare", email=None)
        with mock.patch.dict(os.environ, {"GIT_AUTHOR_EMAIL": "me@x.example"}):
            pats, src = C.resolve_author_allow(str(bare))
        self.assertEqual((src, pats[0]), ("git_config_auto", "me@x.example"))

    def test_M2_author_field_without_at_never_matches(self):
        self.assertFalse(J.author_matches("Other", "other.invalid", ["*.invalid"]))
        self.assertFalse(J.author_matches("Other", "localhost", ["*localhost*"]))
        self.assertTrue(J.author_matches("Bot", "axiom@local", list(C.DEFAULT_LOCAL_BOT_AUTHORS)))
        c_bad = _commit(self.r, "bad.txt", E_NOW - 1500, author=("Other", "other.invalid"))
        got = {c["oid"]: c for c in J._fetch_repo_commits_cached(str(self.r), "Projects", "r", None,
                                                                 author_allow=["dev@example.com"])}
        self.assertNotIn(c_bad, got)
        self.assertIn(self.c_dev, got)

    def test_M3_baseline_commit_by_another_author_is_dropped(self):
        base = {"oid": self.c_up, "short_oid": self.c_up[:8], "day": _iso(E_NOW - 2000)[:10],
                "epoch_sec": E_NOW - 2000, "clock_ts": _iso(E_NOW - 2000), "lanes": ["Projects"], "repos": ["r"],
                "repo_root": str(self.r), "subject": "up"}
        s = _sess("A", str(self.r), E_NOW - 900)
        ir = self._ir([s], commits=[base])
        self.assertNotIn(self.c_up, self._feed(ir))
        self.assertNotIn(self.c_up, s.linked_oids)
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["status"], af["warning"]), ("FILTERED", None))
        self.assertEqual(af["baseline_dropped_by_author"], 1)

    def test_M3_unverifiable_baseline_commit_is_not_silent(self):
        ghost = "ab" * 20
        base = {"oid": ghost, "short_oid": ghost[:8], "day": _iso(E_NOW - 2000)[:10], "epoch_sec": E_NOW - 2000,
                "clock_ts": _iso(E_NOW - 2000), "lanes": ["Projects"], "repos": ["gone"], "repo_root": None,
                "subject": "baseline"}
        ir = self._ir([_sess("A", str(self.r), E_NOW - 900)], commits=[base])
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["status"], "PARTIAL")
        self.assertIn("baseline", af["warning"])
        self.assertEqual(af["unfiltered_baseline_commits"], 1)
        from tokenblame import cli
        self.assertIn("!!", cli.author_filter_line(ir["totals"]))
        self.assertIn("baseline", R.render_observatory_html(ir, view_mode="workbench"))


@unittest.skipUnless(HAVE_GIT, "git required")
class ReviewR2Reopened(_Iso):
    """Codex re-review (REVIEW_R1.md): M2 on a warm rc4 commit cache; M3 with zero readable repos."""

    def setUp(self):
        super().setUp()
        self.r = _mk_repo(self.tmp / "r", email="dev@example.com")
        self.c_dev = _commit(self.r, "dev.txt", E_NOW - 3000)

    def test_M2_warm_rc4_cache_entry_matches_a_cold_fetch(self):
        from tokenblame.harvesters import IncrementalCache
        c_bad = _commit(self.r, "bad.txt", E_NOW - 1500, author=("Other", "other.invalid"))
        allow = ["dev@example.com"]
        cold = {c["oid"]: c for c in J._fetch_repo_commits_cached(str(self.r), "Projects", "r", None,
                                                                  author_allow=allow)}
        self.assertNotIn(c_bad, cold)
        # what rc4 wrote for this repo: the same rows plus the malformed author, kept as a local bot by `*.invalid`
        rc4_rows = list(cold.values()) + [dict(next(iter(cold.values())), oid=c_bad, short_oid=c_bad[:8],
                                               author_kind="bot", subject="bad.txt")]
        head, _wt = J._probe_one_repo(str(self.r))
        cache = IncrementalCache(self.tmp / "c.sqlite")
        try:
            cache.put_repo_commits(str(self.r), f"{head}:{_rc4_commit_cache_tag(allow)}", rc4_rows)
            warm = {c["oid"]: c for c in J._fetch_repo_commits_cached(str(self.r), "Projects", "r", cache,
                                                                      author_allow=allow)}
        finally:
            cache.close()
        self.assertEqual(set(warm), set(cold))
        self.assertEqual({o: c.get("author_kind") for o, c in warm.items()},
                         {o: c.get("author_kind") for o, c in cold.items()})

    def _baseline(self, oid, root):
        return {"oid": oid, "short_oid": oid[:8], "day": _iso(E_NOW - 2000)[:10], "epoch_sec": E_NOW - 2000,
                "clock_ts": _iso(E_NOW - 2000), "lanes": ["Projects"], "repos": ["gone"], "repo_root": root,
                "subject": "baseline"}

    def _ir_missing_checkout(self):
        gone = str(self.tmp / "unmounted-checkout")
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=[_sess("A", gone, E_NOW - 900)], commits=[self._baseline("cd" * 20, gone)],
                                          episodes=[], repo_map={gone: ("Projects", "gone")}, harvest_stats={},
                                          discover_repos=True, compute_survival=False)

    def test_M3_zero_readable_repos_with_env_filter_is_partial(self):
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "dev@example.com"}):
            ir = self._ir_missing_checkout()
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["source"], af["status"]), ("env", "PARTIAL"))
        self.assertIn("UNVERIFIED", af["warning"] or "")
        self.assertEqual(af["unfiltered_baseline_commits"], 1)
        from tokenblame import cli
        self.assertIn("!!", cli.author_filter_line(ir["totals"]))
        for view in ("workbench", "public"):
            self.assertIn("UNVERIFIED", R.render_observatory_html(ir, view_mode=view), view)

    def test_M3_zero_readable_repos_unset_is_unconfigured(self):
        ir = self._ir_missing_checkout()
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["source"], af["status"]), ("unconfigured", "UNFILTERED"))
        self.assertIn("UNCONFIGURED", af["warning"] or "")
        self.assertIn("baseline", af["warning"] or "")
        self.assertEqual(af["unfiltered_baseline_commits"], 1)

    def test_M3_no_retained_commits_stays_not_applicable(self):
        # guard: nothing was attributed, so nothing to warn about (the empty demo / empty build case)
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            ir = J.build_observatory_ir(sessions=[], commits=[], episodes=[], repo_map={}, harvest_stats={},
                                        discover_repos=True, compute_survival=False)
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["source"], af["status"], af["warning"]), ("no_repos", "NOT_APPLICABLE", None))

    def test_M3_caller_classified_baseline_counts_as_verified(self):
        # A commit list produced by the same filtered fetch (author_kind owner/bot) is already author-checked;
        # git-worklog's loader never sets author_kind, so its rows stay unverified.
        b = dict(self._baseline("ef" * 20, None), author_kind="owner")
        ir = J.build_observatory_ir(sessions=[], commits=[b], episodes=[], repo_map={}, harvest_stats={},
                                    discover_repos=False, compute_survival=False)
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["status"], af["warning"], af["unfiltered_baseline_commits"]),
                         ("NOT_APPLICABLE", None, 0))


@unittest.skipUnless(HAVE_GIT, "git required")
class ReviewR3EnumerationFailure(_Iso):
    """Codex re-review R2-1 (REVIEW_R2.md): the fmt3 migration forces every repo through a fresh `git log`; a
    timeout / git error there must not look like a successfully empty repo (FILTERED, no warning)."""

    def setUp(self):
        super().setUp()
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "dev@example.com"
        self.r = _mk_repo(self.tmp / "r", email="dev@example.com")
        self.c_own = _commit(self.r, "own.py", E_NOW - 2000)
        self.db = self.tmp / "cache.sqlite"

    def _seed_rc4_cache(self):
        # what rc4 wrote for this unchanged repo (fmt2 key): one owner commit
        from tokenblame.harvesters import IncrementalCache
        rows = J._fetch_repo_commits_cached(str(self.r), "Projects", "r", None, author_allow=["dev@example.com"])
        self.assertEqual([c["oid"] for c in rows], [self.c_own])
        head, _wt = J._probe_one_repo(str(self.r))
        cache = IncrementalCache(self.db)
        try:
            cache.put_repo_commits(str(self.r), f"{head}:{_rc4_commit_cache_tag(['dev@example.com'])}", rows)
        finally:
            cache.close()

    def _ir(self, fail_on=None):
        orig = J._git_run

        def failing(cmd, **kw):
            if fail_on and fail_on in cmd:
                raise subprocess.TimeoutExpired(cmd, 8)
            return orig(cmd, **kw)

        with mock.patch.object(J, "_git_run", side_effect=failing), \
                mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=[], commits=[], episodes=[],
                                          repo_map={str(self.r): ("Projects", "r")}, harvest_stats={},
                                          discover_repos=True, compute_survival=False, cache_db=self.db)

    def _assert_partial(self, ir, n=1):
        from tokenblame import cli
        af = ir["totals"]["author_filter"]
        self.assertEqual(af["status"], "PARTIAL", af)
        self.assertIn("UNVERIFIED", af["warning"] or "")
        self.assertIn("could not be enumerated", af["warning"] or "")
        self.assertEqual(af["enumeration_failed_repos"], n)
        self.assertIn("!!", cli.author_filter_line(ir["totals"]))
        for view in ("workbench", "public"):
            self.assertIn("could not be enumerated", R.render_observatory_html(ir, view_mode=view), view)

    def test_R3_failed_fmt3_refetch_of_an_fmt2_backed_repo_is_partial(self):
        self._seed_rc4_cache()
        ir = self._ir(fail_on="log")
        self._assert_partial(ir)

    def test_R3_probe_timeout_is_partial_not_silently_skipped(self):
        ir = self._ir(fail_on="rev-parse")
        self._assert_partial(ir)

    def test_R3_doctor_reports_the_last_build_partial(self):
        from tokenblame import changes
        from tokenblame.hooks import run_doctor
        ir = self._ir(fail_on="log")
        out = self.tmp / "out"
        out.mkdir()
        changes.record_build(out, ir)
        rep = run_doctor(home_dir=self.home, out_dir=out)
        lb = rep["last_build_author_filter"]
        self.assertEqual(lb["status"], "PARTIAL")
        self.assertTrue(any("could not be enumerated" in w for w in rep["warnings"]), rep["warnings"])

    def test_R3_guard_successful_empty_repo_stays_filtered(self):
        empty = _mk_repo(self.tmp / "old", email="dev@example.com")
        _commit(empty, "ancient.py", 1704067200)  # 2024-01-01: outside the window -> a successful empty result
        self.r = empty
        ir = self._ir()
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["status"], af["warning"], af["enumeration_failed_repos"]), ("FILTERED", None, 0))
        self.assertEqual(ir["totals"]["commits"], 0)

    def test_R3_guard_failure_is_not_cached_and_recovers(self):
        self._seed_rc4_cache()
        self._ir(fail_on="log")
        ir = self._ir()
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["status"], af["enumeration_failed_repos"]), ("FILTERED", 0))
        self.assertEqual(ir["totals"]["commits"], 1)


@unittest.skipUnless(HAVE_GIT, "git required")
class ReviewR4ProbeFailures(_Iso):
    """Codex R3 review (REVIEW_R3.md): probe failures that still read as 'no HEAD' or as a complete probe."""

    def setUp(self):
        super().setUp()
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "dev@example.com"
        self.r = _mk_repo(self.tmp / "r", email="dev@example.com")
        self.c_own = _commit(self.r, "own.py", E_NOW - 2000)
        self.db = self.tmp / "cache.sqlite"

    def _ir(self, fault=None, repo=None):
        """fault: (marker words, kind) with kind 'timeout' or 'nonzero'; a git call containing every marker fails."""
        orig = J._git_run

        def faulty(cmd, **kw):
            if fault and all(m in cmd for m in fault[0]):
                if fault[1] == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 3)
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to read objects: Permission denied\n")
            return orig(cmd, **kw)

        root = str(repo or self.r)
        with mock.patch.object(J, "_git_run", side_effect=faulty), \
                mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=[], commits=[], episodes=[], repo_map={root: ("Projects", "r")},
                                          harvest_stats={}, discover_repos=True, compute_survival=False,
                                          cache_db=self.db)

    def _assert_failed(self, ir, label=""):
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["status"], af["enumeration_failed_repos"]), ("PARTIAL", 1), (label, af))
        self.assertIn("could not be enumerated", af["warning"] or "", label)

    def test_A_nonzero_head_probe_with_fatal_error_is_a_failure(self):
        self._assert_failed(self._ir((("rev-parse", "HEAD"), "nonzero")))

    def test_A_guard_genuinely_unborn_repo_still_reads_as_empty(self):
        unborn = self.tmp / "unborn"
        unborn.mkdir()
        _git(unborn, "init", "-q", "-b", "main")
        ir = self._ir(repo=unborn)
        af = ir["totals"]["author_filter"]
        self.assertEqual((af["status"], af["enumeration_failed_repos"], af["warning"]), ("FILTERED", 0, None))
        self.assertEqual(ir["totals"]["commits"], 0)

    def test_A_guard_plain_directory_is_not_a_failure(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        af = self._ir(repo=plain)["totals"]["author_filter"]
        self.assertEqual((af["status"], af["enumeration_failed_repos"]), ("FILTERED", 0))

    def test_B_worktree_and_ref_list_failures_are_enumeration_failures(self):
        for markers in (("worktree", "list"), ("for-each-ref",)):
            for kind in ("timeout", "nonzero"):
                with self.subTest(markers=markers, kind=kind):
                    self._assert_failed(self._ir((markers, kind)), f"{markers}/{kind}")

    def test_C_ref_list_timeout_does_not_reuse_a_stale_branch_cache(self):
        first = self._ir()
        self.assertEqual(first["totals"]["commits"], 1)
        _git(self.r, "checkout", "-q", "-b", "feature")
        c_feat = _commit(self.r, "feat.py", E_NOW - 1000)
        _git(self.r, "checkout", "-q", "main")
        stale = self._ir((("for-each-ref",), "timeout"))
        self._assert_failed(stale, "ref-list timeout after a branch change")
        fresh = self._ir()
        oids = {c["oid"] for fd in fresh["feed"] for c in fd.get("commit_list", [])}
        self.assertIn(c_feat, oids)
        self.assertEqual(fresh["totals"]["author_filter"]["enumeration_failed_repos"], 0)

    def test_minor_failed_enumeration_is_partial_in_every_author_mode(self):
        # REVIEW_R3 MINOR: with the opt-out (or unconfigured) a failed repo left the status UNFILTERED. The status
        # says PARTIAL; the author mode stays in `source` (opt_out_none) and in the warning text.
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "none"}):
            af = self._ir((("log", "--branches"), "timeout"))["totals"]["author_filter"]
        self.assertEqual((af["source"], af["status"], af["enumeration_failed_repos"]), ("opt_out_none", "PARTIAL", 1))
        self.assertIn("UNFILTERED", af["warning"])


@unittest.skipUnless(HAVE_GIT, "git required")
class ReviewR1NestedPassScope(_Iso):
    """m2: rc4's nested rule (D3) moves a session at a work-tree root into a nested repo. Reproduced; kept as
    rc4 behaviour (the hub-only condition scopes the new outside pass, D-B). This test pins it."""

    def test_m2_nested_rule_from_a_work_tree_root_is_unchanged_rc4_behaviour(self):
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "none"
        root = _mk_repo(self.tmp / "root")
        _commit(root, "r.md", E_NOW - 90000)
        inner = _mk_repo(root / "inner")
        _commit(inner, "i.py", E_NOW - 500)
        s = _sess("A", str(root), E_NOW)
        s.tool_path_counts = {str(inner / "i.py"): 9}
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover), \
                mock.patch.object(J, "TEMP_PATH_PREFIXES", ("/nonexistent-temp-root",)):
            J.build_observatory_ir(sessions=[s], commits=[], episodes=[], repo_map={str(root): ("Projects", "root")},
                                   harvest_stats={}, discover_repos=True, compute_survival=False)
        self.assertEqual(s.canonical_repo_root, str(inner))


if __name__ == "__main__":
    unittest.main()
