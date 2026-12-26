"""Integrity-claim reproductions (lane axiom/integrity, 2026-11-28).

Each test encodes the DESIRED behaviour of one claim (TOKENBLAME_ROADMAP_VS_CODE.md and the
2026-11-29 multi-repo audit, tokenblame section). The pre-fix run against commit 334c83a is
recorded in the lane's REPORT_CODEX.md; tests that already passed there are recorded as
"not reproduced" (pinned regression guards), not as fixes.
"""
from __future__ import annotations

import datetime as dt
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import threading
import tomllib
import unittest
from unittest import mock

from tokenblame.harvesters import PARSER_REVISION, IncrementalCache

try:  # absent on the pre-fix baseline: the test then fails instead of the whole module
    from tokenblame.harvesters import harvest_cache_path
except ImportError:  # pragma: no cover
    harvest_cache_path = None
from tokenblame.joiner import _fetch_repo_commits_cached, build_observatory_ir
from tokenblame.provenance import load_commit_provenance, record_hook_invocation
from tokenblame.redact import _sanitize_forensics
from tokenblame.schema import SessionRecord, TokenBuckets

PKG = Path(__file__).resolve().parent.parent / "tokenblame"

#: What every git child gets, whatever the repository, the user or the environment says (keys are case-insensitive).
PINS = {"log.showsignature": "false", "core.fsmonitor": "", "diff.submodule": "short", "fetch.bundleuri": ""}
FENCE = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none", "GIT_TERMINAL_PROMPT": "0"}


def assert_git_call_is_closed(tc: unittest.TestCase, cmd: list, env, extra: dict | None = None) -> None:
    """The pins are in force (once each: a later `-c` with the same key would win) and no other GIT_* is there."""
    tc.assertIn("--no-optional-locks", cmd, cmd)
    settings = [cmd[i + 1].partition("=") for i in range(len(cmd) - 1) if cmd[i] == "-c"]
    given = [(k.lower(), v) for k, _, v in settings if k.lower() in PINS]
    tc.assertEqual(sorted(given), sorted(PINS.items()), cmd)
    tc.assertIsNotNone(env, cmd)
    tc.assertEqual({k: v for k, v in env.items() if k.startswith("GIT_")}, {**FENCE, **(extra or {})}, cmd)


def _symlink_or_skip(tc: unittest.TestCase, target: Path, link: Path, is_dir: bool = False) -> None:
    """os.symlink, or skip the test where the OS refuses (Windows without the symlink privilege)."""
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except (OSError, NotImplementedError) as e:
        tc.skipTest(f"cannot create a symlink here: {e}")


def _session(sid: str, epoch: float, repo_root: str) -> SessionRecord:
    return SessionRecord(
        session_id=sid, provider="claude", model="claude-opus-5-5",
        status="MEASURED", bucket_fidelity="4_bucket", day="2026-11-26",
        timestamp="2026-11-26T09:00:00+09:00", epoch_sec=epoch,
        cwd=repo_root, buckets=TokenBuckets(visible_output=18_000),
    )


class TestStageSeparation(unittest.TestCase):
    """Claim 1: a commit 10h after the session, no receipt, must not be 'verified'."""

    def _ir_for_commit_offset(self, hours: float):
        repo_root = "/Users/me/projects/stage-repo"
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        oid = "d" * 40
        s = _session("sess-late", t0, repo_root)
        commit = {
            "oid": oid, "short_oid": oid[:8], "day": "2026-11-26",
            "epoch_sec": t0 + hours * 3600.0,
            "clock_ts": "2026-11-26T19:00:00+09:00",
            "lanes": ["Projects"], "repos": ["stage-repo"], "repo_root": repo_root,
            "subject": "human commit made much later",
        }
        ir = build_observatory_ir(
            sessions=[s], commits=[commit], episodes=[],
            repo_map={repo_root: ("Projects", "stage-repo")},
            harvest_stats={}, provenance_records=[], discover_repos=False,
        )
        return s, ir

    def test_late_human_commit_is_window_tier_not_verified(self):
        s, _ir = self._ir_for_commit_offset(10.0)
        # Observed today (expected to reproduce): tier is the time-window heuristic ...
        self.assertEqual(s.causality_tier, "TIME_WINDOW_HEURISTIC")
        # ... but the attribution name claims verification. Desired: it must not.
        self.assertNotEqual(s.attribution, "VERIFIED_OUTCOME")

    def test_stage_names_are_distinct_per_tier(self):
        s, _ir = self._ir_for_commit_offset(10.0)
        self.assertEqual(s.attribution, "WINDOW_OUTCOME")

    def test_ir_reports_per_stage_commit_counts(self):
        _s, ir = self._ir_for_commit_offset(10.0)
        stages = ir["totals"].get("commit_stage_counts")
        self.assertIsInstance(stages, dict)
        self.assertEqual(stages.get("WINDOW"), 1)
        self.assertEqual(stages.get("EXACT", 0), 0)


class TestShareableKeepsLoopNames(unittest.TestCase):
    """Claim 1b: --shareable must not fold FAILURE_LOOP / ITERATION_LOOP into RETRY_LOOP."""

    def test_failure_and_iteration_loop_survive_redaction(self):
        for raw, head in (
            ("FAILURE_LOOP(Bash:pytest x6, err=4/9)", "FAILURE_LOOP"),
            ("ITERATION_LOOP(Bash:pytest x4, ok=4/8)", "ITERATION_LOOP"),
        ):
            out = _sanitize_forensics({"loop_warning": raw})
            self.assertTrue(
                str(out["loop_warning"]).startswith(head),
                f"{raw!r} became {out['loop_warning']!r}",
            )

    def test_unsafe_loop_text_is_still_redacted(self):
        out = _sanitize_forensics({"loop_warning": "FAILURE_LOOP(/Users/me/secret x3, err=1/3)"})
        self.assertNotIn("/Users/me", str(out["loop_warning"]))


POSIX_MODES = "POSIX mode bits: Windows has no group/other bits (ACLs instead)"


@unittest.skipIf(os.name == "nt", POSIX_MODES)
class TestCachePermissions(unittest.TestCase):
    """Claim 3: README says artifacts are 0600; harvest_cache.sqlite is created with the umask."""

    def test_harvest_cache_is_owner_only(self):
        old = os.umask(0o022)
        try:
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / "harvest_cache.sqlite"
                cache = IncrementalCache(db)
                cache.conn.commit()
                cache.conn.close()
                mode = stat.S_IMODE(db.stat().st_mode)
                self.assertEqual(mode & 0o077, 0, f"mode is {oct(mode)}")
        finally:
            os.umask(old)


class TestNoOwnerOnlyDefaults(unittest.TestCase):
    """Claim 5: the public package must not hard-code the owner's directories or tools."""

    BANNED = (
        r"warmlogic",
        r"research-workbench",
        r"Resonance",
        r"Orca",
        r"ORCA_",
        r'"lanes",\s*"code"',
    )

    def test_package_source_has_no_owner_words(self):
        hits = []
        for p in sorted(PKG.glob("*.py")):
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if p.name == "provenance.py" and "orca_pane_key" in line:
                    continue  # read-only legacy ledger field; same allowlist as tests/owner_scan.py
                for pat in self.BANNED:
                    if re.search(pat, line, re.IGNORECASE):
                        hits.append(f"{p.name}:{n}: {pat}")
        self.assertEqual(hits, [])


_GIT_IDENT = {
    "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@example.com",
}


def _git(repo, *args, env_extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(_GIT_IDENT)
    env.update(env_extra or {})
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _repo_with_commit(root: Path, name="demo", msg="fresh commit", when=None):
    repo = root / name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    extra = {"GIT_AUTHOR_DATE": str(int(when)), "GIT_COMMITTER_DATE": str(int(when))} if when else None
    _git(repo, "commit", "-q", "-m", msg, env_extra=extra)
    return repo, _git(repo, "rev-parse", "HEAD")


def _hook_payload(repo, oid, session="sess-1", msg="fresh commit", stdout=True):
    resp = {"exit_code": 0}
    if stdout:
        resp["stdout"] = f"[main {oid[:7]}] {msg}\n 1 file changed"
    return json.dumps({
        "session_id": session, "cwd": str(repo),
        "tool_input": {"command": f"git commit -m '{msg}'"},
        "tool_response": resp,
    })


class TestRecorderRepairs(unittest.TestCase):
    """Roadmap item 2: ledger path protection, lock, full dedup, env hygiene, EXACT gating."""

    def test_symlinked_ledger_is_not_written_through(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            victim = root / "victim.txt"
            victim.write_text("keep\n", encoding="utf-8")
            spool = root / "ledger" / "commit_provenance.jsonl"
            spool.parent.mkdir()
            _symlink_or_skip(self, victim, spool)
            out = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(out, [])
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")

    def test_hardlinked_ledger_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            victim = root / "victim.txt"
            victim.write_text("keep\n", encoding="utf-8")
            spool = root / "ledger" / "commit_provenance.jsonl"
            spool.parent.mkdir()
            os.link(victim, spool)
            out = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(out, [])
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep\n")

    def test_dedup_checks_the_whole_ledger_not_a_50_line_tail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            first = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(len(first), 1)
            with spool.open("a", encoding="utf-8") as f:
                for i in range(80):
                    f.write(json.dumps({"commit_oid": f"{i:040x}", "session_id": f"other-{i}"}) + "\n")
            again = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(again, [])
            self.assertEqual(sum(1 for ln in spool.read_text().splitlines() if oid in ln), 1)

    def test_concurrent_hooks_write_one_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            payload = _hook_payload(repo, oid)
            barrier = threading.Barrier(8)
            results = []

            def worker():
                barrier.wait()
                results.append(len(record_hook_invocation(payload, "claude", spool_path=spool)))

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sum(results), 1, results)
            self.assertEqual(len([ln for ln in spool.read_text().splitlines() if ln.strip()]), 1)

    def test_torn_last_line_does_not_swallow_the_next_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            spool = root / "commit_provenance.jsonl"
            spool.write_text('{"commit_oid": "torn', encoding="utf-8")  # crash mid-write, no newline
            written = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(len(written), 1)
            self.assertEqual([r["commit_oid"] for r in load_commit_provenance(spool)], [oid])

    def test_inherited_git_env_does_not_redirect_provenance(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root, "right")
            other, _other_oid = _repo_with_commit(root, "wrong", msg="other")
            spool = root / "commit_provenance.jsonl"
            with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
                written = record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual([w["commit_oid"] for w in written], [oid])

    def test_every_child_git_call_uses_no_optional_locks_and_clean_env(self):
        seen = []
        real_run = subprocess.run

        def spy(cmd, *a, **kw):
            if cmd and cmd[0] == "git":
                seen.append((list(cmd), kw.get("env")))
            return real_run(cmd, *a, **kw)

        with tempfile.TemporaryDirectory() as td:
            repo, _oid = _repo_with_commit(Path(td))
            with mock.patch.object(subprocess, "run", spy), mock.patch.dict(os.environ, {"GIT_INDEX_FILE": "/nonexistent"}):
                _fetch_repo_commits_cached(str(repo), "Projects", "demo", None)
        self.assertTrue(seen)
        for cmd, env in seen:
            assert_git_call_is_closed(self, cmd, env)

    @unittest.skipIf(os.name == "nt", POSIX_MODES)
    def test_existing_parent_directory_is_tightened_to_0700(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, oid = _repo_with_commit(root)
            parent = root / "ledger"
            parent.mkdir(mode=0o755)
            os.chmod(parent, 0o755)
            spool = parent / "commit_provenance.jsonl"
            record_hook_invocation(_hook_payload(repo, oid), "claude", spool_path=spool)
            self.assertEqual(stat.S_IMODE(parent.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(spool.stat().st_mode), 0o600)


def _claude_session(sid, epoch, repo_root, day="2026-11-26"):
    return SessionRecord(
        session_id=sid, provider="claude", model="claude-opus-5-5",
        status="MEASURED", bucket_fidelity="4_bucket", day=day,
        timestamp="2026-11-26T09:00:00+09:00", epoch_sec=epoch,
        cwd=repo_root, buckets=TokenBuckets(visible_output=18_000),
    )


def _commit_dict(oid, epoch, repo_root, subject="c"):
    return {
        "oid": oid, "short_oid": oid[:8], "day": "2026-11-26", "epoch_sec": epoch,
        "clock_ts": "2026-11-26T09:05:00+09:00", "lanes": ["Projects"], "repos": ["r"],
        "repo_root": repo_root, "subject": subject,
    }


def _receipt(oid, sid, repo_root, epoch, **extra):
    rec = {
        "commit_oid": oid, "session_id": sid, "repo_root": repo_root,
        "epoch_sec": epoch, "ambiguous": False,
    }
    rec.update(extra)
    return rec


class TestExactGating(unittest.TestCase):
    REPO = "/Users/me/projects/gate-repo"

    def _ir(self, sessions, commits, receipts):
        return build_observatory_ir(
            sessions=sessions, commits=commits, episodes=[],
            repo_map={self.REPO: ("Projects", "gate-repo")},
            harvest_stats={}, provenance_records=receipts, discover_repos=False,
            # writer v3 (#330): receipts grant EXACT only via the opt-in, pre-cutover legacy fallback
            legacy_receipt_fallback=True, legacy_cutover_epoch=4_102_444_800.0,
        )

    def test_receipt_without_oid_source_is_never_exact(self):
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        oid = "a" * 40
        s = _claude_session("s-old", t0, self.REPO)
        self._ir([s], [_commit_dict(oid, t0 + 300, self.REPO)], [_receipt(oid, "s-old", self.REPO, t0 + 300)])
        self.assertNotEqual(s.causality_tier, "EXACT_HOOK_OID")

    def test_stdout_oid_receipt_is_exact(self):
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        oid = "a" * 40
        s = _claude_session("s-ok", t0, self.REPO)
        self._ir([s], [_commit_dict(oid, t0 + 300, self.REPO)],
                 [_receipt(oid, "s-ok", self.REPO, t0 + 300, oid_source="stdout_oid")])
        self.assertEqual(s.causality_tier, "EXACT_HOOK_OID")
        self.assertEqual(s.attribution, "VERIFIED_OUTCOME")

    def test_two_sessions_claiming_one_commit_are_both_demoted(self):
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        oid = "b" * 40
        sa = _claude_session("s-A", t0, self.REPO)
        sb = _claude_session("s-B", t0 + 5, self.REPO)
        recs = [
            _receipt(oid, "s-A", self.REPO, t0 + 300, oid_source="stdout_oid"),
            _receipt(oid, "s-B", self.REPO, t0 + 301, oid_source="stdout_oid"),
        ]
        self._ir([sa, sb], [_commit_dict(oid, t0 + 300, self.REPO)], recs)
        self.assertNotEqual(sa.causality_tier, "EXACT_HOOK_OID")
        self.assertNotEqual(sb.causality_tier, "EXACT_HOOK_OID")
        self.assertNotEqual(sa.attribution, "VERIFIED_OUTCOME")
        self.assertNotEqual(sb.attribution, "VERIFIED_OUTCOME")


class TestWave1Claims(unittest.TestCase):
    REPO = "/Users/me/projects/wave-repo"

    def test_session_base_commit_in_git_sha_is_not_attributed(self):
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        base = "c" * 40
        s = _claude_session("s-codex", t0, self.REPO)
        s.git_sha = base
        ir = build_observatory_ir(
            sessions=[s], commits=[_commit_dict(base, t0 - 5 * 86400.0, self.REPO, "human base")],
            episodes=[], repo_map={self.REPO: ("Projects", "wave-repo")},
            harvest_stats={}, discover_repos=False,
        )
        self.assertNotIn(base, s.linked_oids)
        self.assertNotEqual(s.attribution, "VERIFIED_OUTCOME")
        self.assertNotEqual(s.attribution, "SHA_META_OUTCOME")
        self.assertEqual(ir["totals"]["commit_stage_counts"]["UNLINKED"], 1)

    def test_git_sha_of_a_commit_made_during_the_session_is_sha_meta(self):
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        oid = "e" * 40
        s = _claude_session("s-codex2", t0, self.REPO)
        s.git_sha = oid
        build_observatory_ir(
            sessions=[s], commits=[_commit_dict(oid, t0 + 600, self.REPO)], episodes=[],
            repo_map={self.REPO: ("Projects", "wave-repo")}, harvest_stats={}, discover_repos=False,
        )
        self.assertEqual(s.causality_tier, "GIT_SHA_META")
        self.assertEqual(s.attribution, "SHA_META_OUTCOME")

    def test_shareable_hides_third_party_mcp_tool_names(self):
        secret = "mcp__acme_corp_secret_billing__export_pii"
        fx = {
            "tool_counts": {secret: 3, "Bash": 2},
            "top_spikes": [{"turn": 1, "out": 5, "fresh_in": 1, "cache_read": 0, "tools": [secret]}],
            "loop_warning": f"RETRY_LOOP({secret} x9)",
        }
        out = _sanitize_forensics(fx)
        blob = json.dumps(out)
        self.assertNotIn("acme", blob)
        self.assertNotIn("export_pii", blob)
        self.assertEqual(out["tool_counts"].get("Bash"), 2)
        self.assertTrue(str(out["loop_warning"]).startswith("RETRY_LOOP("))

    def test_cache_files_are_namespaced_by_parser_revision(self):
        out = Path("/x/obs")
        self.assertNotEqual(harvest_cache_path(out, "v2.0"), harvest_cache_path(out, "v2.2"))
        self.assertEqual(harvest_cache_path(out).name, f"harvest_cache.{PARSER_REVISION}.sqlite")

    def test_sharing_one_cache_file_across_revisions_wipes_it(self):
        """Mechanism behind the v2.0/v2.2 thrash: documents why the files must not be shared."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "harvest_cache.sqlite"
            with mock.patch("tokenblame.harvesters.PARSER_REVISION", "v2.0"):
                c = IncrementalCache(db)
                c.conn.execute(
                    "INSERT INTO file_cache(path, root_kind, mtime_ns, size, records_json) VALUES ('p','',1,1,'[]')"
                )
                c.conn.commit()
                c.conn.close()
            c2 = IncrementalCache(db)  # current revision opens the same file
            n = c2.conn.execute("SELECT COUNT(*) FROM file_cache").fetchone()[0]
            c2.conn.close()
            self.assertEqual(n, 0)

    def test_linked_worktree_commit_invalidates_the_commit_cache(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo, _oid = _repo_with_commit(root, "main-repo", "base")
            cache = IncrementalCache(root / "cache.sqlite")
            first = {c["oid"] for c in _fetch_repo_commits_cached(str(repo), "Projects", "main-repo", cache)}
            wt = root / "wt-branch"
            _git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
            (wt / "b.txt").write_text("x\n", encoding="utf-8")
            _git(wt, "add", "b.txt")
            _git(wt, "commit", "-q", "-m", "on linked branch")
            branch_oid = _git(wt, "rev-parse", "HEAD")
            wt2 = root / "wt-detached"
            _git(repo, "worktree", "add", "-q", "--detach", str(wt2))
            (wt2 / "c.txt").write_text("y\n", encoding="utf-8")
            _git(wt2, "add", "c.txt")
            _git(wt2, "commit", "-q", "-m", "on detached worktree")
            detached_oid = _git(wt2, "rev-parse", "HEAD")
            second = {c["oid"] for c in _fetch_repo_commits_cached(str(repo), "Projects", "main-repo", cache)}
            cache.close()
            self.assertEqual(len(first), 1)
            self.assertIn(branch_oid, second)
            self.assertIn(detached_oid, second)

    def test_ci_has_no_fixed_session_date(self):
        root = Path(__file__).resolve().parent.parent
        ci = "".join((root / n).read_text(encoding="utf-8") for n in (".github/workflows/ci.yml", "tests/smoke_check.py"))
        self.assertIn('"timestamp": session_ts', ci)
        fixed = re.findall(r'"timestamp":\s*"\d{4}-\d{2}-\d{2}', ci)
        self.assertEqual(fixed, [], "a literal session date ages out of `summary --days 30`")


class TestOneNameOneVersion(unittest.TestCase):
    def test_package_version_matches_pyproject(self):
        import tokenblame

        root = Path(__file__).resolve().parent.parent
        with (root / "pyproject.toml").open("rb") as config:
            version = tomllib.load(config)["project"]["version"]
        self.assertEqual(tokenblame.__version__, version)

    def test_cli_version_matches_package(self):
        import tokenblame
        from tokenblame.cli import main

        output = io.StringIO()
        with redirect_stdout(output), self.assertRaises(SystemExit) as exit_info:
            main(["--version"])
        self.assertEqual(exit_info.exception.code, 0)
        self.assertEqual(output.getvalue(), f"{tokenblame.__version__}\n")


class TestStageCounts(unittest.TestCase):
    def test_model_rows_split_stages(self):
        repo_root = "/Users/me/projects/stage2"
        t0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()
        oid = "f" * 40
        s = _claude_session("s-w", t0, repo_root)
        ir = build_observatory_ir(
            sessions=[s], commits=[_commit_dict(oid, t0 + 3600, repo_root)], episodes=[],
            repo_map={repo_root: ("Projects", "stage2")}, harvest_stats={}, discover_repos=False,
        )
        row = ir["models"][0]
        self.assertEqual((row["verified_sessions"], row["sha_meta_sessions"], row["window_sessions"]), (0, 0, 1))
        self.assertEqual(ir["totals"]["attribution_breakdown"]["WINDOW_OUTCOME"]["sessions"], 1)
        self.assertEqual(ir["totals"]["attribution_breakdown"]["VERIFIED_OUTCOME"]["sessions"], 0)


if __name__ == "__main__":
    unittest.main()
