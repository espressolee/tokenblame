"""#330 v3-complete: red-first tests for the four defects found by the 2-year worklog audit.

D1  commit fetch: `%an/%ae` allow-list (owner + local bots) and an author-time `since` guard.
D2  every clone of a commit is indexed for SHA_META / TIME_WINDOW (not only the scalar `repo_root`).
D3  hub cwd: the nested repo is inferred from tool-call paths; observatory.html reports current-head survival,
    pending_unmerged_lines, outcome-source wiring and fails closed when 0 episodes are loaded.
D4  first/last request timestamps per model-day record; stats-cache.json overcount stated; survival by repo type.

Fixtures are synthetic (placeholder names, temp-dir git repos); no real data is read.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tokenblame import config as C
from tokenblame import harvesters as H
from tokenblame import joiner as J
from tokenblame import render as R
from tokenblame.schema import SessionRecord, TokenBuckets

from test_attribution_v3_props import (  # noqa: E402  (tests/ is on sys.path under unittest discover)
    cl_assistant, cx_fn_call, cx_meta, cx_tokens, cx_turn, cx_exec_call, js_exec, write_jsonl,
)

HAVE_GIT = shutil.which("git") is not None
E_NOW = 1796119200.0  # 2026-12-01T10:00:00Z


def _git(repo: Path, *args: str, env_extra: dict | None = None) -> str:
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    env.update({"GIT_CONFIG_NOSYSTEM": "1"})
    if env_extra:
        env.update(env_extra)
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _mk_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Dev")
    _git(root, "config", "user.email", "dev@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    return root


def _commit(root: Path, name: str, ep: float, author=("Dev", "dev@example.com"), committer_ep: float | None = None) -> str:
    (root / name).write_text(name + "\n", encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", name, env_extra={
        "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
        "GIT_COMMITTER_NAME": author[0], "GIT_COMMITTER_EMAIL": author[1],
        "GIT_AUTHOR_DATE": f"{int(ep)} +0000",
        "GIT_COMMITTER_DATE": f"{int(committer_ep if committer_ep is not None else ep)} +0000"})
    return _git(root, "rev-parse", "HEAD")


def _sess(sid: str, cwd: str, ep: float, **kw) -> SessionRecord:
    import datetime as dt
    ts = dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).isoformat()
    s = SessionRecord(session_id=sid, provider="claude", model="claude-opus-4-5", status="MEASURED",
                      bucket_fidelity="4_bucket", day=ts[:10], timestamp=ts, epoch_sec=ep, cwd=cwd, request_count=3,
                      buckets=TokenBuckets(uncached_input=1000, visible_output=500), **kw)
    return s


def _identity_discover(repo_map, scan_roots=None, extra_paths=None, **_kw):
    return dict(repo_map)


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = Path(os.path.realpath(self._td.name))
        self._env = mock.patch.dict(os.environ, {"TOKENBLAME_DIR": str(self.tmp / "tbdata")})
        self._env.start()
        self.addCleanup(self._env.stop)
        for k in ("TOKENBLAME_AUTHOR_ALLOW", "TOKENBLAME_BOT_AUTHORS", "TOKENBLAME_REPO_TYPES"):
            os.environ.pop(k, None)
        # rc5 (D-A): an UNSET allow-list now means per-repo git-config auto-discovery (the developer's own global
        # user.email would then decide these fixtures). These tests mean "no author filter" (the D1 tests pass
        # their allow-list explicitly), so they say so with the explicit opt-out word.
        os.environ["TOKENBLAME_AUTHOR_ALLOW"] = "none"


# =============================================================================================
# D1: author allow-list + author-time since guard
# =============================================================================================
@unittest.skipUnless(HAVE_GIT, "git required")
class D1AuthorFilter(_Tmp):
    def setUp(self):
        super().setUp()
        self.repo = _mk_repo(self.tmp / "oss")
        self.c_dev = _commit(self.repo, "dev.txt", E_NOW - 3000)
        self.c_bot = _commit(self.repo, "bot.txt", E_NOW - 2000, author=("Axiom", "axiom@local"))
        self.c_ext = _commit(self.repo, "ext.txt", E_NOW - 1000, author=("Upstream Person", "upstream@oss.example"))
        # rebased upstream commit: authored 2025-01-15, committed 2026-11-30 (passes git's committer --since)
        self.c_old = _commit(self.repo, "old.txt", 1736899200, author=("Dev", "dev@example.com"),
                             committer_ep=E_NOW - 86400)

    def _fetch(self, cache=None, allow=None):
        return J._fetch_repo_commits_cached(str(self.repo), "Projects", "oss", cache, since="2025-10-01",
                                            author_allow=allow)

    def test_author_matches_email_glob_only(self):
        pats = ["dev@example.com", "*@local", "*builder*"]
        self.assertTrue(J.author_matches("Dev", "DEV@example.com", pats))
        self.assertTrue(J.author_matches("Axiom", "axiom@local", pats))
        self.assertTrue(J.author_matches("x", "builder@users.noreply.github.com", pats))
        self.assertFalse(J.author_matches("Upstream Person", "upstream@oss.example", pats))
        self.assertFalse(J.author_matches("", "", pats))

    def test_author_name_is_never_an_identity(self):
        # rc3 (owner review): a wildcard that matches the owner's NAME must not capture someone else's commits
        # made under that name; the identity is the author email (the name is free text anyone can set).
        self.assertFalse(J.author_matches("Builder", "someone-else@other.example", ["*builder*"]))
        self.assertFalse(J.author_matches("Builder", "", ["builder"]))
        self.assertFalse(J.author_matches("dev", "dev2@x.example", ["dev"]))

    def test_name_alias_commit_is_dropped_by_the_fetch(self):
        c_alias = _commit(self.repo, "alias.txt", E_NOW - 500, author=("Dev", "someone-else@other.example"))
        oids = {c["oid"] for c in self._fetch(allow=["*dev*"])}
        self.assertNotIn(c_alias, oids)
        self.assertIn(self.c_dev, oids)  # dev@example.com matches *dev* by email

    def test_allow_list_drops_external_keeps_owner_and_bots(self):
        oids = {c["oid"] for c in self._fetch(allow=["dev@example.com"])}
        self.assertIn(self.c_dev, oids)
        self.assertIn(self.c_bot, oids)  # default local-bot pattern *@local
        self.assertNotIn(self.c_ext, oids)

    def test_since_guard_uses_author_time(self):
        for allow in (None, ["dev@example.com"]):
            oids = {c["oid"] for c in self._fetch(allow=allow)}
            self.assertNotIn(self.c_old, oids, allow)

    def test_unconfigured_keeps_external_but_classifies_it(self):
        got = {c["oid"]: c for c in self._fetch(allow=None)}
        self.assertIn(self.c_ext, got)
        self.assertEqual(got[self.c_bot]["author_kind"], "bot")
        self.assertNotIn("author_email", got[self.c_ext])  # no raw identities in the IR

    def test_cache_key_changes_with_allow_list(self):
        from tokenblame.harvesters import IncrementalCache
        cache = IncrementalCache(self.tmp / "c.sqlite")
        try:
            first = {c["oid"] for c in self._fetch(cache=cache, allow=None)}
            second = {c["oid"] for c in self._fetch(cache=cache, allow=["dev@example.com"])}
        finally:
            cache.close()
        self.assertIn(self.c_ext, first)
        self.assertNotIn(self.c_ext, second)

    def test_external_commit_not_window_linked_when_configured(self):
        s = _sess("A", str(self.repo), E_NOW - 900)
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover), \
                mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "dev@example.com"}):
            ir = J.build_observatory_ir(sessions=[s], commits=[], episodes=[],
                                        repo_map={str(self.repo): ("Projects", "oss")}, harvest_stats={},
                                        discover_repos=True, compute_survival=False)
        self.assertNotIn(self.c_ext, s.linked_oids)
        self.assertIn(self.c_bot, s.linked_oids)
        af = ir["totals"]["author_filter"]
        self.assertTrue(af["configured"])
        self.assertNotIn("dev@example.com", json.dumps(ir))  # the allow-list itself never lands in the IR

    def test_config_reader(self):
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": " A@x , B "}):
            self.assertEqual(C.author_allow(), ["a@x", "b"])
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "none"}):
            self.assertEqual(C.author_allow(), [])
        self.assertIn("*@local", C.bot_authors())


# =============================================================================================
# D2: every clone indexed
# =============================================================================================
@unittest.skipUnless(HAVE_GIT, "git required")
class D2MultiClone(_Tmp):
    def setUp(self):
        super().setUp()
        self.a = _mk_repo(self.tmp / "a-original")
        self.x = _commit(self.a, "x.txt", E_NOW - 600)
        self.b = self.tmp / "z-clone"
        subprocess.run(["git", "clone", "-q", str(self.a), str(self.b)], check=True, capture_output=True)

    def _ir(self, order, sessions):
        rm = {str(p): ("Projects", p.name) for p in order}
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=sessions, commits=[], episodes=[], repo_map=rm,
                                          harvest_stats={}, discover_repos=True, compute_survival=False)

    def test_window_tier_in_either_clone_and_either_order(self):
        for order in ([self.a, self.b], [self.b, self.a]):
            for cwd in (self.a, self.b):
                s = _sess("S", str(cwd), E_NOW)
                self._ir(order, [s])
                self.assertIn(self.x, s.linked_oids, (order, cwd))
                self.assertEqual(s.causality_tier, "TIME_WINDOW_HEURISTIC", (order, cwd))

    def test_sha_meta_prefix_in_second_clone(self):
        for order in ([self.a, self.b], [self.b, self.a]):
            s = _sess("S", str(self.b), E_NOW + 600, git_sha=self.x[:8])
            s.timestamp = "2026-12-01T09:00:00+00:00"  # session started before the commit
            self._ir(order, [s])
            self.assertIn(self.x, s.linked_oids, order)

    def test_repo_root_scalar_is_deterministic(self):
        roots = []
        for order in ([self.a, self.b], [self.b, self.a]):
            ir = self._ir(order, [])
            c = next(c for fd in ir["feed"] for c in fd.get("commit_list", []) if c["oid"] == self.x)
            roots.append((c["repo_root"], tuple(c.get("repo_roots") or ())))
        self.assertEqual(roots[0], roots[1])
        self.assertEqual(set(roots[0][1]), {str(self.a), str(self.b)})

    def test_shareable_ir_drops_clone_paths(self):
        from tokenblame.redact import build_shareable_ir
        ir = self._ir([self.a, self.b], [])
        self.assertIn(str(self.b), json.dumps(ir))
        s = json.dumps(build_shareable_ir(ir))
        self.assertNotIn(str(self.a), s)
        self.assertNotIn(str(self.b), s)


# =============================================================================================
# D3: hub cwd -> nested repo from tool-call paths
# =============================================================================================
class D3HubInferencePure(unittest.TestCase):
    def test_majority_nested_repo_wins(self):
        repos = {"/h", "/h/inner", "/h/other"}
        got = J.infer_hub_repo("/h", {"/h/inner/a.py": 3, "/h/x.md": 1, "/etc/hosts": 9}, repos.__contains__)
        self.assertEqual(got, "/h/inner")

    def test_no_majority_keeps_base(self):
        repos = {"/h", "/h/inner", "/h/other"}
        self.assertIsNone(J.infer_hub_repo("/h", {"/h/inner/a.py": 1, "/h/other/b.py": 1}, repos.__contains__))
        self.assertIsNone(J.infer_hub_repo("/h", {"/h/inner/a.py": 1, "/h/x.md": 1}, repos.__contains__))
        self.assertIsNone(J.infer_hub_repo("/h", {}, repos.__contains__))

    def test_deepest_repo_counts(self):
        repos = {"/h", "/h/inner", "/h/inner/sub"}
        self.assertEqual(J.infer_hub_repo("/h", {"/h/inner/sub/a.py": 2, "/h/inner/b.py": 1}, repos.__contains__),
                         "/h/inner/sub")

    def test_non_repo_hub(self):
        repos = {"/lanes/l1"}
        self.assertEqual(J.infer_hub_repo("/lanes", {"/lanes/l1/f.py": 1}, repos.__contains__), "/lanes/l1")


class D3HarvestToolPaths(_Tmp):
    def test_claude_tool_paths_cache_only(self):
        rows = [cl_assistant("2026-12-01T10:00:00.000Z", "r1", "t1", "cd /h/inner && pytest -q", cwd="/h"),
                cl_assistant("2026-12-01T10:00:01.000Z", "r2", "t2", "git -C /h/inner2 log -1", cwd="/h"),
                cl_assistant("2026-12-01T10:00:02.000Z", "r3", "t3", "", cwd="/h", name="Edit")]
        rows[2]["message"]["content"][0]["input"] = {"file_path": "/h/inner/a.py", "old_string": "x", "new_string": "y"}
        recs = H.parse_claude_jsonl(write_jsonl(self.tmp / "s.jsonl", rows))
        self.assertTrue(recs)
        tp = recs[0].tool_path_counts
        self.assertGreaterEqual(tp.get("/h/inner", 0), 1)
        self.assertEqual(tp.get("/h/inner2"), 1)
        self.assertEqual(tp.get("/h/inner/a.py"), 1)
        self.assertNotIn("tool_path_counts", recs[0].to_dict())
        back = H._cache_dict_to_record(H._record_to_cache_dict(recs[0]))
        self.assertEqual(back.tool_path_counts, tp)

    def test_codex_workdir_paths(self):
        rows = [cx_meta("2026-12-01T10:00:00.000Z", cwd="/h"), cx_turn("2026-12-01T10:00:00.000Z", cwd="/h"),
                cx_fn_call("2026-12-01T10:00:01.000Z", "c1", "shell", {"command": ["ls"], "workdir": "/h/inner"}),
                cx_exec_call("2026-12-01T10:00:02.000Z", "c2", js_exec("make", workdir="/h/inner")),
                cx_tokens("2026-12-01T10:00:03.000Z")]
        recs = H.parse_codex_rollout(write_jsonl(self.tmp / "rollout-x.jsonl", rows))
        self.assertEqual(recs[0].tool_path_counts.get("/h/inner"), 2)

    def test_parser_revision_bumped(self):
        self.assertEqual(H.PARSER_REVISION, "v3.1")


@unittest.skipUnless(HAVE_GIT, "git required")
class D3HubJoin(_Tmp):
    def setUp(self):
        super().setUp()
        self.hub = _mk_repo(self.tmp / "hub")
        _commit(self.hub, "readme.md", E_NOW - 90000)
        self.inner = _mk_repo(self.hub / "inner")
        self.ci = _commit(self.inner, "a.py", E_NOW - 600)

    def _ir(self, sessions):
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover):
            return J.build_observatory_ir(sessions=sessions, commits=[], episodes=[],
                                          repo_map={str(self.hub): ("Projects", "hub")}, harvest_stats={},
                                          discover_repos=True, compute_survival=False)

    def test_hub_session_links_nested_repo_commit(self):
        s = _sess("A", str(self.hub), E_NOW)
        s.tool_path_counts = {str(self.inner / "a.py"): 3, str(self.hub / "readme.md"): 1}
        ir = self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(self.inner))
        self.assertIn(self.ci, s.linked_oids)
        self.assertEqual(ir["totals"]["hub_cwd_inference"]["records_reassigned"], 1)

    def test_no_tool_paths_keeps_hub(self):
        s = _sess("A", str(self.hub), E_NOW)
        self._ir([s])
        self.assertEqual(s.canonical_repo_root, str(self.hub))
        self.assertNotIn(self.ci, s.linked_oids)


class D3ObservatoryHonesty(unittest.TestCase):
    def _html(self, totals_patch: dict, burden=None, view="workbench") -> str:
        ir = R_minimal_ir()
        ir["totals"].update(totals_patch)
        if burden is not None:
            ir["burden_episodes"] = burden
        return R.render_observatory_html(ir, view_mode=view)

    def test_current_head_and_pending_next_to_t30(self):
        dur = {"commit_survival_pct": 99.96, "line_survival_30d_pct": 49.93, "sampled_30d_added_lines": 158119,
               "sampled_30d_surviving_lines": 78948, "pending_unmerged_lines": 250646, "pending_unmerged_commits": 200,
               "cohorts": {"t30d": {"retention_pct": 99.12, "surviving_lines": 49289, "added_lines": 49725,
                                    "matured_commits": 36, "not_yet_commits": 0}}}
        html = self._html({"durability": dur})
        self.assertIn("t+30d snapshot: 99.12%", html)
        self.assertIn("current-head 30d: 49.93% (78,948/158,119 lines)", html)
        self.assertIn("pending_unmerged_lines 250,646", html)

    def test_zero_episodes_fail_closed(self):
        html = self._html({"episodes": 0, "outcome_sources": {
            "episodes": {"env": "TOKENBLAME_WL_ROOT", "wired": False, "loaded": 0},
            "handoffs": {"env": "TOKENBLAME_WB_ROOT", "wired": True, "loaded": 12}}}, burden=[])
        self.assertIn("UNWIRED / UNMEASURED (0 episodes loaded)", html)
        self.assertNotIn("No high-burden episodes detected", html)
        self.assertIn("TOKENBLAME_WL_ROOT", html)
        self.assertIn("TOKENBLAME_WB_ROOT", html)

    def test_loaded_episodes_without_burden_still_says_none_detected(self):
        html = self._html({"episodes": 5}, burden=[])
        self.assertIn("No high-burden episodes detected", html)

    def test_outcome_sources_helper(self):
        from tokenblame.cli import outcome_sources
        with tempfile.TemporaryDirectory() as wb:
            got = outcome_sources(None, Path(wb), [], [{"x": 1}] * 3)
        self.assertFalse(outcome_sources(None, Path("/nonexistent-wb-root"), [], [])["handoffs"]["wired"])
        self.assertEqual(got["episodes"], {"env": "TOKENBLAME_WL_ROOT", "wired": False, "loaded": 0})
        self.assertEqual(got["handoffs"], {"env": "TOKENBLAME_WB_ROOT", "wired": True, "loaded": 3})


def R_minimal_ir() -> dict:
    """Smallest IR render_html accepts (built by the joiner from nothing)."""
    ir = J.build_observatory_ir(sessions=[], commits=[], episodes=[], repo_map={}, harvest_stats={},
                                discover_repos=False, compute_survival=False)
    return ir


# =============================================================================================
# D4: first/last request timestamps, stats-cache calibration, survival by repo type
# =============================================================================================
class D4RequestTimestamps(_Tmp):
    def test_codex_midnight_split_keeps_first_and_last(self):
        os.environ["TOKENBLAME_TZ"] = "UTC"
        rows = [cx_meta("2026-12-01T23:50:00.000Z"), cx_turn("2026-12-01T23:50:00.000Z"),
                cx_tokens("2026-12-01T23:50:00.000Z", 1), cx_tokens("2026-12-01T23:58:00.000Z", 2),
                cx_tokens("2026-12-02T00:10:00.000Z", 3), cx_tokens("2026-12-02T01:00:00.000Z", 4)]
        try:
            recs = sorted(H.parse_codex_rollout(write_jsonl(self.tmp / "rollout-m.jsonl", rows)), key=lambda r: r.day)
        finally:
            os.environ.pop("TOKENBLAME_TZ", None)
        self.assertEqual([r.day for r in recs], ["2026-12-01", "2026-12-02"])
        d1, d2 = (r.to_dict() for r in recs)
        self.assertTrue(d1["first_request_ts"].startswith("2026-12-01T23:50"), d1["first_request_ts"])
        self.assertTrue(d1["last_request_ts"].startswith("2026-12-01T23:58"), d1["last_request_ts"])
        self.assertTrue(d2["first_request_ts"].startswith("2026-12-02T00:10"), d2["first_request_ts"])
        self.assertTrue(d2["last_request_ts"].startswith("2026-12-02T01:00"), d2["last_request_ts"])
        self.assertEqual(d2["timestamp"], d2["last_request_ts"])  # legacy field unchanged

    def test_claude_first_request(self):
        os.environ["TOKENBLAME_TZ"] = "UTC"
        rows = [cl_assistant("2026-12-01T23:55:00.000Z", "r1", "t1", "ls"),
                cl_assistant("2026-12-02T00:05:00.000Z", "r2", "t2", "ls"),
                cl_assistant("2026-12-02T02:00:00.000Z", "r3", "t3", "ls")]
        try:
            recs = sorted(H.parse_claude_jsonl(write_jsonl(self.tmp / "c.jsonl", rows)), key=lambda r: r.day)
        finally:
            os.environ.pop("TOKENBLAME_TZ", None)
        d2 = recs[-1].to_dict()
        self.assertTrue(d2["first_request_ts"].startswith("2026-12-02T00:05"), d2)
        self.assertTrue(d2["last_request_ts"].startswith("2026-12-02T02:00"), d2)
        back = H._cache_dict_to_record(H._record_to_cache_dict(recs[-1]))
        self.assertEqual(back.to_dict()["first_request_ts"], d2["first_request_ts"])


class D4StatsCacheCalibration(_Tmp):
    def _sc(self, days: dict[str, int]) -> Path:
        p = self.tmp / "stats-cache.json"
        p.write_text(json.dumps({"version": 2, "dailyModelTokens": [
            {"date": d, "tokensByModel": {"claude-x": n // 2, "claude-y": n - n // 2}} for d, n in days.items()]}))
        return p

    def test_ratio_over_overlap_days_only(self):
        from tokenblame.calibration import stats_cache_calibration
        sc = self._sc({"2026-09-01": 1650, "2026-09-02": 1700, "2026-07-01": 9999})
        sess = [_sess("a", "/w", E_NOW), _sess("b", "/w", E_NOW)]
        sess[0].day, sess[1].day = "2026-09-01", "2026-09-02"
        sess[0].buckets = TokenBuckets(uncached_input=1000)
        sess[1].buckets = TokenBuckets(cached_read=1000)
        cal = stats_cache_calibration(sc, sess)
        self.assertEqual(cal["status"], "MEASURED")
        self.assertEqual(cal["overlap_days"], 2)
        self.assertEqual(cal["stats_cache_tokens"], 3350)
        self.assertEqual(cal["transcript_tokens"], 2000)
        self.assertAlmostEqual(cal["ratio"], 1.675, places=3)
        self.assertEqual(cal["stats_cache_only_days"], 1)
        self.assertEqual(cal["by_month"]["2026-09"]["ratio"], 1.675)

    def test_missing_or_bad_file_unmeasured(self):
        from tokenblame.calibration import stats_cache_calibration
        self.assertEqual(stats_cache_calibration(self.tmp / "nope.json", [])["status"], "UNMEASURED")
        bad = self.tmp / "bad.json"
        bad.write_text("{")
        self.assertEqual(stats_cache_calibration(bad, [])["status"], "UNMEASURED")

    def test_rendered(self):
        ir = R_minimal_ir()
        ir["totals"]["claude_stats_cache_calibration"] = {"status": "MEASURED", "ratio": 1.66, "overlap_days": 40,
                                                          "stats_cache_tokens": 166, "transcript_tokens": 100}
        html = R.render_observatory_html(ir, view_mode="workbench")
        self.assertIn("stats-cache.json overcounts 1.66x", html)


class D4SurvivalByRepoType(_Tmp):
    def test_classify(self):
        self.assertEqual(J.classify_repo_type("/r/axiom", bot_share=0.9, doc_share=0.0), "bot_state")
        self.assertEqual(J.classify_repo_type("/r/wiki", bot_share=0.0, doc_share=0.95), "static_docs")
        self.assertEqual(J.classify_repo_type("/r/tool", bot_share=0.1, doc_share=0.2), "software")
        with mock.patch.dict(os.environ, {"TOKENBLAME_REPO_TYPES": "tool=static_docs"}):
            self.assertEqual(J.classify_repo_type("/r/tool", bot_share=0.1, doc_share=0.2), "static_docs")

    def test_stratify(self):
        per_repo = {"/r/axiom": (70695, 1048), "/r/wiki": (34553, 34530), "/r/tool": (8742, 3251)}
        types = {"/r/axiom": "bot_state", "/r/wiki": "static_docs", "/r/tool": "software"}
        st = J.stratify_line_survival(per_repo, types)
        self.assertEqual(st["software"], {"repos": 1, "added_lines": 8742, "surviving_lines": 3251, "pct": 37.19})
        self.assertEqual(st["bot_state"]["pct"], 1.48)
        self.assertEqual(st["static_docs"]["repos"], 1)

    def test_rendered(self):
        ir = R_minimal_ir()
        ir["totals"]["durability"]["line_survival_30d_by_repo_type"] = {
            "software": {"repos": 1, "added_lines": 8742, "surviving_lines": 3251, "pct": 37.19}}
        html = R.render_observatory_html(ir, view_mode="workbench")
        self.assertIn("by repo type: software 37.19% (3,251/8,742)", html)


# =============================================================================================
# D5 (found by the visual audit): forked Codex rollouts replay the parent's history (token_count events and
# tool calls, re-stamped with the fork time); it must not be counted again in the fork.
# =============================================================================================
class D5CodexForkReplay(_Tmp):
    OID = "f1e2d3c4b5a60718293a4b5c6d7e8f9012345678"

    def _rows(self, forked: bool):
        from test_attribution_v3_props import cx_exec_out, gen3_item, GEN3_HEADER
        t_fork = "2026-12-01T10:00:00.000Z"
        rep = "2026-12-01T10:00:00.001Z"
        meta = cx_meta(t_fork, sid="fork-1", **({"forked_from_id": "parent-1"} if forked else {}))
        replay = [cx_turn(rep), cx_tokens(rep, 5), cx_tokens(rep, 7),
                  cx_exec_call(rep, "c-old", js_exec("git commit -m parent")),
                  cx_exec_out(rep, "c-old", [GEN3_HEADER, gen3_item(f"[main {self.OID[:7]}] parent")]),
                  cx_tokens(rep, 9)]
        own = [cx_turn("2026-12-01T10:01:00.000Z"), cx_tokens("2026-12-01T10:01:30.000Z", 1)]
        return [meta] + replay + own

    def test_fork_counts_only_its_own_turns(self):
        recs = H.parse_codex_rollout(write_jsonl(self.tmp / "rollout-fork.jsonl", self._rows(True)))
        self.assertEqual(sum(r.request_count for r in recs), 1)
        self.assertEqual(sum(r.buckets.generated_output for r in recs), 10)
        self.assertEqual([e for r in recs for e in r.commit_evidence], [])
        self.assertEqual(recs[0].evidence_diag.get("codex_fork_replay_lines"), 6)
        self.assertIn(":01:30", recs[0].first_request_ts)  # the fork's own first turn, not the replay time

    def test_unforked_rollout_with_same_lines_counts_everything(self):
        recs = H.parse_codex_rollout(write_jsonl(self.tmp / "rollout-plain.jsonl", self._rows(False)))
        self.assertEqual(sum(r.request_count for r in recs), 4)


# =============================================================================================
# rc2: the reader330d subset v3 does not supersede: the opt-in legacy receipt fallback (stdout_oid rows).
# Fix 1: two distinct stdout OIDs sharing a 7-hex prefix are never EXACT. Fix 2: a non-canonical provider or a
# stdout_oid row from `git-hook` is rejected; a rejected row still vetoes another session's credit.
# =============================================================================================
class Rc2LegacyReaderSubset(_Tmp):
    REPO = "/w/legacy-repo"
    P1 = "abcdef1" + "1" * 33
    P2 = "abcdef1" + "2" * 33
    Q = "1234567" + "3" * 33

    def _commit(self, oid):
        import datetime as dt
        ep = E_NOW - 100
        return {"oid": oid, "short_oid": oid[:8], "day": "2026-12-01", "epoch_sec": ep, "committer_epoch": ep,
                "clock_ts": dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).isoformat(), "lanes": ["Projects"],
                "repos": ["legacy-repo"], "repo_root": self.REPO, "subject": "x"}

    def _rcpt(self, sid, oid, provider="claude"):
        return {"schema": "gwl-commit-provenance/1.0", "epoch_sec": E_NOW - 90, "commit_oid": oid,
                "author_epoch": int(E_NOW - 100), "committer_epoch": int(E_NOW - 100), "repo_root": self.REPO,
                "worktree_path": self.REPO, "provider": provider, "session_id": sid, "oid_source": "stdout_oid",
                "ambiguous": False}

    def _legacy(self, prov, sids=("A", "B")):
        sessions = [_sess(s, self.REPO, E_NOW) for s in sids]
        with mock.patch.object(J, "TEMP_PATH_PREFIXES", ()):
            ir = J.build_observatory_ir(
                sessions=sessions, commits=[self._commit(o) for o in (self.P1, self.P2, self.Q)], episodes=[],
                repo_map={self.REPO: ("Projects", "legacy-repo")}, harvest_stats={}, provenance_records=prov,
                discover_repos=False, compute_survival=False, legacy_receipt_fallback=True,
                legacy_cutover_epoch=E_NOW + 10_000)
        return ir["totals"]["transcript_attribution_diagnostics"]["legacy"]

    def test_prefix_collision_is_never_exact(self):
        lg = self._legacy([self._rcpt("A", self.P1), self._rcpt("A", self.P2)])
        self.assertEqual(lg["legacy_hook_exact"], 0)
        self.assertEqual(lg.get("rejected_stdout_prefix_collision"), 2)
        self.assertEqual(self._legacy([self._rcpt("A", self.P1), self._rcpt("A", self.Q)])["legacy_hook_exact"], 2)

    def test_provider_integrity(self):
        for bad in ("git-hook", "Claude", " claude", "", None):
            lg = self._legacy([self._rcpt("A", self.Q, provider=bad)])
            self.assertEqual(lg["legacy_hook_exact"], 0, bad)
        self.assertEqual(self._legacy([self._rcpt("A", self.Q, provider="codex")])["legacy_hook_exact"], 1)
        # an old recorder row without a provider field is not synthesized into a rejection
        no_field = self._rcpt("A", self.Q)
        del no_field["provider"]
        self.assertEqual(self._legacy([no_field])["legacy_hook_exact"], 1)

    def test_rejected_row_vetoes_other_session_only(self):
        self.assertEqual(self._legacy([self._rcpt("B", self.Q, provider="Claude"),
                                       self._rcpt("A", self.Q)])["legacy_hook_exact"], 0)
        self.assertEqual(self._legacy([self._rcpt("A", self.Q, provider="Claude"),
                                       self._rcpt("A", self.Q)])["legacy_hook_exact"], 1)


if __name__ == "__main__":
    unittest.main()
