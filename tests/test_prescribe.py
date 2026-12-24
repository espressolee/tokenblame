"""Focused synthetic tests for prescriptions and local repo inference."""
import json
import os
from pathlib import Path
import random
import sys
import tempfile
import unittest

if __name__ == "__main__":
    staged = Path(__file__).resolve().parents[1]
    if sys.argv[1:2] == ["--source-base"]:
        sys.path.insert(0, str(Path(sys.argv[2]).resolve()))
        del sys.argv[1:3]
        import tokenblame
        tokenblame.__path__.insert(0, str(staged / "tokenblame"))
    else:
        sys.path.insert(0, str(staged))

from tokenblame import bloat, columns
from tokenblame.prescribe import build_prescriptions, format_prescriptions, infer_cross_cwd_repos
from tokenblame.schema import SessionRecord, TokenBuckets

BASE = "PROMPT_MCP_BASE_TAX"
ROTATE = "UNROTATED_SESSION_TAX"
TTL = "TTL_CLIFF_REWRITE_TAX"
REAL = os.path.realpath
HUB = "/tmp/hub"
A = HUB + "/repos/app"
B = A + "2"


def row(seed=40_000, reads=(0, 0), spike=0, **updates):
    result = dict(provider="claude", model="claude-sonnet-4-6", status="MEASURED",
                  bucket_fidelity="4_bucket", request_count=len(reads),
                  buckets=dict(cache_write=seed, cached_read=sum(reads), uncached_input=0,
                               visible_output=0, reasoning_output=0),
                  turn_trajectory=[(seed if i == 0 else 0, n) for i, n in enumerate(reads)],
                  api_equiv_cost_usd=1.0,
                  forensics=dict(ttl=dict(cache_write_total=seed, spike_cache_write_after_gap=spike,
                                          gaps_gt_300s=int(spike > 0))))
    result.update(updates)
    return result


def by_kind(report, kind):
    return [item for item in report["prescriptions"] if item["kind"] == kind]


class Prescriptions(unittest.TestCase):
    def test_empty_and_ineligible(self):
        for rows in ([], [None], [row(status="UNEXPOSED_LOCALLY")], [row(bucket_fidelity="total_only")]):
            report = build_prescriptions(rows)
            self.assertEqual(report["status"], "UNMEASURED")
            self.assertFalse(report["prescriptions"])
            self.assertIn("UNMEASURED", format_prescriptions(report))
        self.assertEqual(build_prescriptions([row()], episodes=0)["status"], "UNMEASURED")

    def test_provider_median_and_baseline(self):
        rows = [row(5_000), row(40_000), row(70_000), row(90_000, (0,) * 6),
                row(35_000, provider="codex")]
        item, = by_kind(build_prescriptions(rows), BASE)
        self.assertEqual((item["provider"], item["median_seed_tokens"], item["tokens"]),
                         ("claude", 40_000, 90_000))
        self.assertAlmostEqual(item["usd"], .3375)
        self.assertIn("MCP", item["action"])
        self.assertFalse(by_kind(build_prescriptions([row(30_000), row(40_000)]), BASE))
        self.assertTrue(by_kind(build_prescriptions([row(35_000)], seed_threshold=34_999), BASE))
        with self.assertRaises(ValueError):
            build_prescriptions(rows, seed_threshold=-1)

    def test_records_and_early_turns(self):
        obj = SessionRecord("secret", "claude", "claude-sonnet-4-6", "MEASURED",
                            "4_bucket", "2026-01-01", "", request_count=2,
                            buckets=TokenBuckets(cache_write=100_000),
                            forensics={"early_turns": {"fresh_input": 90_000, "n": 2}})
        result = build_prescriptions([obj])
        self.assertEqual(result, build_prescriptions([obj.to_dict()]))
        self.assertEqual(by_kind(result, BASE)[0]["tokens"], 35_000)

    def test_exact_post_boundary_threshold_and_window(self):
        r = row(10_000, (0, 250_000, 249_999, 250_000, 300_000))
        self.assertEqual(bloat.analyze_session_bloat(r)["break_even_turn"], 2)
        item, = by_kind(build_prescriptions([r, row(api_equiv_cost_usd=2)]), ROTATE)
        self.assertEqual((item["break_even_turn"], item["tokens"]), (2, 530_000))
        self.assertAlmostEqual(item["usd"], .159)
        self.assertAlmostEqual(item["share_pct"], 5.3)
        self.assertIn("turn 2", item["action"])
        self.assertFalse(by_kind(build_prescriptions([row(10_000, (0, 250_000))]), ROTATE))
        self.assertFalse(by_kind(build_prescriptions([row(10_000, (0, 250_000, 249_999))]), ROTATE))
        other = row(model="unpriced", api_equiv_cost_usd=None)
        self.assertIsNone(by_kind(build_prescriptions([r, other]), ROTATE)[0]["share_pct"])

    def test_aggregate_linear_estimate(self):
        r = row(10_000, (0, 200_000, 400_000, 600_000))
        del r["turn_trajectory"]
        item, = by_kind(build_prescriptions([r]), ROTATE)
        self.assertEqual(item["basis"], "LINEAR_ESTIMATE")
        self.assertEqual(item["tokens"], 975_000)
        self.assertIn("estimate", format_prescriptions(build_prescriptions([r])).lower())

    def test_ttl_session_share_and_missing_cost(self):
        r = row(spike=20_000, api_equiv_cost_usd=.5)
        item, = by_kind(build_prescriptions([r, row()]), TTL)
        self.assertEqual(item["tokens"], columns.ttl_cliff([r])["spike_cache_write_after_gap"])
        self.assertAlmostEqual(item["usd"], .075)
        self.assertAlmostEqual(item["share_pct"], 15)
        for cost in (0, None, -1, float("inf"), float("nan"), "1", True, 10**500):
            r["api_equiv_cost_usd"] = cost
            result = build_prescriptions([r])
            self.assertIsNone(by_kind(result, TTL)[0]["share_pct"])
            self.assertIn("UNMEASURED", format_prescriptions(result))
            json.dumps(result, allow_nan=False)

    def test_unpriced_and_request_pricing(self):
        for model in ("unknown", "gpt-6.3-astra"):
            r = row(spike=1, model=model, api_equiv_cost_usd=None)
            result = build_prescriptions([r])
            self.assertEqual({i["kind"] for i in result["prescriptions"]}, {BASE, TTL})
            self.assertTrue(all(i["usd"] is None for i in result["prescriptions"]))
            self.assertIsNone(by_kind(result, TTL)[0]["share_pct"])
            self.assertNotIn("$0.00", format_prescriptions(result))
        mixed = build_prescriptions([row(), row(model="unknown")])
        self.assertIsNone(by_kind(mixed, BASE)[0]["usd"])
        self.assertNotIn("$0.00", format_prescriptions(build_prescriptions([row(spike=1)])))

    def test_ranked_and_private(self):
        secret = "/tmp/hub/private-name\nprompt-secret"
        r = row(40_000, (0, 700_000, 600_000), 10_000, provider=secret, session_id=secret,
                repo_name=secret, prompt=secret, cwd=secret, host_tag=secret)
        result = build_prescriptions([r], shareable=True)
        items = result["prescriptions"]
        self.assertEqual([i["kind"] for i in items], [ROTATE, BASE, TTL])
        text = format_prescriptions(result, shareable=True)
        self.assertEqual(len(text.splitlines()), 3)
        for field in ("private-name", "prompt-secret", HUB):
            self.assertNotIn(field, text + json.dumps(result))
        for i in items:
            self.assertIn(i["action"], text)
        self.assertIn("5 minutes", text)

    def test_invalid_evidence_and_coverage(self):
        r = row(spike=1)
        r["forensics"]["ttl"]["gaps_gt_300s"] = 2
        result = build_prescriptions([r])
        self.assertFalse(by_kind(result, TTL))
        self.assertEqual(result["coverage"][TTL], 0)
        self.assertEqual(result["coverage"][BASE], 1)
        self.assertEqual(result["coverage"][ROTATE], 1)
        self.assertEqual(build_prescriptions([row(model="unknown")])["coverage"][ROTATE], 0)
        r = row(10_000, (0, 250_000, 300_000))
        r["turn_trajectory"][-1] = (0, 500_000)
        self.assertFalse(by_kind(build_prescriptions([r]), ROTATE))
        self.assertFalse(by_kind(build_prescriptions([row(turn_count=-1)]), BASE))

    def test_shareable_rebuilds_text(self):
        report = build_prescriptions([row()])
        item = report["prescriptions"][0]
        item.update(provider="/tmp/hub", action="private prompt", session_id="private id")
        text = format_prescriptions(report, shareable=True)
        self.assertNotIn("/tmp", text)
        self.assertNotIn("private", text)
        self.assertIn("MCP", text)

    def test_seeded_malformed(self):
        rng = random.Random(27502)
        bad = [None, False, True, -1, 2**53, 10**500, .25, float("inf"), float("nan"), "3", {}, []]
        for _ in range(600):
            r = row(rng.randrange(36_000, 100_000), spike=1000)
            value = rng.choice(bad)
            key = rng.choice(["cache_write_total", "spike_cache_write_after_gap", "gaps_gt_300s"])
            if rng.randrange(3):
                r["forensics"]["ttl"][key] = value
            else:
                del r["forensics"]["ttl"][key]
            result = build_prescriptions([r])
            self.assertFalse(by_kind(result, TTL))
            self.assertTrue(by_kind(result, BASE))
            del r["turn_trajectory"]
            if rng.randrange(3):
                r["request_count"] = value
            else:
                del r["request_count"]
            self.assertEqual(build_prescriptions([r])["status"], "UNMEASURED")
            r["request_count"] = 2
            r["buckets"][rng.choice(["cached_read", "uncached_input", "cache_write"])] = value
            self.assertFalse(build_prescriptions([r])["prescriptions"])
        print("telemetry seed=27502 trials=600")


class Repos(unittest.TestCase):
    def test_hub_sibling_and_counts(self):
        d = infer_cross_cwd_repos(A, {"../app2/x": 3, "local": 1, "../app20/y": 9}, [A, B])
        self.assertEqual(d["inferred_repo_roots"], [REAL(B), REAL(A)])
        self.assertEqual(d["primary_inferred_root"], REAL(B))
        self.assertEqual(d["matched_path_count"], 4)
        self.assertEqual(d["attribution_basis"], "CROSS_CWD_TOOL_PATH")
        self.assertFalse(d["tie_broken"])
        self.assertIsNone(infer_cross_cwd_repos(HUB, [B + "/x"], [A])["primary_inferred_root"])

    def test_ties_and_redaction(self):
        paths = [A + "/x", {"path": B + "/y", "via": "git"}]
        d = infer_cross_cwd_repos(HUB, paths, [A, B])
        self.assertTrue(d["tie_broken"])
        self.assertEqual(d["primary_inferred_root"], REAL(B))
        self.assertEqual(d, infer_cross_cwd_repos(HUB, reversed(paths), [B, A]))
        plain = infer_cross_cwd_repos(HUB, [B, A], [B, A])
        self.assertEqual(plain["primary_inferred_root"], REAL(A))
        self.assertTrue(plain["tie_broken"])
        safe = infer_cross_cwd_repos(HUB, paths, [A, B], shareable=True)
        self.assertNotIn("/tmp", json.dumps(safe))
        self.assertNotIn("app", json.dumps(safe))
        self.assertEqual(safe["matched_path_count"], 2)

    def test_alias_escape_loop_and_missing_leaf(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "app"
            root.mkdir()
            (root / "out").symlink_to(folder)
            (root / "loop").symlink_to(root / "loop")
            alias = Path(folder) / "alias"
            alias.symlink_to(root)
            result = infer_cross_cwd_repos(folder, ["alias/new", "app/out/z", "app/loop/x"], [root, alias])
            self.assertEqual(result["matched_path_count"], 1)
            self.assertEqual(result["inferred_repo_roots"], [REAL(root)])
        if sys.platform == "darwin":
            self.assertEqual(REAL("/tmp"), "/private/tmp")
            self.assertEqual(infer_cross_cwd_repos(HUB, [A], ["/private" + A])["matched_path_count"], 1)

    def test_caps_invalid_and_overflow(self):
        bad = ["", None, "x\n", "\0", A + "/" + "x" * 1024, {"path": A, "count": True}]
        self.assertEqual(infer_cross_cwd_repos(HUB, bad, [A])["matched_path_count"], 0)
        for paths in ([A + "/" + str(i) for i in range(201)], {A: 2**53 - 1, B: 1}):
            result = infer_cross_cwd_repos(HUB, paths, [A, B])
            self.assertTrue(result["truncated"])
            self.assertIsNone(result["primary_inferred_root"])

    def test_seeded_segment_oracle(self):
        rng = random.Random(27503)
        for _ in range(600):
            parent = HUB + "/r" + str(rng.randrange(1000))
            roots = [parent, parent + "2", parent + "/sub", parent + "/sub/deep"]
            rng.shuffle(roots)
            paths = [rng.choice(roots + [parent + "20", parent + "/sub-extra"]) + "/f" + str(i)
                     for i in range(rng.randrange(2, 13))]
            counts = {}
            for path in paths:
                hits = [root for root in roots if Path(root) in Path(path).parents]
                if hits:
                    key = REAL(max(hits, key=len))
                    counts[key] = counts.get(key, 0) + 1
            ordered = sorted(counts, key=lambda k: (-counts[k], k))
            result = infer_cross_cwd_repos(HUB, paths, roots)
            self.assertEqual(result["inferred_repo_roots"], ordered)
            self.assertEqual(result["matched_path_count"], sum(counts.values()))
            self.assertEqual(result["primary_inferred_root"], next(iter(ordered), None))
            self.assertEqual(result["tie_broken"], len(ordered) > 1 and counts[ordered[0]] == counts[ordered[1]])
        print("paths seed=27503 trials=600")


if __name__ == "__main__":
    unittest.main()
