"""v2.3 linkage: container-prefix hijack fix, configured PROTECTIVE_VERDICT, and the RESULT_FILE tier.

Protective paths, audit tokens, result roots and the report command are opt-in settings with no
default; with none of them set, attribution is unchanged. All paths are generic fixtures.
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

from tokenblame.config import matches_path_pattern
from tokenblame.joiner import (
    TIER_ATTRIBUTION,
    attribution_for_tier,
    build_observatory_ir,
    protective_basis,
    resolve_cwd_to_repo,
    select_result_files,
)
from tokenblame.redact import build_shareable_ir
from tokenblame.render import render_observatory_html
from tokenblame.schema import SessionRecord, TokenBuckets

NOW_EP = dt.datetime.fromisoformat("2026-11-26T12:00:00+09:00").timestamp()
R = "/home/dev/work/deliverables-20261209"
ROOTS = "/home/dev/work/deliverables-*"
REPO = "/home/dev/projects/demo-repo"
CONTROL = "/home/dev/.agents/control-bot"

_SETTINGS = ("TOKENBLAME_PROTECTIVE_PATHS", "TOKENBLAME_PROTECTIVE_TOKENS", "TOKENBLAME_RESULT_ROOTS",
             "TOKENBLAME_REPORT_COMMAND", "TOKENBLAME_CONTROL_PLANE_PATHS")


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _SETTINGS}
    env.update(extra)
    return env


def _sess(sid: str, cwd: str, out: int = 30_000, cands: list[dict] | None = None, **kw) -> SessionRecord:
    return SessionRecord(
        session_id=sid, provider="claude", model="claude-opus-5-5",
        status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
        timestamp="2026-11-26T12:00:00+09:00", epoch_sec=NOW_EP,
        cwd=cwd, buckets=TokenBuckets(visible_output=out), result_candidates=list(cands or []), **kw,
    )


def _git(repo: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                       env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})
    return p.stdout.strip()


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Dev")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "commit.gpgsign", "false")


def _ir(sessions, repo_map, **kw):
    return build_observatory_ir(sessions=sessions, commits=kw.pop("commits", []), episodes=kw.pop("episodes", []),
                                repo_map=repo_map, harvest_stats={}, discover_repos=False, **kw)


class TestPrefixHijack(unittest.TestCase):
    """A container repository must not shadow the real repository that lives below it."""

    def test_container_does_not_shadow_linked_worktree_under_workspaces(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            container = base / "container"
            _init_repo(container)
            main = base / "projects" / "app-repo"
            _init_repo(main)
            (main / "a.txt").write_text("x\n")
            _git(main, "add", ".")
            _git(main, "commit", "-q", "-m", "init")
            wt = container / "home" / "ws" / "workspaces" / "app-repo" / "wt1"
            wt.parent.mkdir(parents=True)
            _git(main, "worktree", "add", "-q", str(wt), "-b", "wt1")
            repo_map = {str(container): ("Projects", "container"), str(main): ("Projects", "app-repo")}
            root, _lane, name = resolve_cwd_to_repo(str(wt / "sub"), None, repo_map)
            self.assertEqual((root, name), (str(main), "app-repo"))

    def test_container_does_not_shadow_nested_real_repo(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            outer = base / "outer"
            _init_repo(outer)
            child = outer / "child-repo"
            _init_repo(child)
            (child / "deep").mkdir()
            root, _lane, name = resolve_cwd_to_repo(str(child / "deep"), None, {str(outer): ("Projects", "outer")})
            self.assertEqual((root, name), (str(child), "child-repo"))

    def test_deleted_workspace_under_container_uses_workspace_repo(self):
        repo_map = {"/home/dev/projects/container": ("Projects", "container"),
                    "/home/dev/projects/app-repo": ("Projects", "app-repo")}
        root, _lane, name = resolve_cwd_to_repo(
            "/home/dev/projects/container/home/ws/workspaces/app-repo/wt2", None, repo_map)
        self.assertEqual((root, name), ("/home/dev/projects/app-repo", "app-repo"))

    def test_container_itself_and_plain_subdir_still_resolve_to_container(self):
        with tempfile.TemporaryDirectory() as td:
            outer = Path(td).resolve() / "outer"
            _init_repo(outer)
            (outer / "notes").mkdir()
            repo_map = {str(outer): ("Projects", "outer")}
            self.assertEqual(resolve_cwd_to_repo(str(outer), None, repo_map)[0], str(outer))
            self.assertEqual(resolve_cwd_to_repo(str(outer / "notes"), None, repo_map)[0], str(outer))

    def test_transcript_full_oid_rebinds_session_from_container_prefix(self):
        container = "/home/dev/outer"
        real = "/home/dev/projects/app-repo"
        oid = "b" * 40
        s = _sess("s-hijack", container + "/deleted-worktree/src", transcript_oids=[oid])
        c = {"oid": oid, "short_oid": oid[:8], "day": "2026-11-26", "epoch_sec": NOW_EP + 60,
             "clock_ts": "2026-11-26T12:01:00+09:00", "lanes": ["Projects"], "repos": ["app-repo"],
             "repo_root": real, "subject": "feat"}
        _ir([s], {container: ("Projects", "outer"), real: ("Projects", "app-repo")}, commits=[c])
        self.assertEqual(s.canonical_repo_root, real)
        self.assertEqual(s.repo_name, "app-repo")
        self.assertIn(oid, s.linked_oids)
        self.assertEqual(s.causality_tier, "GIT_SHA_META")

    def test_exact_root_is_never_rebound_by_a_transcript_oid(self):
        other = "/home/dev/projects/other-repo"
        oid = "e" * 40
        s = _sess("s-exact", REPO, transcript_oids=[oid])
        c = {"oid": oid, "short_oid": oid[:8], "day": "2026-11-26", "epoch_sec": NOW_EP + 60,
             "clock_ts": "", "lanes": ["Projects"], "repos": ["other-repo"], "repo_root": other, "subject": "x"}
        _ir([s], {REPO: ("Projects", "demo-repo"), other: ("Projects", "other-repo")}, commits=[c])
        self.assertEqual(s.canonical_repo_root, REPO)
        self.assertNotIn(oid, s.linked_oids)


class TestPathPatterns(unittest.TestCase):
    def test_pattern_matches_path_or_any_ancestor(self):
        pats = ["/home/dev/.agents/control-*"]
        self.assertTrue(matches_path_pattern("/home/dev/.agents/control-bot/sub", pats))
        self.assertTrue(matches_path_pattern("/home/dev/.agents/control-bot", pats))
        self.assertFalse(matches_path_pattern("/home/dev/.agents/other", pats))
        self.assertFalse(matches_path_pattern("/home/dev/.agents/control-bot", []))
        self.assertFalse(matches_path_pattern(None, pats))

    def test_strictly_below_excludes_the_root_itself(self):
        self.assertTrue(matches_path_pattern(f"{R}/1/REPORT.md", [ROOTS], strictly_below=True))
        self.assertFalse(matches_path_pattern("/home/dev/work/deliverables-20261209", [ROOTS], strictly_below=True))


class TestProtectiveVerdict(unittest.TestCase):
    def _run(self, sessions, env):
        with mock.patch.dict(os.environ, env, clear=True):
            return _ir(sessions, {CONTROL: ("Projects", "control-bot"), REPO: ("Projects", "demo-repo")})

    def test_off_by_default_high_burn_stays_high_burn(self):
        s_ctl = _sess("s-ctl", CONTROL)
        s_rev = _sess("s-rev", REPO + "/out/sunset_review_20261205")
        self._run([s_ctl, s_rev], _clean_env())
        self.assertEqual(s_ctl.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertEqual(s_rev.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertIsNone(s_ctl.protective_basis)

    def test_configured_paths_and_tokens_are_protective_not_high_burn(self):
        s_ctl = _sess("s-ctl", CONTROL + "/sub")
        s_audit = _sess("s-audit", REPO + "/out/sunset_review_20261205")
        s_audit2 = _sess("s-audit2", REPO + "/claim-audit-codex")
        s_plain = _sess("s-plain", REPO + "/src")
        s_word = _sess("s-word", REPO + "/auditorium")
        ir = self._run([s_ctl, s_audit, s_audit2, s_plain, s_word],
                       _clean_env(TOKENBLAME_PROTECTIVE_PATHS="/home/dev/.agents/control-*",
                                  TOKENBLAME_PROTECTIVE_TOKENS="audit,review,reviewer,judge"))
        self.assertEqual(s_ctl.attribution, "PROTECTIVE_VERDICT")
        self.assertEqual(s_ctl.protective_basis, "CONFIGURED_PATH")
        self.assertEqual((s_audit.attribution, s_audit.protective_basis), ("PROTECTIVE_VERDICT", "AUDIT_PATH"))
        self.assertEqual(s_audit2.attribution, "PROTECTIVE_VERDICT")
        self.assertEqual(s_plain.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertEqual(s_word.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertEqual(sorted(r["session_id"] for r in ir["futile_burn"]), ["s-plain", "s-word"])
        ab = ir["totals"]["attribution_breakdown"]
        self.assertEqual(ab["PROTECTIVE_VERDICT"]["sessions"], 3)
        self.assertEqual(ab["HIGH_BURN_NO_COMMIT"]["sessions"], 2)
        self.assertEqual(sum(v["generated_output"] for v in ab.values()),
                         ir["totals"]["measured_buckets"]["generated_output"])
        rows = {r["session_id"]: r for d in ir["feed"] for r in d["session_list"]}
        self.assertEqual(rows["s-ctl"]["protective_basis"], "CONFIGURED_PATH")
        self.assertEqual(ir["models"][0]["protective_sessions"], 3)

    def test_low_burn_session_under_a_protective_path_is_not_relabelled(self):
        s = _sess("s-small", CONTROL, out=1_000)
        self._run([s], _clean_env(TOKENBLAME_PROTECTIVE_PATHS=CONTROL))
        self.assertEqual(s.attribution, "REPO_EXPLORATION")

    def test_protective_basis_helper_takes_explicit_settings(self):
        self.assertEqual(protective_basis(CONTROL, CONTROL, paths=[CONTROL], tokens=[]), "CONFIGURED_PATH")
        self.assertIsNone(protective_basis(CONTROL, CONTROL, paths=[], tokens=[]))


class TestResultFileSelection(unittest.TestCase):
    CANDS = [
        {"path": f"{R}/1/REPORT.md", "via": "write"},
        {"path": "/home/dev/projects/x/out/REPORT.md", "via": "write"},
        {"path": f"{R}/2/REPORT.md", "via": "report", "words": ["mytool", "send"], "opts": {"--type": "done"}},
        {"path": f"{R}/3/REPORT.md", "via": "report", "words": ["mytool", "send"], "opts": {"--type": "escalation"}},
        {"path": f"{R}/4/REPORT.md", "via": "report", "words": ["othertool"], "opts": {"--type": "done"}},
    ]

    def test_nothing_is_selected_without_a_results_root(self):
        self.assertEqual(select_result_files(self.CANDS, roots=[], report_command=["mytool", "send"]), [])

    def test_writes_under_a_root_link_report_claims_need_the_command(self):
        self.assertEqual(select_result_files(self.CANDS, roots=[ROOTS], report_command=[]), [f"{R}/1/REPORT.md"])
        self.assertEqual(
            select_result_files(self.CANDS, roots=[ROOTS], report_command=["mytool", "send", "--type", "done"]),
            [f"{R}/1/REPORT.md", f"{R}/2/REPORT.md"])
        self.assertEqual(
            select_result_files(self.CANDS, roots=[ROOTS], report_command=["mytool", "send", "--type=done"]),
            [f"{R}/1/REPORT.md", f"{R}/2/REPORT.md"])


class TestResultFileTier(unittest.TestCase):
    ENV = {"TOKENBLAME_RESULT_ROOTS": ROOTS}

    def _ir(self, sessions, env=None, **kw):
        with mock.patch.dict(os.environ, _clean_env(**(self.ENV if env is None else env)), clear=True):
            return _ir(sessions, {REPO: ("Projects", "demo-repo"), CONTROL: ("Projects", "control-bot")}, **kw)

    def test_stage_name_is_its_own_not_verified(self):
        self.assertEqual(TIER_ATTRIBUTION["RESULT_FILE"], "RESULT_FILE_OUTCOME")
        self.assertEqual(attribution_for_tier("RESULT_FILE"), "RESULT_FILE_OUTCOME")

    def test_high_burn_with_result_file_is_result_linked_without_stays_high_burn(self):
        rpt = f"{R}/271/REPORT.md"
        s_res = _sess("w-res", REPO + "/src", cands=[{"path": rpt, "via": "write"}])
        s_none = _sess("w-none", REPO + "/src")
        ir = self._ir([s_res, s_none])
        self.assertEqual((s_res.attribution, s_res.causality_tier), ("RESULT_FILE_OUTCOME", "RESULT_FILE"))
        self.assertNotEqual(s_res.attribution, "VERIFIED_OUTCOME")
        self.assertEqual((s_none.attribution, s_none.causality_tier), ("HIGH_BURN_NO_COMMIT", "NONE"))
        self.assertEqual([r["session_id"] for r in ir["futile_burn"]], ["w-none"])
        self.assertEqual(ir["totals"]["causality_breakdown"]["RESULT_FILE"], 1)
        ab = ir["totals"]["attribution_breakdown"]
        self.assertEqual(ab["RESULT_FILE_OUTCOME"]["sessions"], 1)
        self.assertEqual(ab["VERIFIED_OUTCOME"]["sessions"], 0)
        self.assertEqual(sum(v["generated_output"] for v in ab.values()),
                         ir["totals"]["measured_buckets"]["generated_output"])
        row = next(r for fd in ir["feed"] for r in fd["session_list"] if r["session_id"] == "w-res")
        self.assertEqual(row["result_files"], [rpt])
        self.assertEqual(ir["models"][0]["result_file_sessions"], 1)
        self.assertEqual(ir["repo_leaderboard"][0]["result_file_sessions"], 1)

    def test_without_the_setting_no_session_is_result_linked(self):
        s = _sess("w-res", REPO + "/src", cands=[{"path": f"{R}/1/REPORT.md", "via": "write"}])
        self._ir([s], env={})
        self.assertEqual((s.attribution, s.causality_tier), ("HIGH_BURN_NO_COMMIT", "NONE"))
        self.assertEqual(s.result_files, [])

    def test_non_git_and_low_burn_sessions_with_result_file_are_result_linked(self):
        s_ng = _sess("ng", f"{R}/189/work", cands=[{"path": f"{R}/189/REPORT.md", "via": "write"}])
        s_low = _sess("low", REPO, out=1_000, cands=[{"path": f"{R}/273/REPORT.md", "via": "write"}])
        self._ir([s_ng, s_low])
        self.assertEqual((s_ng.attribution, s_ng.causality_tier), ("RESULT_FILE_OUTCOME", "RESULT_FILE"))
        self.assertEqual((s_low.attribution, s_low.causality_tier), ("RESULT_FILE_OUTCOME", "RESULT_FILE"))

    def test_protective_keeps_its_category(self):
        s = _sess("ctl", CONTROL, cands=[{"path": f"{R}/188/REPORT.md", "via": "write"}])
        self._ir([s], env={**self.ENV, "TOKENBLAME_PROTECTIVE_PATHS": CONTROL})
        self.assertEqual((s.attribution, s.causality_tier), ("PROTECTIVE_VERDICT", "RESULT_FILE"))

    def test_commit_and_episode_tiers_take_precedence(self):
        s = _sess("ep", REPO, cands=[{"path": f"{R}/273/REPORT.md", "via": "write"}])
        self._ir([s], episodes=[{"episode_id": "e1", "line": "demo-repo", "day": "2026-11-26", "shas": [],
                                 "d3_reexplain": 0, "d3_corrections": 0, "d3_blocked_hours": 0, "oracle": "test"}])
        self.assertEqual((s.attribution, s.causality_tier), ("VERIFIED_OUTCOME", "EPISODE_DAY_MATCH"))

    def test_shareable_hides_result_paths_and_render_shows_tier(self):
        s = _sess("w", REPO, cands=[{"path": f"{R}/271/REPORT.md", "via": "write"}])
        ir = self._ir([s])
        html = render_observatory_html(ir)
        self.assertIn("RESULT_FILE", html)
        self.assertIn("Result File", html)
        sh = build_shareable_ir(ir, salt="t")
        text = json.dumps(sh)
        self.assertNotIn("deliverables-20261209", text)
        self.assertNotIn("/home/dev", text)
        row = next(r for fd in sh["feed"] for r in fd["session_list"])
        self.assertTrue(row["result_files"][0].startswith("rf-"))
        self.assertIn("Result File", render_observatory_html(sh))


if __name__ == "__main__":
    unittest.main()
