"""Reproductions for the 2026-11-29 static review of f585189 (item 111, round R2).

The review was static (nothing was run), so each test states the desired behaviour of one
claim and is run against f585189 FIRST; the result per claim is in the lane's REPORT_R2_AGY.md.
"""
from __future__ import annotations

import datetime as dt
import errno
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

import owner_scan
from test_integrity import (
    POSIX_MODES, _claude_session, _commit_dict, _git, _hook_payload, _receipt, _repo_with_commit, _symlink_or_skip,
)
import tokenblame
from tokenblame import joiner, provenance, redact, schema
from tokenblame.harvesters import IncrementalCache, harvest_cache_path
from tokenblame.joiner import build_observatory_ir
from tokenblame.provenance import record_hook_invocation
from tokenblame.redact import _safe_loop_warning, _sanitize_forensics, build_shareable_ir
from tokenblame.render import render_observatory_html

T0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
REPO = "/Users/me/projects/r2-repo"
REPO_MAP = {REPO: ("Projects", "r2-repo")}


def _ir(sessions, commits, episodes=(), receipts=None, **kw):
    return build_observatory_ir(
        sessions=sessions, commits=list(commits), episodes=list(episodes), repo_map=REPO_MAP,
        harvest_stats={}, provenance_records=receipts, discover_repos=False, **kw,
    )


# --------------------------------------------------------------------------- #1
class TestNoOwnerLeak(unittest.TestCase):
    def test_no_tracked_file_carries_owner_paths_or_names(self):
        self.assertEqual(owner_scan.scan(), [])

    def test_scan_actually_sees_a_leaked_path(self):
        import re

        self.assertTrue(owner_scan.SHIPPED_BANNED.search("/Users/someone/.orca/bots/x"))
        self.assertTrue(owner_scan.SHIPPED_BANNED.search("~/ATTIC/x"))  # case-insensitive
        self.assertIn("README.md", owner_scan.tracked_files())


# --------------------------------------------------------------------------- #2
class TestGitShaBaseCommit(unittest.TestCase):
    def _run(self, base_offset, *, epoch_end, sha="c" * 40):
        s = _claude_session("s-base", epoch_end, REPO)  # timestamp = T0 = session start
        s.git_sha = sha
        ir = _ir([s], [_commit_dict(sha, T0 + base_offset, REPO, "human base")])
        return s, ir

    def test_base_commit_30min_before_start_is_not_window_linked(self):
        s, ir = self._run(-1800.0, epoch_end=T0)
        self.assertNotIn("c" * 40, s.linked_oids)
        self.assertEqual(ir["totals"]["commit_stage_counts"]["UNLINKED"], 1)

    def test_base_commit_30s_before_start_is_not_sha_linked(self):
        s, _ir_ = self._run(-30.0, epoch_end=T0)
        self.assertNotIn("c" * 40, s.linked_oids)
        self.assertNotEqual(s.attribution, "SHA_META_OUTCOME")

    def test_unknown_session_clock_never_validates_git_sha(self):
        s, _ir_ = self._run(-100.0, epoch_end=0.0)
        self.assertNotIn("c" * 40, s.linked_oids)

    def test_commit_made_during_a_long_session_is_not_rejected_as_base(self):
        # epoch_sec is the LAST turn (session end); the commit is 10 min after the START.
        s, _ir_ = self._run(600.0, epoch_end=T0 + 7200.0, sha="e" * 40)
        self.assertEqual(s.causality_tier, "GIT_SHA_META")
        self.assertEqual(s.attribution, "SHA_META_OUTCOME")


# --------------------------------------------------------------------------- #3
class TestShareableToolAllowlist(unittest.TestCase):
    LEAKY = ("mcp_acme_billing", "mcp:acme:export", "mcp.acme.tool", "acme_crm_lookup", "MCP__Acme__x")

    def test_non_standard_tool_names_never_survive(self):
        fx = {
            "tool_counts": {n: 1 for n in self.LEAKY} | {"Bash": 2, "Bash:pytest": 1, "Read": 3},
            "top_spikes": [{"turn": 1, "out": 5, "fresh_in": 1, "cache_read": 0, "tools": list(self.LEAKY) + ["Edit"]}],
            "loop_warning": "RETRY_LOOP(acme_crm_lookup x9)",
        }
        out = _sanitize_forensics(fx)
        self.assertNotIn("acme", json.dumps(out).lower())
        self.assertEqual(out["tool_counts"]["Bash"], 2)
        self.assertEqual(out["tool_counts"]["Bash:pytest"], 1)
        self.assertEqual(out["tool_counts"]["Read"], 3)
        self.assertEqual(out["top_spikes"][0]["tools"][-1], "Edit")

    def test_loop_labels_are_allowlisted_too(self):
        for name in ("mcp_acme_billing", "mcp:acme:export", "acme_crm_lookup"):
            out = _safe_loop_warning(f"FAILURE_LOOP({name} x6, err=4/9)")
            self.assertNotIn("acme", out)
            self.assertTrue(out.startswith("FAILURE_LOOP("))
        self.assertEqual(_safe_loop_warning("FAILURE_LOOP(Bash:pytest x6, err=4/9)"), "FAILURE_LOOP(Bash:pytest x6, err=4/9)")

    def test_leaderboard_worst_loop_and_session_forensics_in_shareable_ir(self):
        ir = {
            "repo_leaderboard": [{"repo_name": "r", "lane": "Projects", "worst_loop": "RETRY_LOOP(acme_crm_lookup x9)"}],
            "futile_burn": [], "burden_episodes": [], "feed": [],
        }
        out = build_shareable_ir(ir, salt="s")
        self.assertNotIn("acme", json.dumps(out))
        self.assertTrue(out["repo_leaderboard"][0]["worst_loop"].startswith("RETRY_LOOP("))


# --------------------------------------------------------------------------- #4
class TestLedgerOpen(unittest.TestCase):
    def test_symlinked_parent_directory_is_not_followed_or_chmodded(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            victim_dir = root / "victim_dir"
            victim_dir.mkdir(mode=0o755)
            os.chmod(victim_dir, 0o755)
            link = root / "spool_parent"
            _symlink_or_skip(self, victim_dir, link, is_dir=True)
            out = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=link / "commit_provenance.jsonl")
            self.assertEqual(out, [])
            self.assertEqual(list(victim_dir.iterdir()), [])
            if os.name != "nt":  # POSIX_MODES
                self.assertEqual(stat.S_IMODE(victim_dir.stat().st_mode), 0o755)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no FIFOs on this OS")
    def test_fifo_ledger_is_refused_without_blocking(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            os.mkfifo(spool)
            res: list = []
            t = threading.Thread(target=lambda: res.append(record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)))
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "open() blocked on a FIFO")
            self.assertEqual(res, [[]])

    def _swap_during_lock(self, how, check):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            spool.write_text("", encoding="utf-8")
            os.chmod(spool, 0o600)
            alias = root / "alias.jsonl"
            real_lock = provenance.lock_exclusive
            fired = []

            def lock(fd):
                if not fired:
                    fired.append(1)
                    how(spool, alias)  # an attacker acts between open() and the lock
                return real_lock(fd)

            with mock.patch.object(provenance, "lock_exclusive", lock):
                out = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertTrue(fired)
            check(out, spool, alias)

    @unittest.skipIf(os.name == "nt", "Windows cannot rename a file another handle has open, so this race cannot "
                                      "be staged there")
    def test_ledger_replaced_between_open_and_flock_is_refused(self):
        def replace(spool, alias):
            os.rename(spool, alias)
            spool.write_text("", encoding="utf-8")

        def check(out, spool, alias):
            self.assertEqual(out, [])
            self.assertEqual(alias.read_text(encoding="utf-8"), "")

        self._swap_during_lock(replace, check)

    def test_ledger_hardlinked_between_open_and_flock_is_refused(self):
        def check(out, spool, alias):
            self.assertEqual(out, [])
            self.assertEqual(spool.read_text(encoding="utf-8"), "")

        self._swap_during_lock(lambda spool, alias: os.link(spool, alias), check)

    def test_write_all_survives_two_byte_writes_and_fsyncs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            real_write, synced = os.write, []
            with mock.patch.object(provenance.os, "write", lambda fd, b: real_write(fd, bytes(b)[:2])), \
                    mock.patch.object(provenance.os, "fsync", lambda fd: synced.append(fd)):
                out = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(len(out), 1)
            self.assertEqual([json.loads(ln)["commit_oid"] for ln in spool.read_text().splitlines()], [oid])
            self.assertTrue(synced)

    def test_flock_is_exclusive_against_another_holder(self):
        from tokenblame import filelock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            spool.write_text("", encoding="utf-8")
            os.chmod(spool, 0o600)
            holder = os.open(spool, os.O_RDWR)
            filelock.lock_exclusive(holder)
            res: list = []
            t = threading.Thread(target=lambda: res.append(record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)))
            t.start()
            time.sleep(1.5)
            blocked = t.is_alive()
            wrote_early = spool.read_text(encoding="utf-8")
            filelock.unlock(holder)
            os.close(holder)
            t.join(15)
            self.assertTrue(blocked, "recorder did not wait for the ledger lock")
            self.assertEqual(wrote_early, "")
            self.assertEqual(len(res[0]), 1)

    def test_legacy_pane_field_still_dedups(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            env = {"TOKENBLAME_PANE_ENV_KEYS": "PANE_X", "PANE_X": "P1"}
            spool.write_text(json.dumps({"commit_oid": oid, "session_id": "sess-1", "orca_pane_key": "P1"}) + "\n", encoding="utf-8")
            again = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool, env=env)
            self.assertEqual(again, [])


# --------------------------------------------------------------------------- #5
class TestOwnerCouplingResidue(unittest.TestCase):
    def test_default_dir_never_hijacks_a_git_worklog_folder(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "Library" / "Application Support" / "git-worklog").mkdir(parents=True)
            with mock.patch.dict(os.environ, {"HOME": td, "USERPROFILE": td, "XDG_DATA_HOME": str(Path(td) / "xdg")}):
                os.environ.pop("TOKENBLAME_DIR", None)
                got = provenance.resolve_default_observatory_dir()
            self.assertEqual(got.name, "tokenblame")
            self.assertNotIn("git-worklog", str(got))

    def test_workspace_context_reads_nothing_unless_file_names_are_configured(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "orca-usage-worktree-history.json").write_text(json.dumps({"worktrees": [["a::/x/y"]]}), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TOKENBLAME_WORKTREE_HISTORY_FILE", None)
                ctx = joiner.load_workspace_context(d)
            self.assertEqual(ctx["worktree_paths"], [])
            with mock.patch.dict(os.environ, {"TOKENBLAME_WORKTREE_HISTORY_FILE": "orca-usage-worktree-history.json"}):
                ctx = joiner.load_workspace_context(d)
            self.assertEqual(ctx["worktree_paths"], ["/x/y"])

    def test_public_ir_has_no_owner_named_key(self):
        ir = _ir([], [])
        self.assertNotIn("orca_bot_work_count", ir)
        self.assertIn("workspace_task_count", ir)

    def test_summary_banner_is_product_named(self):
        from tokenblame import cli

        src = Path(cli.__file__).read_text(encoding="utf-8")
        self.assertNotIn("AI Worklog Observatory", src)


# --------------------------------------------------------------------------- #6
class TestUncollectedSessionContestsOid(unittest.TestCase):
    def test_claim_by_a_session_we_did_not_harvest_still_demotes(self):
        oid = "b" * 40
        sa = _claude_session("s-A", T0, REPO)
        recs = [
            _receipt(oid, "s-A", REPO, T0 + 300, oid_source="stdout_oid"),
            _receipt(oid, "s-GONE", REPO, T0 + 301, oid_source="stdout_oid"),
        ]
        _ir([sa], [_commit_dict(oid, T0 + 300, REPO)], receipts=recs)
        self.assertNotEqual(sa.causality_tier, "EXACT_HOOK_OID")
        self.assertNotEqual(sa.attribution, "VERIFIED_OUTCOME")


# --------------------------------------------------------------------------- #7
def _episode(line="r2-repo", day="2026-11-26"):
    return {
        "episode_id": "ep-r2", "day": day, "created_at": "2026-11-26T03:00:00Z", "epoch_sec": T0,
        "line": line, "handoff_item": "H1", "task": "t", "model": "claude-opus-5-5",
        "oracle": "test", "oracle_scope": "test", "d3_burden": {}, "d3_reexplain": 0.0,
        "d3_corrections": 0.0, "d3_blocked_hours": 0.0, "d3_manual_cmds": 0.0, "shas": [], "kind": "episode",
    }


class TestReportConsistency(unittest.TestCase):
    def _window_ir(self):
        s = _claude_session("s-w", T0, REPO)
        return _ir([s], [_commit_dict("f" * 40, T0 + 3600, REPO)])

    def test_repo_leaderboard_splits_the_stages(self):
        row = self._window_ir()["repo_leaderboard"][0]
        self.assertEqual((row["verified_sessions"], row["sha_meta_sessions"], row["window_sessions"]), (0, 0, 1))

    def test_model_table_header_matches_the_six_values_per_row(self):
        html = render_observatory_html(self._window_ir())
        self.assertIn("Sessions (V/S/W/E/H/N)", html)
        self.assertNotIn("Sessions (V/E/H/N)", html)

    def test_public_view_does_not_call_episode_day_match_a_hook_receipt(self):
        s = _claude_session("s-ep", T0, REPO)
        ir = _ir([s], [], episodes=[_episode()])
        self.assertEqual(ir["totals"]["attribution_breakdown"]["VERIFIED_OUTCOME"]["sessions"], 1)
        self.assertEqual(s.causality_tier, "EPISODE_DAY_MATCH")
        html = render_observatory_html(ir, view_mode="public")
        self.assertNotIn("exact 1:1 hook receipt", html.lower())

    def test_public_view_keeps_hook_wording_when_every_verified_session_is_exact(self):
        oid = "a" * 40
        s = _claude_session("s-ok", T0, REPO)
        ir = _ir([s], [_commit_dict(oid, T0 + 300, REPO)], receipts=[_receipt(oid, "s-ok", REPO, T0 + 300, oid_source="stdout_oid")])
        self.assertIn("exact 1:1 hook receipt", render_observatory_html(ir, view_mode="public").lower())

    def test_html_title_carries_the_package_version(self):
        html = render_observatory_html(self._window_ir())
        self.assertIn(f"<title>TokenBlame v{tokenblame.__version__} ", html)


# --------------------------------------------------------------------------- #8
class TestPinnedRepairs(unittest.TestCase):
    def test_build_command_uses_the_revision_namespaced_cache(self):
        from tokenblame import cli

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            seen = {}

            def fake_harvest(cache_db, **kw):
                seen["db"] = cache_db
                return [], {}

            with mock.patch.dict(os.environ, {"HOME": td, "USERPROFILE": td}), \
                    mock.patch.object(cli, "harvest_all", fake_harvest):
                cli.build_command(None, None, out, None, None)
            self.assertEqual(seen["db"], harvest_cache_path(out))
            self.assertTrue(seen["db"].name.startswith("harvest_cache.v"))

    def test_survival_children_ignore_inherited_git_variables(self):
        seen = []
        real_run = subprocess.run

        def spy(cmd, *a, **kw):
            if cmd and cmd[0] == "git":
                seen.append((list(cmd), kw.get("env")))
            return real_run(cmd, *a, **kw)

        from tokenblame import survival

        with tempfile.TemporaryDirectory() as td:
            repo, oid = _repo_with_commit(Path(td), when=time.time() - 40 * 86400)
            commit = [{"oid": oid, "short_oid": oid[:8], "epoch_sec": time.time() - 40 * 86400,
                       "committer_epoch": time.time() - 40 * 86400, "subject": "fresh commit", "repo_root": str(repo)}]
            polluted = {"GIT_DIR": "/nonexistent", "GIT_INDEX_FILE": "/nonexistent", "GIT_WORK_TREE": "/nonexistent"}
            with mock.patch.object(subprocess, "run", spy), mock.patch.dict(os.environ, polluted):
                survival.scan_repo_reverts(str(repo), commit)
                survival.measure_30d_line_survival(str(repo), [oid], snapshot_oid=oid)
                survival.measure_cohort_line_survival(str(repo), commit, as_of_epoch=time.time(), ref=oid)
        self.assertTrue(seen)
        for cmd, env in seen:
            self.assertIn("--no-optional-locks", cmd, cmd)
            self.assertIsNotNone(env, cmd)
            self.assertFalse([k for k in env if k.startswith("GIT_")], cmd)

    def test_build_observatory_ir_git_calls_are_all_clean(self):
        seen = []
        real_run = subprocess.run

        def spy(cmd, *a, **kw):
            if cmd and cmd[0] == "git":
                seen.append((list(cmd), kw.get("env")))
            return real_run(cmd, *a, **kw)

        with tempfile.TemporaryDirectory() as td:
            repo, oid = _repo_with_commit(Path(td), when=time.time() - 3600)
            commit = _commit_dict(oid, time.time() - 3600, str(repo))
            s = _claude_session("s-live", time.time() - 3700, str(repo))
            s.timestamp = dt.datetime.fromtimestamp(time.time() - 3700, tz=dt.timezone.utc).isoformat()
            rec = _receipt(oid, "s-live", str(repo), time.time() - 3600, oid_source="stdout_oid")
            with mock.patch.object(subprocess, "run", spy), mock.patch.dict(os.environ, {"GIT_INDEX_FILE": "/nonexistent"}):
                build_observatory_ir(
                    sessions=[s], commits=[commit], episodes=[], repo_map={str(repo): ("Projects", "demo")},
                    harvest_stats={}, provenance_records=[rec], discover_repos=False, compute_survival=True,
                    cache_db=Path(td) / "c.sqlite",
                )
        self.assertTrue(seen)
        for cmd, env in seen:
            self.assertIn("--no-optional-locks", cmd, cmd)
            self.assertFalse([k for k in (env or {"GIT_X": 1}) if k.startswith("GIT_")], cmd)

    def test_loop_warning_and_worst_loop_exact_outputs(self):
        self.assertEqual(_safe_loop_warning("FAILURE_LOOP(Bash:pytest x6, err=4/9)"), "FAILURE_LOOP(Bash:pytest x6, err=4/9)")
        self.assertEqual(_safe_loop_warning("ITERATION_LOOP(Bash:pytest x4, ok=4/8)"), "ITERATION_LOOP(Bash:pytest x4, ok=4/8)")
        self.assertEqual(_safe_loop_warning("RETRY_LOOP(mcp__acme__t x9)"), "RETRY_LOOP(mcp x9)")
        self.assertEqual(_safe_loop_warning("garbage /Users/me"), "RETRY_LOOP(redacted)")
        self.assertEqual(_safe_loop_warning("FAILURE_LOOP(/Users/me x3, err=1/3)"), "FAILURE_LOOP(redacted)")
        self.assertIsNone(_safe_loop_warning(None))
        ir = {"repo_leaderboard": [{"repo_name": "r", "lane": "Projects", "worst_loop": "FAILURE_LOOP(mcp__acme__t x6, err=4/9)"}],
              "futile_burn": [], "burden_episodes": [], "feed": []}
        self.assertEqual(build_shareable_ir(ir, salt="s")["repo_leaderboard"][0]["worst_loop"], "FAILURE_LOOP(mcp x6, err=4/9)")
        self.assertEqual(redact._public_tool_name("mcp__acme__t"), "mcp")
        self.assertEqual(redact._public_tool_name("Bash"), "Bash")

    @unittest.skipIf(os.name == "nt", POSIX_MODES)
    def test_existing_world_readable_cache_is_tightened(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "harvest_cache.sqlite"
            db.write_bytes(b"")
            os.chmod(db, 0o644)
            c = IncrementalCache(db)
            c.close()
            self.assertEqual(stat.S_IMODE(db.stat().st_mode) & 0o077, 0)


# --------------------------------------------------------------------------- #9
class TestCacheIntegrity(unittest.TestCase):
    def _flaky_git_run(self, fail):
        real = joiner._git_run

        def run(cmd, **kw):
            if "log" in cmd and fail():
                raise subprocess.TimeoutExpired(cmd, 8)
            return real(cmd, **kw)

        return run

    def test_failed_git_log_is_not_cached_as_an_empty_history(self):
        with tempfile.TemporaryDirectory() as td:
            repo, oid = _repo_with_commit(Path(td), "r")
            cache = IncrementalCache(Path(td) / "c.sqlite")
            state = {"fail": True}
            with mock.patch.object(joiner, "_git_run", self._flaky_git_run(lambda: state["fail"])):
                self.assertEqual(joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache), [])
            state["fail"] = False
            got = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
            cache.close()
            self.assertEqual([c["oid"] for c in got], [oid])

    def test_nonzero_git_log_is_not_cached(self):
        with tempfile.TemporaryDirectory() as td:
            repo, oid = _repo_with_commit(Path(td), "r")
            cache = IncrementalCache(Path(td) / "c.sqlite")
            real = joiner._git_run
            bad = {"on": True}

            def run(cmd, **kw):
                if "log" in cmd and bad["on"]:
                    return subprocess.CompletedProcess(cmd, 1, "", "boom")
                return real(cmd, **kw)

            with mock.patch.object(joiner, "_git_run", run):
                joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
                bad["on"] = False
                got = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
            cache.close()
            self.assertEqual(len(got), 1)

    def test_since_is_part_of_the_cache_key(self):
        with tempfile.TemporaryDirectory() as td:
            when = dt.datetime(2025, 11, 1, tzinfo=dt.timezone.utc).timestamp()
            repo, oid = _repo_with_commit(Path(td), "r", when=when)
            cache = IncrementalCache(Path(td) / "c.sqlite")
            late = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache, since="2026-06-01")
            early = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache, since="2025-10-01")
            cache.close()
            self.assertEqual(late, [])
            self.assertEqual([c["oid"] for c in early], [oid])

    # With no IANA tz database (Windows without the optional `tzdata`), a named zone falls back to the OS offset
    # by design (round 3), so `Asia/Seoul` days cannot differ from UTC days on a UTC runner. The cache key still
    # names the requested zone: test_ci5_windows.TimezoneWithoutATzDatabase covers that path on every OS.
    @unittest.skipIf(schema._tz_database_missing(), "no IANA tz database: named zones fall back to the OS offset")
    def test_timezone_is_part_of_the_cache_key(self):
        with tempfile.TemporaryDirectory() as td:
            when = dt.datetime(2026, 11, 26, 20, 0, tzinfo=dt.timezone.utc).timestamp()  # 05:00 next day in Seoul
            repo, _oid = _repo_with_commit(Path(td), "r", when=when)
            cache = IncrementalCache(Path(td) / "c.sqlite")
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}):
                a = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Asia/Seoul"}):
                b = joiner._fetch_repo_commits_cached(str(repo), "Projects", "r", cache)
            cache.close()
            self.assertEqual((a[0]["day"], b[0]["day"]), ("2026-11-26", "2026-11-27"))

    def test_revert_on_a_linked_worktree_branch_invalidates_survival_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root, "main-repo", "base", when=time.time() - 7200)
            cdb = root / "c.sqlite"
            commits = joiner._fetch_repo_commits_cached(str(repo), "Projects", "main-repo", None)
            rmap = {str(repo): ("Projects", "main-repo")}

            def build():
                build_observatory_ir(
                    sessions=[], commits=commits, episodes=[], repo_map=rmap, harvest_stats={},
                    discover_repos=False, compute_survival=True, cache_db=cdb,
                )

            with mock.patch.object(joiner, "scan_repo_reverts", wraps=joiner.scan_repo_reverts) as spy:
                build()
                n1 = spy.call_count
                build()
                n2 = spy.call_count
                wt = root / "wt"
                _git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
                (wt / "b.txt").write_text("x\n", encoding="utf-8")
                _git(wt, "add", "b.txt")
                _git(wt, "commit", "-q", "-m", 'Revert "base"')
                build()
                n3 = spy.call_count
            self.assertEqual((n1, n2), (1, 1))  # unchanged repo: served from cache
            self.assertEqual(n3, 2)  # a ref moved elsewhere: recomputed

    def test_cache_open_refuses_a_symlinked_db_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim.bin"
            victim.write_bytes(b"keep")
            link = root / "harvest_cache.sqlite"
            _symlink_or_skip(self, victim, link)
            with self.assertRaises(OSError):
                IncrementalCache(link)
            self.assertEqual(victim.read_bytes(), b"keep")

    @unittest.skipIf(os.name == "nt", POSIX_MODES)
    def test_cache_parent_directory_is_owner_only(self):
        with tempfile.TemporaryDirectory() as td:
            parent = Path(td) / "obs"
            parent.mkdir(mode=0o755)
            os.chmod(parent, 0o755)
            IncrementalCache(parent / "harvest_cache.sqlite").close()
            self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o700)


# --------------------------------------------------------------------------- #10 / suspicions
class TestFailClosedAndSuspicions(unittest.TestCase):
    def test_unknown_tier_is_never_verified(self):
        self.assertNotEqual(joiner.attribution_for_tier("SOMETHING_NEW"), "VERIFIED_OUTCOME")
        self.assertEqual(joiner.attribution_for_tier("EXACT_HOOK_OID"), "VERIFIED_OUTCOME")

    def test_session_to_dict_has_no_transcript_oids(self):  # suspicion 3
        s = _claude_session("s", T0, REPO)
        s.transcript_oids = ["deadbeefcafe"]
        self.assertNotIn("transcript_oids", s.to_dict())
        self.assertNotIn("deadbeefcafe", json.dumps(s.to_dict()))

    def test_doctor_needs_no_git_subprocess(self):  # suspicion 1
        from tokenblame import hooks

        with mock.patch.object(subprocess, "run", side_effect=AssertionError("git called")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("git called")):
            hooks.run_doctor() if hasattr(hooks, "run_doctor") else None

    def test_store_never_writes_through_a_symlink_and_is_owner_only(self):  # suspicion 2
        from tokenblame.store import write_observatory_store

        s = _claude_session("s", T0, REPO)
        ir = _ir([s], [_commit_dict("f" * 40, T0 + 3600, REPO)])
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old = os.umask(0o022)
            try:
                db = root / "ok" / "observatory.sqlite"
                write_observatory_store(db, ir, [s], [], [])
            finally:
                os.umask(old)
            if os.name != "nt":  # POSIX_MODES
                self.assertEqual(stat.S_IMODE(db.stat().st_mode) & 0o077, 0)
            conn = sqlite3.connect(str(db))
            attrs = [r[0] for r in conn.execute("SELECT attribution FROM sessions_fact")]
            conn.close()
            self.assertEqual(attrs, ["WINDOW_OUTCOME"])
            victim = root / "victim.bin"
            victim.write_bytes(b"keep")
            link = root / "obs.sqlite"
            _symlink_or_skip(self, victim, link)
            with self.assertRaises(OSError):
                write_observatory_store(link, ir, [s], [], [])
            self.assertEqual(victim.read_bytes(), b"keep")

    def test_pyproject_has_no_personal_path(self):  # suspicion 4
        text = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn("/Users/", text)
        self.assertNotIn("~/", text)


# --------------------------------------------------------------------------- owner decisions
class TestOwnerDecisions(unittest.TestCase):
    ROOT = Path(__file__).resolve().parent.parent

    def test_docs_carry_no_unreproducible_performance_numbers(self):
        for name in ("README.md", "ROADMAP.md"):
            text = (self.ROOT / name).read_text(encoding="utf-8")
            self.assertNotRegex(text, r"86\s+repos", name)
            self.assertNotRegex(text, r"(?i)\b\d+(\.\d+)?\s*(ms|milliseconds?)\b", name)
            self.assertNotRegex(text, r"(?i)latency", name)

    def test_nocheat_reader_is_opt_in_and_documented(self):
        from tokenblame import cli

        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            (out / "nocheat_verdicts.jsonl").write_text(json.dumps({"verdict": "PASS"}) + "\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("TOKENBLAME_NOCHEAT", None)
                self.assertEqual(cli.nocheat_verdicts_for(out), [])
            with mock.patch.dict(os.environ, {"TOKENBLAME_NOCHEAT": "1"}):
                self.assertEqual(len(cli.nocheat_verdicts_for(out)), 1)
        readme = (self.ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("TOKENBLAME_NOCHEAT", readme)


if __name__ == "__main__":
    unittest.main()
