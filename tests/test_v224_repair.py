"""v2.2.4 repairs for Item 177 audit findings (A2-A4 attribution, B1 pricing, C1-C3 survival).

Every test builds a real Git repository inside a fresh temp dir and runs each subprocess with
`cwd=` set to a fresh empty temp dir (never the repo root, HOME or the process cwd).
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from unittest import mock

from tokenblame.joiner import build_observatory_ir as _build_observatory_ir
from tokenblame.redact import build_shareable_ir


def build_observatory_ir(**kw):
    """writer v3 (#330): these fixtures exercise hook-receipt gating, which now lives only behind the opt-in,
    pre-cutover legacy fallback; their git repos live under a fixed OS temp root, so that gate is lifted here."""
    kw.setdefault("legacy_receipt_fallback", True)
    kw.setdefault("legacy_cutover_epoch", 4_102_444_800.0)
    with mock.patch("tokenblame.joiner.TEMP_PATH_PREFIXES", ()):
        return _build_observatory_ir(**kw)
from tokenblame.render import render_observatory_html
from tokenblame.schema import SessionRecord, TokenBuckets
from tokenblame.store import write_observatory_store
from tokenblame.survival import measure_cohort_line_survival, measure_30d_line_survival

BASE_EP = 1_750_000_000


class _Repo:
    def __init__(self, root: Path, scratch_cwd: Path):
        self.root = root
        self.cwd = scratch_cwd
        root.mkdir()
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Dev")
        self.git("config", "user.email", "dev@example.com")

    def git(self, *args: str, ep: int | None = None, check: bool = True) -> str:
        env = os.environ.copy()
        if ep is not None:
            env["GIT_AUTHOR_DATE"] = f"{ep} +0000"
            env["GIT_COMMITTER_DATE"] = f"{ep} +0000"
        r = subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=check, capture_output=True, text=True, env=env, cwd=str(self.cwd),
        )
        return r.stdout.strip()

    def write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def commit(self, msg: str, ep: int) -> str:
        self.git("add", ".")
        self.git("commit", "-m", msg, ep=ep)
        return self.git("rev-parse", "HEAD")


def _commit_dict(repo: _Repo, oid: str) -> dict[str, Any]:
    ep = int(repo.git("show", "-s", "--format=%at", oid))
    subj = repo.git("show", "-s", "--format=%s", oid)
    return {
        "oid": oid, "short_oid": oid[:8], "day": "2026-11-26", "epoch_sec": float(ep),
        "committer_epoch": float(ep), "clock_ts": "2026-11-26T15:01:00+09:00",
        "lanes": ["Projects"], "repos": ["fx"], "repo_root": str(repo.root), "subject": subj,
    }


def _prov(repo: _Repo, receipt_oid: str, sid: str, like_oid: str) -> dict[str, Any]:
    ep = int(repo.git("show", "-s", "--format=%at", like_oid))
    subj = repo.git("show", "-s", "--format=%s", like_oid)
    return {
        "schema": "gwl-commit-provenance/1.0", "epoch_sec": float(ep), "commit_oid": receipt_oid,
        "author_epoch": ep, "committer_epoch": ep,
        "subject_sha256": hashlib.sha256(subj.encode("utf-8")).hexdigest(),
        "repo_root": str(repo.root), "provider": "claude", "session_id": sid,
        "oid_source": "stdout_oid",
    }


def _session(repo: _Repo, sid: str, ep: float = 0.0) -> SessionRecord:
    # epoch far from the commit so the TIME_WINDOW tier cannot mask an exact claim
    return SessionRecord(
        session_id=sid, provider="claude", model="claude-opus-5-5", status="MEASURED",
        bucket_fidelity="4_bucket", day="2026-11-26", timestamp="2026-11-26T15:00:00+09:00",
        epoch_sec=ep or float(BASE_EP + 10_000_000), cwd=str(repo.root),
        buckets=TokenBuckets(visible_output=18_000),
    )


def _build(repo: _Repo, sessions, commit_oids, prov):
    return build_observatory_ir(
        sessions=sessions, commits=[_commit_dict(repo, o) for o in commit_oids], episodes=[],
        repo_map={str(repo.root): ("Projects", "fx")}, harvest_stats={},
        provenance_records=prov, discover_repos=False,
    )


class AttributionRepairTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        scratch = base / "scratch"
        scratch.mkdir()
        self.repo = _Repo(base / "fx", scratch)

    def tearDown(self):
        self._td.cleanup()

    def _assert_not_exact(self, ir, s):
        self.assertNotEqual(s.causality_tier, "EXACT_HOOK_OID")
        self.assertEqual(ir["totals"]["causality_breakdown"]["EXACT_HOOK_OID"], 0)
        for ir_x in (ir, build_shareable_ir(ir, salt="s")):
            html = render_observatory_html(ir_x)
            self.assertNotIn("1:1 HOOK", html)
            self.assertTrue("<b>0</b> Legacy 1:1 Hook (opt-in)" in html)

    def test_a1_original_oid_present_is_exact(self):
        r = self.repo
        r.write("a.py", "original_value = 123\n")
        orig = r.commit("feat: add original", BASE_EP)
        s = _session(r, "sess-1")
        ir = _build(r, [s], [orig], [_prov(r, orig, "sess-1", orig)])
        self.assertEqual(s.causality_tier, "EXACT_HOOK_OID")
        self.assertEqual(s.linked_oids, [orig])
        self.assertEqual(ir["totals"]["causality_breakdown"]["EXACT_HOOK_OID"], 1)
        self.assertIn("1:1 HOOK", render_observatory_html(ir))

    def test_a2_same_patch_rewrite_is_not_exact(self):
        r = self.repo
        r.write("a.py", "original_value = 123\n")
        orig = r.commit("feat: add original", BASE_EP)
        r.git("commit", "--amend", "--no-edit", "--date", f"{BASE_EP} +0000", ep=BASE_EP + 77)
        rewritten = r.git("rev-parse", "HEAD")
        self.assertNotEqual(orig, rewritten)
        # the original is outside the collected commits (only the rewrite is scanned)
        s = _session(r, "sess-1")
        ir = _build(r, [s], [rewritten], [_prov(r, orig, "sess-1", rewritten)])
        self._assert_not_exact(ir, s)

    def test_a3_changed_content_same_metadata_is_not_exact(self):
        r = self.repo
        r.write("a.py", "original_value = 123\n")
        orig = r.commit("feat: add work", BASE_EP)
        r.git("reset", "--hard", "HEAD~0")
        r.git("checkout", "--orphan", "other")
        r.git("rm", "-rf", ".")
        r.write("b.py", "unrelated_counter = 999\n")
        other = r.commit("feat: add work", BASE_EP)
        self.assertNotEqual(orig, other)
        s = _session(r, "sess-1")
        ir = _build(r, [s], [other], [_prov(r, orig, "sess-1", other)])
        self._assert_not_exact(ir, s)
        self.assertNotIn(other, s.linked_oids if s.causality_tier == "EXACT_HOOK_OID" else [])

    def test_a4_ambiguous_candidates_are_not_exact(self):
        r = self.repo
        r.write("a.py", "original_value = 123\n")
        orig = r.commit("feat: add work", BASE_EP)
        cands = []
        for i in range(2):
            r.git("checkout", "--orphan", f"c{i}")
            r.git("rm", "-rf", ".")
            r.write(f"f{i}.py", f"v{i} = {i}\n")
            cands.append(r.commit("feat: add work", BASE_EP))
        s = _session(r, "sess-1")
        ir = _build(r, [s], cands, [_prov(r, orig, "sess-1", cands[0])])
        self._assert_not_exact(ir, s)
        self.assertEqual(s.linked_oids, [])

    def test_a4_sqlite_summary_has_no_exact_for_rewrite(self):
        r = self.repo
        r.write("a.py", "original_value = 123\n")
        orig = r.commit("feat: add original", BASE_EP)
        r.git("commit", "--amend", "--no-edit", ep=BASE_EP + 5)
        rewritten = r.git("rev-parse", "HEAD")
        s = _session(r, "sess-1")
        ir = _build(r, [s], [rewritten], [_prov(r, orig, "sess-1", rewritten)])
        db = Path(self._td.name) / "o.sqlite"
        write_observatory_store(db, ir, [s], [], [])
        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute("SELECT causality_tier FROM sessions_fact").fetchall()
        finally:
            conn.close()
        self.assertTrue(rows)
        self.assertNotIn(("EXACT_HOOK_OID",), rows)

    def test_contested_exact_claim_stays_demoted(self):
        r = self.repo
        r.write("a.py", "x = 1\n")
        orig = r.commit("feat: x", BASE_EP)
        sa, sb = _session(r, "sess-A"), _session(r, "sess-B")
        prov = [_prov(r, orig, "sess-A", orig), _prov(r, orig, "sess-B", orig)]
        ir = _build(r, [sa, sb], [orig], prov)
        self.assertNotEqual(sa.causality_tier, "EXACT_HOOK_OID")
        self.assertNotEqual(sb.causality_tier, "EXACT_HOOK_OID")
        self.assertEqual(ir["totals"]["causality_breakdown"]["EXACT_HOOK_OID"], 0)


class PricingRepairTests(unittest.TestCase):
    def test_b1_gemini_25_flash_uses_staged_standard_text_rates_and_is_not_official(self):
        from tokenblame.schema import resolve_model_pricing

        rates, src = resolve_model_pricing("gemini-2.5-flash")
        self.assertEqual(rates, (0.30, 0.30, 0.03, 2.50))
        self.assertNotEqual(src, "official_snapshot")
        b = TokenBuckets(uncached_input=1_000_000, cached_read=1_000_000,
                         visible_output=600_000, reasoning_output=400_000)
        self.assertAlmostEqual(b.estimate_cost_usd("gemini-2.5-flash"), 2.83, places=6)

    def test_b1_card_does_not_label_gemini_row_official(self):
        s = SessionRecord(
            session_id="g1", provider="gemini_cli", model="gemini-2.5-flash", status="MEASURED",
            bucket_fidelity="4_bucket", day="2026-11-26", timestamp="2026-11-26T15:00:00+09:00",
            epoch_sec=float(BASE_EP), cwd="/nonexistent",
            buckets=TokenBuckets(uncached_input=1_000_000, cached_read=1_000_000,
                                 visible_output=600_000, reasoning_output=400_000),
        )
        ir = build_observatory_ir(sessions=[s], commits=[], episodes=[], repo_map={}, harvest_stats={},
                                  discover_repos=False)
        pc = ir["totals"]["pricing_coverage"]
        self.assertEqual(pc["official_sessions"], 0)
        self.assertEqual(pc["alias_or_fast_sessions"], 1)
        self.assertEqual(ir["totals"]["api_equiv_cost_usd"], 2.83)
        html = render_observatory_html(ir)
        self.assertNotIn(">official</span>", html)


DAY = 86400


def _survival_ir(repo: _Repo, oids, as_of: float, sid: str = "sess-1", compute: bool = True):
    s = _session(repo, sid)
    prov = [_prov(repo, o, sid, o) for o in oids]
    return build_observatory_ir(
        sessions=[s], commits=[_commit_dict(repo, o) for o in oids], episodes=[],
        repo_map={str(repo.root): ("Projects", "fx")}, harvest_stats={},
        provenance_records=prov, discover_repos=False, compute_survival=compute, as_of_epoch=as_of,
    )


class SurvivalCoverageTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        scratch = base / "scratch"
        scratch.mkdir()
        self.repo = _Repo(base / "fx", scratch)

    def tearDown(self):
        self._td.cleanup()

    def test_c1_matured_vs_measured_commits_disclosed(self):
        r = self.repo
        oids = []
        text = ""
        for i in range(35):
            text += f"line_{i} = {i}\n"
            r.write("m.py", text)
            oids.append(r.commit(f"feat: step {i}", BASE_EP + i * 60))
        as_of = float(BASE_EP + 100 * DAY)
        recs = [{"oid": o, "committer_epoch": float(BASE_EP + i * 60)} for i, o in enumerate(oids)]
        t30 = measure_cohort_line_survival(str(r.root), recs, as_of_epoch=as_of)["t30d"]
        self.assertEqual(t30["matured_commits"], 35)
        self.assertEqual(t30["eligible_commits"], 35)
        self.assertEqual(t30["selected_commits"], 30)
        self.assertEqual(t30["measured_commits"], 30)
        self.assertEqual((t30["surviving_lines"], t30["added_lines"]), (30, 30))
        ir = _survival_ir(r, oids, as_of)
        c = ir["totals"]["durability"]["cohorts"]["t30d"]
        self.assertEqual((c["eligible_commits"], c["selected_commits"], c["measured_commits"]), (35, 30, 30))
        for ir_x in (ir, build_shareable_ir(ir, salt="s")):
            html = render_observatory_html(ir_x)
            self.assertIn("30/35 matured commits measured", html)
            self.assertIn("30/30 sampled lines", html)

    def _c2_repo(self):
        r = self.repo
        for i in range(22):
            r.write(f"p{i:02d}.py", "".join(f"p{i}_v{j} = {j}\n" for j in range(40 - i)))
        r.write("notes.md", "# doc\nmore\n")
        r.write("big.py", "a" * 270_022 + "\n")
        c0 = r.commit("feat: wide change", BASE_EP)
        r.git("rm", "p00.py")  # a selected path that is confirmed absent at HEAD
        r.commit("chore: drop p00", BASE_EP + DAY)
        return c0

    def test_c2_path_coverage_exclusions_and_fault(self):
        from unittest import mock
        import tokenblame.survival as sv

        c0 = self._c2_repo()
        nat = measure_30d_line_survival(str(self.repo.root), [c0])
        self.assertEqual(nat["changed_paths"], 24)
        self.assertEqual(nat["eligible_paths"], 22)
        self.assertEqual(nat["selected_paths"], 18)
        self.assertEqual(nat["measured_paths"], 18)
        self.assertEqual(nat["excluded_paths"], {"extension": 1, "size": 1, "cap": 4})
        self.assertEqual(nat["unobserved_lines"], 0)

        real = sv._git_run

        def faulty(cmd, **kw):
            if "blame" in cmd and cmd[-1] == "p05.py":
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: injected")
            return real(cmd, **kw)

        with mock.patch.object(sv, "_git_run", faulty):
            res = measure_30d_line_survival(str(self.repo.root), [c0])
        self.assertEqual(res["selected_paths"], 18)
        self.assertEqual(res["measured_paths"], 17)
        self.assertEqual(res["unobserved_paths"], 1)
        self.assertEqual(res["unobserved_lines"], 35)
        self.assertEqual(res["measured_commits"], 1)
        self.assertEqual(res["eligible_commits"], 1)
        # cohort + card carry the same counters
        recs = [{"oid": c0, "committer_epoch": float(BASE_EP)}]
        with mock.patch.object(sv, "_git_run", faulty):
            t30 = measure_cohort_line_survival(str(self.repo.root), recs, as_of_epoch=float(BASE_EP + 60 * DAY))["t30d"]
        self.assertEqual((t30["changed_paths"], t30["selected_paths"], t30["measured_paths"]), (24, 18, 17))
        self.assertEqual(t30["unobserved_lines"], 35)

    def test_c2_card_shows_path_coverage(self):
        from unittest import mock
        import tokenblame.survival as sv

        c0 = self._c2_repo()
        real = sv._git_run

        def faulty(cmd, **kw):
            if "blame" in cmd and cmd[-1] == "p05.py":
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: injected")
            return real(cmd, **kw)

        with mock.patch.object(sv, "_git_run", faulty):
            ir = _survival_ir(self.repo, [c0], float(BASE_EP + 60 * DAY))
        html = render_observatory_html(ir)
        self.assertIn("17/18 selected paths measured (of 24 changed)", html)
        self.assertIn("35 lines unobserved", html)
        self.assertIn("ext 1, size 1, cap 4", html)

    def test_c3_squash_fallback_flag_surfaces(self):
        r = self.repo
        r.write("f.py", "base_value = 0\n")
        base = r.commit("chore: base", BASE_EP - DAY)
        r.git("checkout", "-b", "side")
        r.write("f.py", "base_value = 0\nside_feature_value = 42\n")
        side = r.commit("feat: side", BASE_EP)
        r.git("checkout", "main")
        r.write("f.py", "base_value = 0\nside_feature_value = 42\n")  # squash-equivalent on main
        r.commit("feat: squashed side", BASE_EP + DAY)
        head = measure_30d_line_survival(str(r.root), [side])
        self.assertEqual(head["squash_fallback_oids"], [side])
        self.assertEqual(head["fallback_commits"], 1)
        recs = [{"oid": side, "committer_epoch": float(BASE_EP)}]
        t30 = measure_cohort_line_survival(str(r.root), recs, as_of_epoch=float(BASE_EP + 100 * DAY))["t30d"]
        self.assertEqual((t30["surviving_lines"], t30["added_lines"]), (1, 1))
        self.assertTrue(t30["fallback_used"])
        ir = _survival_ir(r, [side], float(BASE_EP + 100 * DAY))
        self.assertTrue(ir["totals"]["durability"]["cohorts"]["t30d"]["fallback_used"])
        self.assertIn("squash-fallback used", render_observatory_html(ir))
        del base

    def test_all_unobserved_has_unavailable_rate_not_a_percentage(self):
        from unittest import mock
        import tokenblame.survival as sv

        r = self.repo
        r.write("m.py", "a = 1\nb = 2\n")
        c0 = r.commit("feat: m", BASE_EP)
        real = sv._git_run

        def fail_blame(cmd, **kw):
            if "blame" in cmd:
                return subprocess.CompletedProcess(cmd, 128, "", "fatal: injected")
            return real(cmd, **kw)

        with mock.patch.object(sv, "_git_run", fail_blame):
            ir = _survival_ir(r, [c0], float(BASE_EP + 60))  # not matured -> HEAD instance only
        d = ir["totals"]["durability"]
        self.assertIsNone(d["line_survival_30d_pct"])
        self.assertEqual(d["sampled_30d_unobserved_lines"], 2)
        html = render_observatory_html(ir)
        self.assertIn("line retention unavailable", html)
        self.assertNotIn("0.0% HEAD line retention", html)

    def test_legacy_cached_entry_is_recomputed_not_trusted(self):
        r = self.repo
        r.write("m.py", "a = 1\n")
        c0 = r.commit("feat: m", BASE_EP)
        cache_db = Path(self._td.name) / "c.sqlite"
        s = _session(r, "sess-1")
        kw = dict(
            sessions=[s], commits=[_commit_dict(r, c0)], episodes=[],
            repo_map={str(r.root): ("Projects", "fx")}, harvest_stats={},
            provenance_records=[_prov(r, c0, "sess-1", c0)], discover_repos=False,
            compute_survival=True, as_of_epoch=float(BASE_EP + 60 * DAY), cache_db=cache_db,
        )
        build_observatory_ir(**kw)
        con = sqlite3.connect(str(cache_db))
        try:
            tables = [t[0] for t in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        finally:
            con.close()
        self.assertTrue(tables)
        ir = build_observatory_ir(**{**kw, "sessions": [_session(r, "sess-1")]})
        self.assertIn("selected_commits", ir["totals"]["durability"]["cohorts"]["t30d"])


if __name__ == "__main__":
    unittest.main()
