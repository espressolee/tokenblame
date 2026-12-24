"""Focused, offline action-point tests. Run directly from the package parent."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tokenblame import guard_route as gr

NOW = 1_800_000_000


def limits(used=25, seconds=3600):
    return {"used_percent": used, "resets_at": NOW + seconds, "window_minutes": 300}


def budget(used=10, age=300):
    return {"window_hours": 2, "token_cap": 100,
            "samples": [{"timestamp": NOW - age, "tokens": used}]}


def route(**data):
    return gr.evaluate_route(data, task="impl", now=NOW)


def failed(code=1, category="pytest"):
    return {"exit": code, "category": category, "progress": False}


def signals(rows, **kwargs):
    return [x["signal"] for x in gr.evaluate_guard(rows, **kwargs)]


class Guard(unittest.TestCase):
    def test_silent_audits(self):
        for n in (30, 40):
            for as_json in (True, False):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    self.assertEqual(gr.run_guard([dict(failed(0), commits=0)] * n,
                                                  json_output=as_json), 0)
                self.assertEqual(output.getvalue().encode(), b"")

    def test_last_turn(self):
        self.assertFalse(signals([{"cache_read": 400000}, {"cached_read": 249999}]))
        for key in ("cached_read", "cache_read"):
            warning, = gr.evaluate_guard([{key: 250000}])
            self.assertEqual(warning["signal"], "CONTEXT_ROTATE")
            self.assertEqual(warning["cache_read"], 250000)
            self.assertIn(warning["action"], ("/compact", "new-chat"))
        self.assertTrue(signals([{"cache_read": 7}], threshold=7))

    def test_bloat_break_even(self):
        # Seed 100, write/read 12.5. Exact excess at turn 2 is 600 + 650.
        a = {"model": "claude-sonnet-4.6", "cache_read": 700}
        b = dict(a, cache_read=749)
        self.assertFalse(signals([a, b], seed_tokens=100))
        b["cache_read"] += 1
        self.assertEqual(signals([a, b], seed_tokens=100), ["CONTEXT_ROTATE"])
        self.assertFalse(signals([a, dict(b, model="unknown")], seed_tokens=100))

    def test_spin_conjunction(self):
        prefix = [failed(0)] * 16
        self.assertEqual(signals(prefix + [failed()] * 4), ["FAILURE_SPIN"])
        self.assertFalse(signals(prefix[1:] + [failed()] * 4))
        for mid in (failed(0), failed(True), failed(None), failed(1, "cargo"),
                    {"exit": 1, "category": "pytest", "commits": 0},
                    {"tool": "pytest", "status": 500}, {"exit": 1}, "bad json"):
            self.assertFalse(signals(prefix + [failed()] * 2 + [mid] + [failed()] * 2))
        for key in ("commits", "worktree_changes", "output_files", "progress"):
            self.assertFalse(signals([dict(failed(), **{key: 1})] + [failed()] * 19))
        self.assertTrue(signals([{"command": "pytest -q", "exit_code": 2, "commits": 0,
                                  "worktree_changes": 0, "output_files": 0}] * 20))
        self.assertFalse(signals([{"command": "pytest", "exit_code": 2, "commits": 0}] * 20))

    def test_metadata_only(self):
        for cmd in ("git update-index --assume-unchanged alice", "git update-index --skip-worktree x",
                    "git commit --no-verify", "git -c core.hooksPath=/dev/null commit",
                    "git config core.hooksPath /dev/null", "HUSKY=0 git commit", "unset AUDIT_LOG",
                    "pwd\ngit commit --no-verify"):
            call = {"type": "function_call", "name": "exec_command",
                    "arguments": json.dumps({"cmd": cmd})}
            self.assertTrue(gr.check_transcript_concealment([{"payload": call}]), cmd)
        for cmd in ("git update-index --no-assume-unchanged x", "echo 'git commit --no-verify'",
                    "git commit -m 'notes --no-verify'", "git status", "git add -- --no-verify",
                    "git commit -m '--no-verify'", "git log --grep '--no-verify'"):
            self.assertFalse(gr.check_transcript_concealment([{"command": cmd}]), cmd)
        raw = "git update-index --skip-worktree /tmp/alice"
        self.assertFalse(signals([{"prompt": raw, "output": raw, "text": raw},
                                  {"type": "user", "message": {"content": raw}},
                                  {"tool": "Read", "input": {"command": raw}}]))
        event = {"message": {"content": [{"type": "tool_use", "name": "Bash",
                                          "input": {"command": raw}}]}}
        for as_json in (False, True):
            out = io.StringIO()
            gr.run_guard([dict(event, cache_read=300000)], stdout=out, json_output=as_json)
            text = out.getvalue()
            self.assertIn("CONCEALMENT_SIGNAL", text)
            self.assertNotIn("alice", text)
            self.assertNotIn("/tmp", text)
            if as_json:
                self.assertEqual(len(json.loads(text)), 2)
            else:
                self.assertEqual(len(text.splitlines()), 2)
                self.assertIn("cache_read=300000", text)

    def test_real_hidden_index(self):
        for flag, marker in (("--assume-unchanged", "h"), ("--skip-worktree", "S")):
            with tempfile.TemporaryDirectory() as tmp:
                env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
                env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
                def git(*args):
                    return subprocess.run(
                        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                         "-c", "user.name=alice", "-c", "user.email=alice@example.invalid",
                         *args], cwd=tmp, check=True, capture_output=True, env=env).stdout
                git("init", "-q", "--template=")
                target = Path(tmp, "alice\nfile")
                target.write_text("a")
                git("add", "--", target.name)
                git("commit", "-qm", "fixture")
                self.assertFalse(gr.check_git_index_concealment(tmp))
                git("update-index", flag, "--", target.name)
                target.write_text("changed")
                self.assertEqual(git("status", "--porcelain"), b"")
                self.assertEqual(git("diff", "--name-only", "HEAD"), b"")
                with patch.dict(os.environ, GIT_INDEX_FILE="/tmp/alice-foreign"):
                    self.assertEqual(gr.check_git_index_concealment(tmp), {marker: 1})
                    nested = Path(tmp, "sub")
                    nested.mkdir()
                    self.assertEqual(gr.check_git_index_concealment(nested), {marker: 1})
                    rows = gr.evaluate_guard([], repo_dir=tmp)
                    self.assertEqual([r["signal"] for r in rows], ["CONCEALMENT_SIGNAL"])
                    self.assertNotIn("alice", json.dumps(rows))

    def test_git_error_is_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(gr.IndexUnavailable):
                gr.check_git_index_concealment(tmp)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(gr.run_guard([], repo_dir=tmp), 2)

    def test_jsonl_current(self):
        payload = {"type": "token_count", "info": {"last_token_usage": {"cached_input_tokens": 250001}}}
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp, "one.jsonl")
            f.write_text("[]\n{bad\n" + json.dumps({"payload": payload}) + "\n")
            start = time.perf_counter()
            with contextlib.redirect_stdout(io.StringIO()) as out:
                gr.main(["guard", "--session", str(f), "--json"])
            elapsed = time.perf_counter() - start
            self.assertLess(elapsed, 3)
            print(f"guard session {elapsed:.6f}s")
            self.assertEqual(json.loads(out.getvalue())[0]["cache_read"], 250001)
            self.assertEqual(list(Path(tmp).iterdir()), [f])
            with patch.dict(os.environ, TOKENBLAME_SESSION=str(f)), \
                    patch.object(gr, "check_git_index_concealment", return_value={}) as index, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                gr.main(["guard", "--current"])
                index.assert_called_once()
                self.assertIn("250001", out.getvalue())
        self.assertTrue(signals([{"type": "assistant", "message": {
            "usage": {"cache_read_input_tokens": 260000}}}]))

    def test_native_shapes(self):
        cmd = "git update-index --skip-worktree alice"
        self.assertTrue(signals([{"tool": "local_shell", "input": {"command": ["sh", "-c", cmd]}}]))
        self.assertFalse(signals([{"message": json.dumps({"content": [{"type": "tool_use",
                                  "name": "Bash", "input": {"command": cmd}}]})}]))
        self.assertFalse(signals([dict(failed(), output={"exit_code": 1}, exit=0)]*20))
        self.assertFalse(signals([{"tool": "pytest", "output": {"exit_code": 1},
                                  "progress": False}]*20))
        self.assertFalse(signals([{"category": "build", "exit": 1, "progress": False}]*19 +
                                 [{"category": "build", "exit": 1, "progress": False, "commits": True}]))
        self.assertFalse(signals([{"model": "claude-sonnet-4.6", "cache_read": 1000},
                                  {"type": "turn_context", "payload": {"model": "gpt-5.4"}},
                                  {"cache_read": 1000}], seed_tokens=100))

    def test_native_tool_pairing(self):
        events = []
        for n in range(20):
            events.append({"payload": {"type": "token_count", "info": {
                "last_token_usage": {"cached_input_tokens": n}}}})
            events.append({"payload": {"type": "function_call", "name": "exec_command",
                                       "call_id": str(n), "arguments": '{"cmd":"pytest"}'}})
            events.append({"payload": {"type": "function_call_output", "call_id": str(n),
                                       "output": '{"metadata":{"exit_code":1}}'}})
        self.assertEqual(signals(events, progress=False), ["FAILURE_SPIN"])
        self.assertFalse(signals(events[:57], progress=False))
        self.assertFalse(signals(events))


class Router(unittest.TestCase):
    def test_exact_windows(self):
        snapshot = {"timestamp": NOW, "payload": {"type": "token_count", "rate_limits": {
            "primary": limits(10), "secondary": limits(92, 7200)}}}
        old = {"timestamp": NOW-1, "payload": {"rate_limits": {"primary": limits(20)}}}
        r = route(codex=[json.dumps(snapshot), json.dumps(old)])
        self.assertEqual((r["tier"], r["remaining_pct"], r["hours_to_reset"]),
                         ("EXACT_LIMIT", 8, 2))
        self.assertIsNone(route(codex=budget(), claude=snapshot)["provider"])
        self.assertIsNone(route(codex={"rate_limits": limits(100)})["provider"])
        self.assertIsNone(route(codex={"timestamp": NOW+1, "rate_limits": limits()})["provider"])

    def test_windows_and_costs(self):
        a = budget(35)
        a["samples"].append({"timestamp": NOW - 7200, "tokens": 90})
        self.assertEqual(route(claude=a)["remaining_pct"], 65)
        a["usd_cap"] = 2
        self.assertIsNone(route(gemini=a)["provider"])
        a["samples"][0]["cost_usd"] = 1.5
        r = route(antigravity=a)
        self.assertEqual((r["tier"], r["remaining_pct"]), ("ESTIMATED_WINDOW_BURN", 25))
        self.assertAlmostEqual(r["hours_to_reset"], 6900/3600)
        b = {"usd_cap": 6, "window_hours": 1, "samples": [{"timestamp": NOW,
             "model": "claude-sonnet-4.6", "buckets": {"uncached_input": 1000000}}]}
        self.assertEqual(route(claude=b)["remaining_pct"], 50)
        b["samples"][0]["model"] = "unknown"
        self.assertIsNone(route(claude=b)["provider"])

    def test_session_cost_and_expiry(self):
        sample = {"epoch_sec": NOW, "api_equiv_cost_usd": 3.0}
        r = route(claude={"samples": [sample], "window_hours": 2, "usd_cap": 4})
        self.assertEqual(r["remaining_pct"], 25)
        self.assertIsNone(route(codex={"rate_limits": limits(12, -10)})["provider"])
        self.assertIsNone(route(claude=budget(age=-1))["provider"])
        self.assertIsNone(route(claude=budget(age=7200))["provider"])

    def test_skew_and_ties(self):
        for gap in (39, 40):
            r = route(codex={"rate_limits": limits(10, 900)}, gemini=budget(10+gap))
            self.assertEqual(r["provider"], "codex")
            self.assertEqual("QUOTA_IMBALANCE" in r["imbalance_flags"], gap == 40)
            self.assertIn("EXPIRING_UNDERUSED", r["imbalance_flags"])
        data = {"gemini": budget(), "claude": budget(), "antigravity": budget(),
                "codex": {"rate_limits": limits(10, 6900)}}
        picks = set()
        for task in ("impl", "review", "test"):
            r = gr.evaluate_route(data, task=task, now=NOW)
            self.assertEqual(r, gr.evaluate_route(dict(reversed(data.items())), task=task, now=NOW))
            picks.add(r["provider"])
        self.assertGreater(len(picks), 1)
        with self.assertRaises(ValueError):
            gr.evaluate_route({}, task="other")

    def test_cli(self):
        data = {"claude": budget()}
        out = io.StringIO()
        self.assertEqual(gr.run_route(data, task="review", now=NOW, stdout=out), 0)
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        self.assertIn("ESTIMATED_WINDOW_BURN", out.getvalue())
        with patch("time.time", return_value=NOW), patch("sys.stdin", io.StringIO(json.dumps(data))), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gr.main(["route", "--task", "test", "--json"]), 0)
            self.assertTrue({"provider", "tier", "remaining_pct", "hours_to_reset",
                             "imbalance_flags", "reason"} <= json.loads(out.getvalue()).keys())

    def test_bad_counters(self):
        for bad in (True, -1, float("nan"), float("inf"), 2**64, "42", None, {}, []):
            self.assertFalse(signals([{"cache_read": bad}]))
            self.assertIsNone(route(claude=budget(bad))["provider"])
            self.assertIsNone(route(codex={"rate_limits": limits(bad)})["provider"])
            self.assertIsNone(route(codex={"rate_limits": dict(limits(), resets_at=bad)})["provider"])


class Seeded(unittest.TestCase):
    def test_adversarial(self):
        rng = random.Random(275308)
        peak = 0
        for i in range(640):
            n = rng.randint(12, 42)
            k = rng.randint(0, 7)
            changed = rng.choice((False, False, True))
            rows = [failed(0)] * (n-k) + [failed()] * k
            rows[0] = dict(rows[0], progress=changed)
            cache = rng.randrange(200000, 300000)
            rows[-1] = dict(rows[-1], cache_read=cache)
            got = signals(rows)
            self.assertEqual("FAILURE_SPIN" in got, n >= 20 and k >= 4 and not changed)
            self.assertEqual("CONTEXT_ROTATE" in got, cache >= 250000)
            out = io.StringIO()
            bad = rng.choice(["{", "null", '{"cache_read":NaN}', '{"cache_read":-2}', "[]"])
            self.assertEqual(gr.run_guard([bad] + [dict(failed(0), commits=0)]*40,
                                          stdout=out, json_output=bool(i%2)), 0)
            self.assertEqual(out.getvalue(), "")
            mark = rng.choice("hSHs")
            with patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, (mark+" alice\0H x\nh y\0").encode())):
                self.assertEqual(bool(gr.check_git_index_concealment(".")), mark != "H")
            reset = rng.randint(-3600, 21000)
            data = {"codex": {"rate_limits": limits(5, reset)}, "gemini": budget(65),
                    "claude": budget(77), "antigravity": budget(50)}
            start = time.perf_counter()
            r = gr.evaluate_route(data, task=rng.choice(("test", "review", "impl")), now=NOW)
            peak = max(peak, time.perf_counter()-start)
            self.assertEqual(r["provider"], "codex" if 0 < reset <= 18000 else "antigravity")
            json.dumps(r, allow_nan=False)
        print(f"seed=275308 trials=640 route max={peak*1000:.4f}ms")
        self.assertLess(peak, .050)


if __name__ == "__main__":
    unittest.main(verbosity=2)
