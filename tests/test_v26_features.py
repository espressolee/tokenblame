"""Tests for TokenBlame v2.6.0: multi-host ledger merge, context-bloat break-even, and 30d cost per 100 surviving lines."""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import datetime as dt
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
for _p in (str(ROOT), str(TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import tokenblame  # noqa: E402
from tokenblame import cli  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.redact import build_shareable_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402
from tokenblame.schema import SessionRecord, TokenBuckets  # noqa: E402


def _make_session(
    sid: str,
    ts_iso: str,
    *,
    provider: str = "claude",
    model: str = "claude-opus-4-6",
    uncached_input: int = 10_000,
    cache_write: int = 20_000,
    cached_read: int = 200_000,
    visible_output: int = 8_000,
    reasoning_output: int = 2_000,
    turn_count: int = 10,
    status: str = "MEASURED",
    bucket_fidelity: str = "4_bucket",
    cwd: str | None = "/home/dev/projects/app",
) -> SessionRecord:
    d = dt.datetime.fromisoformat(ts_iso.replace("Z", "+00:00"))
    return SessionRecord(
        session_id=sid,
        provider=provider,
        model=model,
        status=status,
        bucket_fidelity=bucket_fidelity,
        day=d.date().isoformat(),
        timestamp=d.isoformat(),
        epoch_sec=d.timestamp(),
        cwd=cwd,
        request_count=turn_count,
        buckets=TokenBuckets(
            uncached_input=uncached_input,
            cache_write=cache_write,
            cached_read=cached_read,
            visible_output=visible_output,
            reasoning_output=reasoning_output,
        ),
    )


def _git(repo: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


class TestMultiHostLedgerMerge(unittest.TestCase):
    def test_export_ledger_is_prompt_and_path_free_and_4bucket_only(self):
        from tokenblame import ledger

        s_ok = _make_session(
            "sess-1",
            "2026-12-08T10:00:00Z",
            provider="claude",
            model="claude-opus-4-6",
            cwd="/home/alice/secret-client-repo",
        )
        s_ok.forensics = {
            "top_spikes": [{"turn": 1, "out": 1000, "fresh_in": 500, "cache_read": 1000, "tools": ["Bash:pytest"]}],
            "tool_counts": {"Bash:pytest": 3},
            "loop_warning": None,
        }
        s_unexp = _make_session(
            "sess-unexp",
            "2026-12-08T11:00:00Z",
            status="UNEXPOSED_LOCALLY",
            bucket_fidelity="estimated_transcript",
        )
        s_tot = _make_session(
            "sess-tot",
            "2026-12-08T12:00:00Z",
            status="MEASURED",
            bucket_fidelity="total_only",
        )
        s_path_model = _make_session(
            "sess-local-gguf",
            "2026-12-08T13:00:00Z",
            provider="opencode",
            model="/home/alice/weights/secret-model.gguf",
        )
        raw_dirty = {
            **s_ok.to_dict(),
            "prompt": "SECRET PROMPT TEXT",
            "command": "cat /home/alice/.ssh/id_rsa",
        }
        out_lines = ledger.export_ledger_records(
            [raw_dirty, s_unexp, s_tot, s_path_model],
            host_tag="linux-gpu-01",
        )
        self.assertEqual(len(out_lines), 2)
        blob = "\n".join(json.dumps(r) for r in out_lines)
        for leak in ("SECRET PROMPT TEXT", "/home/alice", "secret-client-repo", "id_rsa", "secret-model.gguf"):
            self.assertNotIn(leak, blob)
        required_keys = {
            "schema_version", "provider", "session_id", "host_tag", "model",
            "started_at", "ended_at", "turn_count", "uncached_input",
            "cache_write", "cached_read", "visible_output", "reasoning_output",
            "api_equiv_cost_usd",
        }
        self.assertEqual(set(out_lines[0].keys()), required_keys)
        self.assertEqual(out_lines[0]["host_tag"], "linux-gpu-01")
        self.assertTrue(out_lines[1]["model"].startswith("local-model-"))

    def test_export_ledger_never_embeds_os_hostname_by_default_and_rejects_path_host_tag(self):
        from tokenblame import ledger

        s = _make_session("s1", "2026-12-08T10:00:00Z")
        with mock.patch("socket.gethostname", return_value="secret-macbook.internal"):
            recs = ledger.export_ledger_records([s])
        self.assertIsNone(recs[0]["host_tag"])
        self.assertNotIn("secret-macbook", json.dumps(recs))

        for bad_tag in ("/Users/alice/host", "C:\\Users\\alice", "~/box", "host/sub"):
            with self.subTest(bad_tag=bad_tag):
                with self.assertRaises(ValueError):
                    ledger.export_ledger_records([s], host_tag=bad_tag)

    def test_import_ledger_validation_rejects_malformed_bool_negative_missing(self):
        from tokenblame import ledger

        valid_row = {
            "schema_version": "tokenblame-ledger/1.0",
            "provider": "claude",
            "session_id": "s-valid",
            "host_tag": "remote-1",
            "model": "claude-opus-4-6",
            "started_at": "2026-12-08T09:00:00Z",
            "ended_at": "2026-12-08T10:00:00Z",
            "turn_count": 5,
            "uncached_input": 1000,
            "cache_write": 2000,
            "cached_read": 3000,
            "visible_output": 400,
            "reasoning_output": 100,
            "api_equiv_cost_usd": 0.05,
        }
        bad_cases = [
            "not json at all",
            json.dumps([1, 2, 3]),
            json.dumps({**valid_row, "uncached_input": True}),
            json.dumps({**valid_row, "turn_count": False}),
            json.dumps({**valid_row, "cached_read": -5}),
            json.dumps({**valid_row, "api_equiv_cost_usd": -0.1}),
            json.dumps({**valid_row, "api_equiv_cost_usd": True}),
            json.dumps({k: v for k, v in valid_row.items() if k != "model"}),
        ]
        with tempfile.TemporaryDirectory() as td:
            for idx, line in enumerate(bad_cases):
                p = Path(td) / f"bad_{idx}.jsonl"
                p.write_text(line + "\n", encoding="utf-8")
                with self.subTest(idx=idx):
                    with self.assertRaises(ValueError):
                        ledger.load_imported_ledgers([p])

    def test_dedup_by_provider_session_id_is_idempotent_and_keeps_larger_or_newer(self):
        from tokenblame import ledger

        local = _make_session(
            "shared-1",
            "2026-12-08T09:00:00Z",
            uncached_input=1_000,
            cache_write=1_000,
            cached_read=1_000,
            visible_output=500,
            reasoning_output=0,
        )
        remote_bigger = {
            "schema_version": "tokenblame-ledger/1.0",
            "provider": "claude",
            "session_id": "shared-1",
            "host_tag": "gpu-box",
            "model": "claude-opus-4-6",
            "started_at": "2026-12-08T09:00:00Z",
            "ended_at": "2026-12-08T10:30:00Z",
            "turn_count": 12,
            "uncached_input": 2_000,
            "cache_write": 3_000,
            "cached_read": 50_000,
            "visible_output": 4_000,
            "reasoning_output": 1_000,
            "api_equiv_cost_usd": 0.1788,
        }
        remote_only = {
            **remote_bigger,
            "session_id": "remote-2",
            "ended_at": "2026-12-08T11:00:00Z",
        }
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "host1.jsonl"
            p2 = Path(td) / "host1_copy.jsonl"
            content = json.dumps(remote_bigger) + "\n" + json.dumps(remote_only) + "\n"
            p1.write_text(content, encoding="utf-8")
            p2.write_text(content, encoding="utf-8")

            merged, stats = ledger.merge_sessions_with_ledgers([local], [p1, p2])
            self.assertEqual(len(merged), 2)
            by_id = {s.session_id: s for s in merged}
            self.assertEqual(by_id["shared-1"].buckets.cached_read, 50_000)
            self.assertEqual(by_id["remote-2"].host_tag, "gpu-box")
            self.assertGreaterEqual(stats["deduplicated_rows"], 2)

    def test_cli_export_ledger_and_quota_and_build_import_shareable_redaction(self):
        s_local = _make_session(
            "local-s1",
            "2026-12-07T10:00:00Z",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=1_000_000, reasoning_output=0,  # $25.00
        )
        s_remote = _make_session(
            "remote-s2",
            "2026-12-07T14:00:00Z",
            provider="custom-corp-agent",
            model="/home/bob/weights/private.gguf",
            uncached_input=0, cache_write=0, cached_read=0,
            visible_output=1_000_000, reasoning_output=0,
        )
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            out_dir = td_p / "obs"
            remote_out = td_p / "remote_obs"
            remote_jsonl = td_p / "remote.jsonl"
            env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENBLAME_")}
            env.update({"HOME": td, "USERPROFILE": td, "TOKENBLAME_TZ": "UTC"})

            with mock.patch.dict(os.environ, env, clear=True):
                # Export from remote session list via mocked harvest_all
                with mock.patch.object(cli, "harvest_all", return_value=([s_remote], {"files_scanned": 1})), \
                        mock.patch.object(cli, "load_git_worklog", return_value=([], {})), \
                        mock.patch.object(cli, "load_episodes", return_value=[]):
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc_exp = cli.main([
                            "export-ledger",
                            "--out-dir", str(remote_out),
                            "--output", str(remote_jsonl),
                            "--host-tag", "corp-ssh-node",
                            # rc5: was "7", which drops the fixed 2026-12-07T14:00Z fixture once the wall clock
                            # passes 2026-12-14T14:00Z (a pre-existing clock dependency, red on rc4 too).
                            "--since", "3650",
                            "--json",
                        ])
                    self.assertEqual(rc_exp, 0)
                    exp_res = json.loads(buf.getvalue())
                    self.assertEqual(exp_res["exported"], 1)
                    self.assertTrue(remote_jsonl.is_file())
                    self.assertNotIn("/home/bob", remote_jsonl.read_text(encoding="utf-8"))

                # Import into local build + shareable redaction
                with mock.patch.object(cli, "harvest_all", return_value=([s_local], {"files_scanned": 1})), \
                        mock.patch.object(cli, "load_git_worklog", return_value=([], {})), \
                        mock.patch.object(cli, "load_episodes", return_value=[]):
                    buf_b = io.StringIO()
                    with redirect_stdout(buf_b):
                        rc_b = cli.main([
                            "build",
                            "--out-dir", str(out_dir),
                            "--import-ledger", str(remote_jsonl),
                            "--import-ledger", str(remote_jsonl),  # duplicate must not double-count
                            "--shareable",
                            "--json",
                        ])
                    self.assertEqual(rc_b, 0)
                    b_res = json.loads(buf_b.getvalue())
                    self.assertEqual(b_res["totals"]["measured_4bucket_sessions"], 2)
                    s_ir = json.loads((out_dir / "shareable-ir.json").read_text(encoding="utf-8"))
                    s_html = (out_dir / "shareable-observatory.html").read_text(encoding="utf-8")
                    for leak in ("corp-ssh-node", "custom-corp-agent", "private.gguf", "/home/bob"):
                        self.assertNotIn(leak, json.dumps(s_ir))
                        self.assertNotIn(leak, s_html)

                # Import into quota (local $25 + remote $25 if priced, let's test with a priced claude remote too)
                remote_priced_jsonl = td_p / "remote_priced.jsonl"
                remote_priced_jsonl.write_text(json.dumps({
                    "schema_version": "tokenblame-ledger/1.0",
                    "provider": "claude",
                    "session_id": "remote-priced-1",
                    "host_tag": "wsl-box",
                    "model": "claude-opus-4-6",
                    "started_at": "2026-12-07T15:00:00Z",
                    "ended_at": "2026-12-07T16:00:00Z",
                    "turn_count": 4,
                    "uncached_input": 0,
                    "cache_write": 0,
                    "cached_read": 0,
                    "visible_output": 1_000_000,
                    "reasoning_output": 0,
                    "api_equiv_cost_usd": 25.0,
                }) + "\n", encoding="utf-8")
                with mock.patch.object(cli, "harvest_all", return_value=([s_local], {"files_scanned": 1})), \
                        mock.patch.object(cli, "load_git_worklog", return_value=([], {})), \
                        mock.patch.object(cli, "load_episodes", return_value=[]):
                    # Rebuild clean local store without remote_jsonl first
                    with redirect_stdout(io.StringIO()):
                        cli.main(["build", "--out-dir", str(out_dir)])
                    buf_q = io.StringIO()
                    with redirect_stdout(buf_q):
                        rc_q = cli.main([
                            "quota",
                            "--out-dir", str(out_dir),
                            "--reset-anchor", "2026-12-06T00:00:00Z",
                            "--used-pct", "50",
                            "--as-of", "2026-12-08T00:00:00Z",
                            "--import-ledger", str(remote_priced_jsonl),
                            "--json",
                        ])
                    self.assertEqual(rc_q, 0)
                    q_res = json.loads(buf_q.getvalue())
                    self.assertEqual(q_res["window_sessions"], 2)
                    self.assertAlmostEqual(q_res["window_api_equiv_usd"], 50.0, places=2)
                    self.assertAlmostEqual(q_res["estimated_100pct_usd"], 100.0, places=2)

                # Invalid ledger passed to build / quota exits 2
                bad_jsonl = td_p / "bad.jsonl"
                bad_jsonl.write_text('{"bad": true}\n', encoding="utf-8")
                with redirect_stderr(io.StringIO()):
                    rc_bad = cli.main(["build", "--out-dir", str(out_dir), "--import-ledger", str(bad_jsonl)])
                self.assertEqual(rc_bad, 2)


class TestContextBloatBreakEven(unittest.TestCase):
    def test_bloat_days_includes_cutoff_before_ranking(self):
        today = dt.datetime.now(cli.resolve_local_tz()).date()
        rows = [_make_session(f"day-{age}", (today - dt.timedelta(days=age)).isoformat() + "T12:00:00Z",
                              cached_read=(age + 1) * 1_000_000).to_dict() for age in range(3)]
        for age, row in enumerate(rows):
            row["day"] = (today - dt.timedelta(days=age)).isoformat()
        with mock.patch.object(cli, "_load_quota_rows", return_value=rows):
            for days, expected in [(None, 3), (2, 2), (1, 1)]:
                args = [] if days is None else ["--days", str(days)]
                with self.subTest(days=days), redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(cli.main(["bloat", "--json", "--no-refresh", *args]), 0)
                    result = json.loads(out.getvalue())
                    self.assertEqual(result["evaluated_sessions"], expected)
                    self.assertEqual({r["session_id"] for r in result["top_sessions"]},
                                     {f"day-{age}" for age in range(expected)})

    def test_invalid_days_rejected_before_loading(self):
        with mock.patch.object(cli, "_load_quota_rows") as load, redirect_stderr(io.StringIO()):
            for value in ("0", "-1"):
                with self.subTest(value=value):
                    self.assertEqual(cli.main(["bloat", "--days", value]), 2)
            load.assert_not_called()

    def test_bloat_math_and_zero_cache_write_guard(self):
        from tokenblame import bloat

        # claude-opus-4-6: r_cw = $6.25/1M, r_cr = $0.50/1M -> ratio r_cw/r_cr = 12.5
        # With seed_tokens = 20_000:
        # restart_cost_usd = 20_000 * 6.25 / 1e6 = $0.125
        # break_even_cache_read_tokens = 20_000 * 12.5 = 250_000
        # 41 turns, total cached_read = 20_000 * 40 + 1_000_000 = 1_800_000
        # -> excess = 1_000_000 -> bloat_tax = $0.50 -> break_even_turn = 21
        s_bloated = _make_session(
            "sess-bloated",
            "2026-12-08T10:00:00Z",
            model="claude-opus-4-6",
            turn_count=41,
            uncached_input=5_000,
            cache_write=20_000,
            cached_read=1_800_000,
            visible_output=10_000,
        )
        res_s = bloat.analyze_session_bloat(s_bloated.to_dict(), seed_tokens=20_000)
        self.assertEqual(res_s["seed_tokens"], 20_000)
        self.assertAlmostEqual(res_s["restart_cost_usd"], 0.125, places=6)
        self.assertAlmostEqual(res_s["break_even_cache_read_tokens"], 250_000.0, places=2)
        self.assertEqual(res_s["break_even_turn"], 21)
        self.assertAlmostEqual(res_s["context_bloat_tax_usd"], 0.50, places=4)
        self.assertGreater(res_s["estimated_rotations_recoverable_usd"], 0.0)
        self.assertTrue(res_s["should_rotate"])

        # cache_write == 0 guard (e.g. Gemini implicit caching)
        s_no_cw = _make_session(
            "sess-gemini-nocw",
            "2026-12-08T11:00:00Z",
            provider="gemini_cli",
            model="gemini-2.5-pro",
            turn_count=30,
            uncached_input=40_000,
            cache_write=0,
            cached_read=1_500_000,
            visible_output=12_000,
        )
        res_nocw = bloat.analyze_session_bloat(s_no_cw.to_dict())
        self.assertEqual(res_nocw["status"], "MEASURED")
        self.assertGreaterEqual(res_nocw["seed_tokens"], 0)
        self.assertGreaterEqual(res_nocw["context_bloat_tax_usd"], 0.0)

        # Trajectory-based exact break-even turn
        row_traj = s_bloated.to_dict()
        row_traj["turn_trajectory"] = [
            {"cache_write": 20_000 if t == 0 else 0, "cached_read": 20_000 + t * 25_000}
            for t in range(12)
        ]
        # Excess per turn: 0, 25k, 50k, 75k, 100k, 125k (cum at turn 6 = 375k >= 250k; turn 5 = 250k!)
        res_traj = bloat.analyze_session_bloat(row_traj)
        self.assertEqual(res_traj["break_even_turn"], 5)

    def test_cli_bloat_json_and_dashboard_shareable_redaction(self):
        s_priv = _make_session(
            "secret-sess-99",
            "2026-12-08T10:00:00Z",
            provider="custom-provider",
            model="/home/alice/weights/my-local-model.gguf",
            turn_count=41,
            cache_write=20_000,
            cached_read=1_800_000,
            cwd="/home/alice/secret-repo",
        )
        s_pub = _make_session(
            "sess-pub-1",
            "2026-12-08T12:00:00Z",
            provider="claude",
            model="claude-sonnet-4-6",
            turn_count=41,
            cache_write=20_000,
            cached_read=1_800_000,
            cwd="/home/dev/projects/demo-app",
        )
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "obs"
            out_dir.mkdir()
            ir = build_observatory_ir(
                sessions=[s_priv, s_pub],
                commits=[],
                episodes=[],
                repo_map={"/home/alice/secret-repo": ("SecretLane", "secret-repo")},
                harvest_stats={},
                discover_repos=False,
                compute_survival=False,
            )
            (out_dir / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["bloat", "--out-dir", str(out_dir), "--top", "5", "--min-turns", "10", "--seed-tokens", "20000", "--json"])
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertGreater(rep["total_context_bloat_tax_usd"], 0.0)
            self.assertEqual(len(rep["top_sessions"]), 2)

            s_ir = build_shareable_ir(ir, salt="bloat-salt")
            s_html = render_observatory_html(s_ir)
            self.assertIn('id="context-bloat"', s_html)
            for leak in ("secret-sess-99", "SecretLane", "secret-repo", "my-local-model.gguf", "/home/alice", "custom-provider"):
                self.assertNotIn(leak, json.dumps(s_ir))
                self.assertNotIn(leak, s_html)


class TestSurvivingEfficiency30d(unittest.TestCase):
    def _build_repo_with_commits(self, root: Path, base_epoch: float):
        repo = root / "eff-repo"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "commit.gpgsign", "false")
        commits: list[dict] = []
        lines: list[str] = []
        # Create 6 mature commits (45..35 days before as_of) with 25 lines each = 150 lines,
        # plus 2 heuristic commits (same mature age) and 2 immature commits (5 days old)
        as_of = base_epoch + 60 * 86400.0
        for idx in range(10):
            if idx < 8:
                ep = base_epoch + idx * 2 * 86400.0  # aged 46..60 days at as_of
            else:
                ep = as_of - 5 * 86400.0  # immature (<30d)
            stamp = dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            fname = f"mod_{idx}.py"
            body = "\n".join(
                f"def func_{idx}_{line_i}(arg):\n    return arg + {idx * 100 + line_i}"
                for line_i in range(13)  # 26 substantive lines per commit
            ) + "\n"
            (repo / fname).write_text(body, encoding="utf-8")
            _git(repo, "add", fname)
            _git(repo, "commit", "-q", "-m", f"feat: commit {idx}", env_extra={"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})
            oid = _git(repo, "rev-parse", "HEAD")
            commits.append({
                "oid": oid,
                "short_oid": oid[:8],
                "day": dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).date().isoformat(),
                "epoch_sec": ep,
                "committer_epoch": ep,
                "clock_ts": stamp,
                "lanes": ["Projects"],
                "repos": ["eff-repo"],
                "repo_root": str(repo.resolve()),
                "subject": f"feat: commit {idx}",
            })
        return repo, commits, as_of

    def test_confirmed_only_30d_efficiency_excludes_window_heuristic_and_guards_small_sample(self):
        base_epoch = dt.datetime(2026, 10, 1, 12, 0, tzinfo=dt.timezone.utc).timestamp()
        with tempfile.TemporaryDirectory() as td:
            repo, commits, as_of = self._build_repo_with_commits(Path(td), base_epoch)
            repo_str = str(repo.resolve())
            sessions: list[SessionRecord] = []
            receipts: list[dict] = []

            # Model A (claude-opus-4-6): 6 confirmed mature commits (5 EXACT_HOOK_OID + 1 GIT_SHA_META)
            # Each session: 400,000 visible_output @ $25/1M = $10.00 -> 6 * $10 = $60.00
            for idx in range(6):
                c = commits[idx]
                s_ep = c["epoch_sec"] - 600.0
                sid = f"s-conf-{idx}"
                s = _make_session(
                    sid,
                    dt.datetime.fromtimestamp(s_ep, tz=dt.timezone.utc).isoformat(),
                    provider="claude",
                    model="claude-opus-4-6",
                    uncached_input=0, cache_write=0, cached_read=0,
                    visible_output=400_000, reasoning_output=0,
                    cwd=repo_str,
                )
                if idx < 5:
                    receipts.append({
                        "commit_oid": c["oid"],
                        "session_id": sid,
                        "repo_root": repo_str,
                        "epoch_sec": c["epoch_sec"],
                        "ambiguous": False,
                        "oid_source": "stdout_oid",
                    })
                else:
                    s.git_sha = c["oid"]
                sessions.append(s)

            # Model A also has 1 TIME_WINDOW_HEURISTIC session (commit 6) with huge $250 cost -> MUST BE EXCLUDED!
            c_win = commits[6]
            s_win = _make_session(
                "s-window-excluded",
                dt.datetime.fromtimestamp(c_win["epoch_sec"] - 1800.0, tz=dt.timezone.utc).isoformat(),
                provider="claude",
                model="claude-opus-4-6",
                uncached_input=0, cache_write=0, cached_read=0,
                visible_output=10_000_000, reasoning_output=0,  # $250.00
                cwd=repo_str,
            )
            sessions.append(s_win)

            # Model B (gpt-5): only 1 confirmed mature commit (< 5 commits) -> MUST be INSUFFICIENT_SAMPLE, ratio=None
            c_small = commits[7]
            s_small = _make_session(
                "s-small-sample",
                dt.datetime.fromtimestamp(c_small["epoch_sec"] - 600.0, tz=dt.timezone.utc).isoformat(),
                provider="codex",
                model="gpt-5",
                uncached_input=0, cache_write=0, cached_read=0,
                visible_output=100_000, reasoning_output=0,
                cwd=repo_str,
            )
            receipts.append({
                "commit_oid": c_small["oid"],
                "session_id": "s-small-sample",
                "repo_root": repo_str,
                "epoch_sec": c_small["epoch_sec"],
                "ambiguous": False,
                "oid_source": "stdout_oid",
            })
            sessions.append(s_small)

            # Model C (claude-sonnet-4-6): 2 confirmed IMMATURE (<30d) commits -> reported in IMMATURE_WINDOW, never mixed!
            for idx in (8, 9):
                c_imm = commits[idx]
                sid = f"s-imm-{idx}"
                s_imm = _make_session(
                    sid,
                    dt.datetime.fromtimestamp(c_imm["epoch_sec"] - 600.0, tz=dt.timezone.utc).isoformat(),
                    provider="claude",
                    model="claude-sonnet-4-6",
                    uncached_input=0, cache_write=0, cached_read=0,
                    visible_output=100_000, reasoning_output=0,
                    cwd=repo_str,
                )
                receipts.append({
                    "commit_oid": c_imm["oid"],
                    "session_id": sid,
                    "repo_root": repo_str,
                    "epoch_sec": c_imm["epoch_sec"],
                    "ambiguous": False,
                    "oid_source": "stdout_oid",
                })
                sessions.append(s_imm)

            # writer v3 (#330): receipts grant EXACT only via the opt-in, pre-cutover legacy fallback, and
            # never for a repo under a fixed OS temp root; this fixture repo lives in a temp dir.
            with mock.patch("tokenblame.joiner.TEMP_PATH_PREFIXES", ()):
                ir = build_observatory_ir(
                    sessions=sessions,
                    commits=commits,
                    episodes=[],
                    repo_map={repo_str: ("Projects", "eff-repo")},
                    harvest_stats={},
                    provenance_records=receipts,
                    discover_repos=False,
                    compute_survival=True,
                    as_of_epoch=as_of,
                    legacy_receipt_fallback=True,
                    legacy_cutover_epoch=4_102_444_800.0,
                )

        self.assertEqual(s_win.causality_tier, "TIME_WINDOW_HEURISTIC")
        eff = ir["surviving_efficiency"]
        by_m = eff["by_model"]

        # Model A: 6 confirmed commits, 6 * 26 = 156 surviving lines, $60.00 confirmed cost
        # $60 / 156 * 100 = $38.4615 per 100 surviving lines
        opus = by_m["claude-opus-4-6"]
        self.assertEqual(opus["status"], "MEASURED")
        self.assertEqual(opus["confirmed_commits"], 6)
        self.assertEqual(opus["confirmed_sessions"], 6)
        self.assertAlmostEqual(opus["confirmed_cost_usd"], 60.0, places=2)
        self.assertEqual(opus["lines_added"], 156)
        self.assertEqual(opus["lines_surviving_30d"], 156)
        self.assertAlmostEqual(opus["survival_rate"], 1.0, places=4)
        self.assertAlmostEqual(opus["usd_per_100_surviving_lines"], (60.0 / 156.0) * 100.0, places=2)

        # Model B: < 5 confirmed commits -> INSUFFICIENT_SAMPLE, None
        small = by_m["gpt-5"]
        self.assertEqual(small["status"], "INSUFFICIENT_SAMPLE")
        self.assertIsNone(small["usd_per_100_surviving_lines"])

        # Immature commits separated under IMMATURE_WINDOW
        imm = eff["immature_window"]
        self.assertEqual(imm["status"], "IMMATURE_WINDOW")
        self.assertEqual(imm["commits"], 2)
        self.assertEqual(imm["by_model"]["claude-sonnet-4-6"]["commits"], 2)

        # Exposed in HTML & scrubbed by --shareable
        html_out = render_observatory_html(ir)
        self.assertIn("Surviving", html_out)
        self.assertIn("INSUFFICIENT_SAMPLE", html_out)

        # Exposed in summary --json (both sqlite and IR paths) and scrubbed in shareable IR
        with tempfile.TemporaryDirectory() as td2:
            out2 = Path(td2) / "obs"
            out2.mkdir()
            (out2 / "observatory-ir.json").write_text(json.dumps(ir), encoding="utf-8")
            buf_s = io.StringIO()
            with redirect_stdout(buf_s):
                rc_s = cli.main(["summary", "--out-dir", str(out2), "--json"])
            self.assertEqual(rc_s, 0)
            sum_res = json.loads(buf_s.getvalue())
            self.assertIn("surviving_efficiency", sum_res)
            self.assertEqual(sum_res["surviving_efficiency"]["by_model"]["claude-opus-4-6"]["status"], "MEASURED")

        ir_priv = json.loads(json.dumps(ir))
        ir_priv["surviving_efficiency"]["models"].append({
            "model": "/home/alice/weights/secret-eff.gguf",
            "provider": "custom-eff-prov",
            "status": "INSUFFICIENT_SAMPLE",
            "confirmed_commits": 1,
            "confirmed_sessions": 1,
            "confirmed_cost_usd": 1.0,
            "lines_added": 10,
            "lines_surviving_30d": 10,
            "survival_rate": 1.0,
            "usd_per_100_surviving_lines": None,
            "immature_commits": 0,
            "immature_sessions": 0,
        })
        ir_priv["surviving_efficiency"]["by_model"]["/home/alice/weights/secret-eff.gguf"] = (
            ir_priv["surviving_efficiency"]["models"][-1]
        )
        s_ir_eff = build_shareable_ir(ir_priv, salt="eff-salt")
        s_eff_blob = json.dumps(s_ir_eff["surviving_efficiency"])
        self.assertNotIn("secret-eff.gguf", s_eff_blob)
        self.assertNotIn("/home/alice", s_eff_blob)
        self.assertNotIn("custom-eff-prov", s_eff_blob)
        self.assertIn("local-model-", s_eff_blob)


class TestV26MetadataAndHygiene(unittest.TestCase):
    def test_version_is_pinned(self):
        self.assertEqual(tokenblame.__version__, "3.1.1")

    def test_bloat_module_has_machine_header(self):
        top = "\n".join((ROOT / "tokenblame" / "bloat.py").read_text(encoding="utf-8").splitlines()[:20])
        for tag in ("# does:", "# inputs:", "# outputs:", "# test:", "# cadence:"):
            self.assertIn(tag, top)

    def test_new_modules_import_without_posix_modules(self):
        for modname in ("tokenblame.ledger", "tokenblame.bloat"):
            code = (
                "import importlib, sys\n"
                "for n in ('fcntl', 'termios', 'resource', 'grp', 'pwd'):\n"
                "    sys.modules[n] = None\n"
                f"sys.path.insert(0, {str(ROOT)!r})\n"
                f"importlib.import_module({modname!r})\n"
            )
            res = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=60)
            self.assertEqual(res.returncode, 0, f"{modname}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
