"""Regression cases for the 3.1 observation and test isolation review."""
import hashlib
import json
import os
from pathlib import Path
import random
import tempfile
import unittest
from unittest import mock

from owner_scan import SHIPPED_BANNED
from tokenblame import harvesters, schema
from tokenblame.observations import model_pair, tool_category

ROOT = Path(__file__).resolve().parents[1]


class ReviewFixes(unittest.TestCase):
    def test_local_shell_tool_order_and_first_test_turn(self):
        rows = []
        for i, cmd in enumerate(("echo pytest", ["sh", "-lc", "pytest -q"]), 1):
            rows.append({"type": "response_item", "payload": {
                "type": "function_call", "name": "local_shell", "call_id": str(i),
                "arguments": json.dumps({"command": cmd})}})
            rows.append({"type": "event_msg", "timestamp": "2026-12-01T01:00:00Z",
                         "payload": {"type": "token_count", "info": {
                             "total_token_usage": {"output_tokens": i}}}})
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "roll.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf8")
            segment, = harvesters.parse_codex_rollout(path)
            cache = harvesters.IncrementalCache(Path(td) / "cache.sqlite")
            try:
                cache.put(path, "codex", [segment])
                records = cache.get_if_fresh(path)
                records[0]["observation_version"] = 1
                cache.conn.execute("UPDATE file_cache SET records_json=?", (json.dumps(records),))
                self.assertIsNone(cache.get_if_fresh(path))
            finally:
                cache.close()
        fx = segment.forensics
        self.assertEqual([[tool_category(t) for t in turn] for turn in fx["tool_order"]],
                         [["shell"], ["shell"]])
        self.assertEqual(fx["first_test_turn"], 2)

    def test_js_exec_command_workdir_before_cmd(self):
        cell = 'tools.exec_command({ workdir: "/repo", cmd: "pytest -q" })'
        self.assertEqual(harvesters._trace_call("exec", cell), ("shell", True))
        for fields in ('workdir: "/private/key", cmd: "echo pytest"',
                       'cwd: "x, cmd: \'pytest\'", cmd: "ls"'):
            self.assertEqual(harvesters._trace_call("exec", "tools.exec_command({" + fields + "})"),
                             ("shell", False))
        for fields in ('nested: {cmd:"pytest"}', 'cwd: "/repo", cmd: varName',
                       'cmd: "pytest" + suffix', 'cmd: `pytest ${args}`', 'cmd:"pytest", cmd:"ls"',
                       'cwd: "x", cmd:"pytest", ...extra'):
            self.assertEqual(harvesters._trace_call("exec", "tools.exec_command({" + fields + "})"),
                             ("custom", False), fields)

    def test_model_pair_maps_priced_gemini4_and_sol_sessions(self):
        keys = set(schema.MODEL_RATE_CARD_PER_1M) | {schema.ASTRA63}
        self.assertEqual(sorted(k for k in keys if not model_pair(k)), [])
        for k in keys:
            pair = model_pair(k)
            self.assertEqual(model_pair(pair[1]), pair)
        for raw, canonical in [
            ("gemini-4-hydrogen-tiered-high", "gemini-4-hydrogen"),
            ("gemini-3.8-flash-low", "gemini-3.8-flash"),
            ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
            ("claude-haiku-4-5-20251001", "claude-haiku-4-5"),
            ("Claude Opus 5.5 (1M context)", "claude-opus-5-5"),
            ("GPT-6.2 Sol", "gpt-6.2-sol"),
        ]:
            self.assertEqual(model_pair(raw), model_pair(canonical))
            self.assertEqual(model_pair(raw)[0], canonical)
        for raw in ("codex-auto-review", "antigravity-ide", "gemini-pro-orchestrator",
                    "gemini-pro-orchestrator-neon", "gemini-flash-worker-agy",
                    "gemini-4-private-high", "gpt-6.2-sol-secret", "Claude Opus 5.5 (private)"):
            self.assertIsNone(model_pair(raw))

    def test_ambient_author_allow_isolated(self):
        import test_p1_portability as p1
        import test_p2_warm_build as p2

        cases = (p1.TestSpaceAndUnicodeRepoPaths("test_session_in_unicode_repo_builds_and_redacts"),
                 p2.TestParallelRepoProbe("test_build_uses_one_probe_per_repo"))
        with mock.patch.dict(os.environ, {"TOKENBLAME_AUTHOR_ALLOW": "other_author"}):
            for case in cases:
                with self.subTest(case=case.id()):
                    result = case.run()
                    self.assertEqual(result.errors + result.failures + result.skipped, [])
                    self.assertEqual(os.environ["TOKENBLAME_AUTHOR_ALLOW"], "other_author")

    def test_readme_311_and_clean_apache_license(self):
        readme = (ROOT / "README.md").read_text(encoding="utf8")
        self.assertIn("v3.1.2", readme.splitlines()[0])
        self.assertIn("**`TokenBlame` (`v3.1.2`)**", readme)
        self.assertNotIn("v2.6.0", readme)
        terms = (ROOT / "LICENSE").read_bytes()
        self.assertNotRegex(terms.decode("utf8"), SHIPPED_BANNED)
        self.assertEqual(hashlib.sha256(terms).hexdigest(),
                         "0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594")

    def test_randomized_aliases_and_literal_calls(self):
        rng = random.Random(3101)
        for _ in range(500):
            base = "gemini-4-" + rng.choice(["carbon", "neon", "hydrogen", "argon"])
            effort = rng.choice(["minimal", "low", "medium", "high", "xhigh", "max", "default"])
            raw = base + rng.choice(["-", "-tiered-"]) + effort
            pair = model_pair(raw)
            self.assertIsNotNone(pair)
            self.assertEqual(pair[0], base)
            self.assertIsNone(model_pair(raw + "-private"))
            expected = rng.choice([True, False])
            private = "/Users/me/private/" + str(rng.randrange(10000))
            fields = [rng.choice(["workdir", "cwd"]) + ": " + json.dumps(private),
                      "tty: false", "yield_time_ms: 10",
                      rng.choice(["cmd", "'cmd'", '"cmd"']) + ": " +
                      json.dumps(("pytest " if expected else "echo pytest ") + private)]
            rng.shuffle(fields)
            cell = "await tools.exec_command({" + ", ".join(fields) + "})"
            trace = harvesters._trace_call("exec", cell)
            self.assertEqual(trace, ("shell", expected))
            self.assertNotRegex(json.dumps([trace, model_pair(raw)]), SHIPPED_BANNED)
