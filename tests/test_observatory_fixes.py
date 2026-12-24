"""Regression coverage for checkpoint exclusion, attribution and observatory metrics."""
import json
import os
import unittest
from unittest import mock

from tokenblame import harvesters as H, joiner as J, render as R, survival
from test_integrity import _commit_dict
from test_v3_complete import (
    E_NOW, HAVE_GIT, R_minimal_ir, _Tmp, _commit, _git, _identity_discover, _mk_repo, _sess,
)


class CheckpointTests(_Tmp):
    @unittest.skipUnless(HAVE_GIT, "git required")
    def test_only_public_refs_and_heads(self):
        repo = _mk_repo(self.tmp / "demo")
        real = _commit(repo, "real", E_NOW - 86400)
        root = str(repo)
        before = J._repo_cache_key(root, real, [real])
        extra = _git(repo, "commit-tree", "HEAD^{tree}", "-p", real, "-m",
                     f'Revert "real"\n\nThis reverts commit {real}.',
                     env_extra={"GIT_AUTHOR_DATE": f"{int(E_NOW)} +0000",
                                "GIT_COMMITTER_DATE": f"{int(E_NOW)} +0000"})
        _git(repo, "update-ref", "refs/tool-x/checkpoints/1", extra)
        commits = J._fetch_repo_commits_cached(root, "P", "demo", None)
        with self.subTest("enumeration"):
            self.assertEqual([c["oid"] for c in commits], [real])
        with self.subTest("cache"):
            self.assertEqual(before, J._repo_cache_key(root, real, [real]))
        with self.subTest("reverts"):
            self.assertEqual(survival.scan_repo_reverts(root, commits), {})
        _git(repo, "update-ref", "refs/heads/visible", extra)
        self.assertNotEqual(before, J._repo_cache_key(root, real, [real]))
        commits = J._fetch_repo_commits_cached(root, "P", "demo", None)
        self.assertEqual({c["oid"] for c in commits}, {real, extra})
        self.assertEqual(survival.scan_repo_reverts(root, commits), {real: extra})

    @unittest.skipUnless(HAVE_GIT, "git required")
    def test_refs_cache_and_window(self):
        repo = _mk_repo(self.tmp / "demo")
        real = _commit(repo, "real", E_NOW - 86400)
        before = J._repo_cache_key(str(repo), real, [real])
        env = {"GIT_AUTHOR_DATE": f"{int(E_NOW)} +0000", "GIT_COMMITTER_DATE": f"{int(E_NOW)} +0000"}
        for i in range(1, 4):
            ref = f"refs/orca/checkpoints/s1/turn-{i}"
            oid = _git(repo, "commit-tree", "HEAD^{tree}", "-p", real, "-m",
                       f"orca checkpoint ref={ref}", env_extra=env)
            _git(repo, "update-ref", ref, oid)
        s = _sess("hot", str(repo), E_NOW)
        s.buckets.visible_output = 30000
        with mock.patch.object(J, "discover_local_git_repos", side_effect=_identity_discover), \
                mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "dev@example.com"}):
            ir = J.build_observatory_ir([s], [], [], {str(repo): ("Projects", "demo")}, {},
                                        compute_survival=False)
        self.assertEqual(ir["totals"]["commits"], 1)
        self.assertEqual([c["oid"] for d in ir["feed"] for c in d["commit_list"]], [real])
        self.assertEqual(s.attribution, "HIGH_BURN_NO_COMMIT")
        self.assertEqual(before, J._repo_cache_key(str(repo), real, [real]))
        _git(repo, "update-ref", "refs/heads/also-visible", oid)
        self.assertNotEqual(before, J._repo_cache_key(str(repo), real, [real]))
        self.assertEqual([c["oid"] for c in J._fetch_repo_commits_cached(str(repo), "P", "demo", None)], [real])

    def test_baselines(self):
        subject = "orca checkpoint ref=refs/orca/checkpoints/s1/turn-1"
        oid = "a" * 40
        (self.tmp / "shareable").mkdir()
        (self.tmp / "shareable/ledger.json").write_text(json.dumps({
            "logical_commits": [{"full_oid": oid, "subject": subject}]}))
        self.assertEqual(J.load_git_worklog(self.tmp)[0], [])
        ir = J.build_observatory_ir([], [_commit_dict(oid, E_NOW, "/repo", subject)], [], {}, {},
                                    discover_repos=False, compute_survival=False)
        self.assertEqual(ir["totals"]["commits"], 0)


class AttributionTests(_Tmp):
    def test_historical_sha(self):
        repo = str(self.tmp)
        oid = "a" * 40
        s = _sess("reader", repo, E_NOW, transcript_oids=[oid])
        J.build_observatory_ir([s], [_commit_dict(oid, E_NOW - 31 * 86400, repo)], [],
                               {repo: ("Projects", "demo")}, {}, discover_repos=False, compute_survival=False)
        self.assertEqual(s.linked_oids, [])
        self.assertNotEqual(s.causality_tier, "GIT_SHA_META")

    def test_model_day_and_full_transcript(self):
        path = self.tmp / "conv/.system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        steps = [
            dict(step_index=1, model="first", created_at="2026-11-19T11:30:00Z", input_tokens=100),
            dict(step_index=2, created_at="2026-11-19T11:30:01Z", result="[main abc1234] one"),
            dict(step_index=3, model="second", created_at="2026-11-19T11:31:00Z", input_tokens=200),
            dict(step_index=4, created_at="2026-11-19T11:31:01Z"),
            dict(step_index=5, model="second", created_at="2026-12-20T11:31:00Z", input_tokens=200),
        ]
        path.write_text("".join(json.dumps(r) + "\n" for r in steps))
        steps[3]["result"] = "[main 1234abc] two"
        path.with_name("transcript_full.jsonl").write_text("".join(json.dumps(r) + "\n" for r in steps))
        self.assertEqual([s.transcript_oids for s in H.parse_antigravity_transcript(path)],
                         [["abc1234"], ["1234abc"], []])

    def test_distinct_sessions(self):
        cs = {str(i): {"epoch_sec": E_NOW} for i in range(6)}
        lines = {o: dict(added=100, surviving=90) for o in cs}
        for n in (1, 2, 3):
            with self.subTest(n=n):
                rows = [dict(session_id=str(int(o) % n), model="test", provider="codex", status="MEASURED",
                             bucket_fidelity="4_bucket", causality_tier="GIT_SHA_META", linked_oids=[o],
                             api_equiv_cost_usd=1) for o in cs]
                eff = survival.compute_surviving_efficiency(rows, cs, lines, as_of_epoch=E_NOW + 31*86400)
                row = eff["models"][0]
                self.assertEqual(row["confirmed_sessions"], n)
                self.assertEqual(row["status"], "INSUFFICIENT_SAMPLE" if n < 3 else "MEASURED")
                self.assertEqual(row["usd_per_100_surviving_lines"] is None, n < 3)
                self.assertEqual(eff["min_confirmed_sessions"], 3)
                self.assertIn("&gt;=3 sessions", R._surviving_efficiency_section(eff))
        with self.assertRaises(ValueError):
            survival.compute_surviving_efficiency([], {}, {}, as_of_epoch=E_NOW, min_confirmed_sessions=0)


class HtmlTests(unittest.TestCase):
    def test_headline(self):
        ir = R_minimal_ir()
        dur = ir["totals"]["durability"] = dict(commit_survival_pct=99, line_survival_30d_pct=0.0,
            sampled_30d_coverage=dict(selected_commits=4, measured_commits=3, eligible_commits=10),
            cohorts={"t30d": dict(selected_commits=3, measured_commits=1, matured_commits=8, retention_pct=85)})
        html = R.render_observatory_html(ir)
        self.assertTrue("<strong>0.0%</strong><span>30d Line Survival (HEAD)</span>" in html)
        self.assertTrue("3/10" in html and "30.0%" in html and "1/8" in html and "12.5%" in html)
        self.assertTrue("99% non-reverted" in html)
        dur["line_survival_30d_pct"] = None
        self.assertTrue("<strong>99%</strong><span>AI Non-Reverted Commits</span>" in R.render_observatory_html(ir))

    def test_output_bars(self):
        rows = [_sess(str(i), "/repo", E_NOW) for i in range(3)]
        for i, s in enumerate(rows):
            s.model = f"unknown{i}"
        ir = J.build_observatory_ir(rows, [], [], {}, {}, discover_repos=False, compute_survival=False)
        for row, pct in zip(ir["models"], [0.0, 0.3, 1.85]):
            row["output_share_pct"] = pct
        html = R.render_observatory_html(ir)
        for pct in [0.0, 0.5, 1.85]:
            with self.subTest(pct=pct):
                self.assertTrue(f'bar-fill" style="width:{pct}%"' in html)

    def test_unpriced_footer(self):
        s = _sess("approval", "/repo", E_NOW)
        s.provider, s.model = "codex", "codex-auto-review"
        ir = J.build_observatory_ir([s], [], [], {}, {}, discover_repos=False, compute_survival=False)
        html = R.render_observatory_html(ir)
        footer = html.partition("<tfoot>")[2].partition("</tfoot>")[0]
        self.assertIn("Unpriced (excluded from USD)", footer)
        self.assertIn("codex-auto-review", footer)
        self.assertTrue("codex-auto-review" in html.partition("</header>")[0])
        self.assertTrue("Unpriced (excluded from USD)" not in R.render_observatory_html(R_minimal_ir()))
