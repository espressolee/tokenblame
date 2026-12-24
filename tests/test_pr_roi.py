"""Focused, offline checks for cost and output accounting."""
import json
import math
import os
import random
import statistics
import unittest
from unittest.mock import patch

from tokenblame.pr_roi import classify_repo_stratum, compute_surviving_roi, format_roi_table
from tokenblame.schema import ASTRA63, AstraRequest, SessionRecord, TokenBuckets


HOOK = "EXACT_HOOK_OID"
PATCH = "PATCH_ID_HOOK"
A, B = "gpt-5.4", "gpt-5.5"
LOC = "effective_cost_per_100_surviving_loc_usd"
MERGED = "effective_cost_per_merged_commit_usd"
APPARENT = "apparent_cost_per_session_usd"
STRATA = ("software", "static_docs", "bot_state")


def session(oids, price=1, model=A, tier=HOOK, **extra):
    return dict(model=model, linked_oids=oids, causality_tier=tier,
                api_equiv_cost_usd=price, status="MEASURED", bucket_fidelity="4_bucket", **extra)


def commit(oid, lines=20, **extra):
    return dict(oid=oid, added_lines=100, surviving_lines=lines, **extra)


def record(tokens, model=A, **extra):
    return SessionRecord("id", "codex", model, "MEASURED", "4_bucket", "", "",
                         buckets=TokenBuckets(uncached_input=tokens), linked_oids=["a"],
                         causality_tier=HOOK, **extra)


@patch.dict(os.environ, {"TOKENBLAME_REPO_TYPES": ""})
class TestROI(unittest.TestCase):
    def test_rank_reversal(self):
        data = compute_surviving_roi([record(400_000), session(["b"], 2, B, PATCH)],
                                     [commit("a"), commit("b", 80)])
        a, b = (data["by_model"][m] for m in (A, B))
        self.assertEqual((a[APPARENT], b[APPARENT]), (1, 2))
        self.assertEqual((a[LOC], b[LOC]), (5, 2.5))
        self.assertEqual((a[MERGED], b[MERGED]), (1, 2))
        self.assertEqual(data["overall"][LOC], 3)
        self.assertEqual(data["overall"]["added_lines_total"], 200)
        table = format_roi_table(data)
        for label in ("USD / 100 surviving LoC", "USD / merged commit", "5.00", "2.50", "20 / 100"):
            self.assertIn(label, table)

    def test_bucket_and_imported_cost(self):
        s = record(100, imported_cost_usd=4.25)
        self.assertEqual(compute_surviving_roi([s], [commit("a")])["overall"][APPARENT], 4.25)
        s = record(100)
        s.buckets = TokenBuckets(100, 200, 300, 400, 500)
        self.assertEqual(compute_surviving_roi([s], [commit("a")])["overall"][APPARENT],
                         s.session_cost_usd())
        buckets = TokenBuckets(1, 2, 3, 4, 5, [AstraRequest("fast", 1, 2, 3, 9, 0)])
        s = SessionRecord("id", "codex", ASTRA63, "MEASURED", "4_bucket", "", "",
                          buckets=buckets, request_count=1, linked_oids=["a"], causality_tier=HOOK)
        self.assertEqual(compute_surviving_roi([s], [commit("a")])["overall"][APPARENT],
                         buckets.astra_requests[0].cost_usd())
        self.assertIsNone(compute_surviving_roi([record(20, ASTRA63)], [commit("a")])["overall"][LOC])

    def test_incomplete_prices(self):
        for bad in (None, float("nan"), float("inf"), -1, True):
            data = compute_surviving_roi([session(["a"]), session(["b"], bad)],
                                         [commit("a"), commit("b")])
            r = data["overall"]
            self.assertEqual((r["priced_sessions"], r["unpriced_sessions"],
                              r["excluded_unpriced_sessions"], r[APPARENT]), (1, 1, 1, 1))
            self.assertEqual((r["usd_numerator"], r["surviving_lines_denominator"],
                              r["merged_commits_denominator"]), (1, 40, 2))
            self.assertIsNone(r[LOC])
            self.assertIsNone(r[MERGED])
            self.assertIn("UNMEASURED", format_roi_table(data))
            self.assertIn("40", format_roi_table(data))
        for s in (record(100, "preview"), session(["a"], 0, pricing_source="unpriced"),
                  dict(session(["a"]), bucket_fidelity="total_only"),
                  dict(session(["a"]), status="UNEXPOSED_LOCALLY")):
            r = compute_surviving_roi([s], [commit("a")])["overall"]
            self.assertIsNone(r[APPARENT])
            self.assertIsNone(r[LOC])
            self.assertIsNone(r[MERGED])

    def test_pending_and_unknown(self):
        cs = [commit("a", 0, status="PENDING_UNMERGED"), commit("b", 99, reachable=False),
              commit("c", 25, merged=False), commit("d", 4, survival_status="PENDING_UNMERGED"),
              commit("e", None)]
        r = compute_surviving_roi([session(list("abcde"))], cs)["overall"]
        self.assertEqual(r["pending_unmerged_commits"], 4)
        self.assertEqual(r["unknown_merge_commits"], 1)
        for key in ("added_lines_total", "linked_merged_commits", "reverted_or_zero_commits"):
            self.assertEqual(r[key], 0)
        self.assertIsNone(r[LOC])
        self.assertIsNone(r[MERGED])
        r = compute_surviving_roi([session(["a", "b"])],
                                  [commit("a"), commit("b", None, merged=True)])["overall"]
        self.assertEqual(r[MERGED], 0.5)
        self.assertIsNone(r[LOC])
        self.assertIsNone(r["surviving_lines_denominator"])
        self.assertIsNone(compute_surviving_roi([], [])["overall"][APPARENT])

    def test_signed_net_and_rounds(self):
        for deleted in (-10, -11, -9):
            cs = [commit("a", 10, rounds_to_merge=0), commit("b", deleted, rounds_to_merge=3),
                  commit("c", 0, rounds_to_merge=None), commit("d", 0, rounds_to_merge=True),
                  commit("e", 0, rounds_to_merge=-1), commit("f", 0, rounds_to_merge=2**63)]
            r = compute_surviving_roi([session(list("abcdef"))], cs)["overall"]
            self.assertEqual(r["surviving_lines_positive_sum"], 10)
            self.assertEqual(r["net_surviving_lines"], 10 + deleted)
            self.assertEqual(r["reverted_or_zero_commits"], 5)
            self.assertEqual(r[LOC], 100 if deleted == -9 else None)
            self.assertEqual(r["median_rounds_to_merge"], 1.5)
        r = compute_surviving_roi([session(["a"])], [commit("a", rounds_to_merge=None)])["overall"]
        self.assertIsNone(r["median_rounds_to_merge"])

    def test_tier_isolation(self):
        tiers = [HOOK, PATCH, "SHA_META", "GIT_SHA_META", "WINDOW_HEURISTIC",
                 "TIME_WINDOW_HEURISTIC", "NONE", "EXACT_TRANSCRIPT_OID"]
        ss = [session([t], tier=t) for t in tiers]
        cs = [commit(t) for t in tiers]
        plain = compute_surviving_roi(ss, cs)
        self.assertNotIn("heuristic_tier", plain)
        report = compute_surviving_roi(ss, cs, include_heuristics=True)
        self.assertEqual(plain["overall"], report["overall"])
        self.assertEqual(report["overall"]["linked_merged_commits"], 2)
        self.assertEqual(report["overall"]["usd_numerator"], 2)
        self.assertEqual(report["heuristic_tier"]["overall"]["linked_merged_commits"], 4)
        self.assertIn("HEURISTIC", format_roi_table(report))
        mixed = session(["a", "b", "c"], 3, provenance_oids=["a", "c"])
        cs = [commit("a"), commit("b", 900), commit("c", 500, causality_tier="SHA_META")]
        r = compute_surviving_roi([mixed], cs)["overall"]
        self.assertEqual(r["net_surviving_lines"], 20)
        self.assertEqual(r["usd_numerator"], 1)

    def test_config_and_shared_cost(self):
        self.assertEqual(classify_repo_stratum("team/sample-wiki"), "static_docs")
        self.assertEqual(classify_repo_stratum("paper"), "static_docs")
        self.assertEqual(classify_repo_stratum("memory-state"), "bot_state")
        self.assertEqual(classify_repo_stratum("orchestration"), "bot_state")
        self.assertEqual(classify_repo_stratum("library", {"lib*": "static_docs"}), "static_docs")
        with patch.dict(os.environ, {"TOKENBLAME_REPO_TYPES": "demo-*=bot_state"}):
            cs = [commit("a", 80, repo_name="package"), commit("b", 0, repo_name="demo-1"),
                  commit("c", 90, repo_root="team/wiki")]
            ss = [session(list("abc"), 6)]
            data = compute_surviving_roi(ss, cs)
            self.assertEqual(data["stratum"], "software")
            self.assertEqual(data["overall"]["net_surviving_lines"], 80)
            self.assertEqual(data["overall"]["usd_numerator"], 2)
            self.assertEqual(data["by_stratum"]["bot_state"]["overall"]["added_lines_total"], 100)
            all_rows = compute_surviving_roi(ss, cs, stratum="all")
            self.assertEqual(data["by_stratum"]["all"]["overall"], all_rows["overall"])
            self.assertEqual((all_rows["overall"]["usd_numerator"], all_rows["overall"]["sessions"]),
                             (6, 1))
            self.assertIn("all", format_roi_table(data))
        with self.assertRaises(ValueError):
            compute_surviving_roi([], [], stratum="other")

    def test_identity_and_privacy(self):
        ss = [session(["x", "x"], model="provider/GPT-5.4"),
              session(["x"], model=A), session(["x"], model="hidden/account|private-tag")]
        cs = [commit("x", repo_name="secret-project", rounds_to_merge=1, git_trailer_model=B)]
        report = compute_surviving_roi(ss, cs)
        self.assertEqual(report["overall"]["linked_merged_commits"], 1)
        self.assertEqual(report["overall"]["usd_numerator"], 3)
        self.assertEqual(report["by_model"][A]["sessions"], 2)
        self.assertEqual(report["by_model"][A]["merged_commits_denominator"], 1)
        self.assertEqual(report["model_mapping"][A], "GPT-5.4")
        for output in (json.dumps(report), format_roi_table(report), format_roi_table(report, as_markdown=False)):
            for private in ("account", "private-tag", "secret-project", "hidden", "provider/", B):
                self.assertNotIn(private, output)
        with self.assertRaises(ValueError):
            compute_surviving_roi(ss, [commit("x"), commit("x", 1)])

    def test_ir_and_index_projection(self):
        s = record(400_000).to_dict()
        self.assertEqual(compute_surviving_roi([s], [commit("a")])["overall"][LOC], 5)
        projected = dict(session_model_id=A, commit_indices=[0], causality_tier=PATCH, cost_usd=2)
        r = compute_surviving_roi([projected], [{"surviving_lines": 50}])["overall"]
        self.assertEqual(r[LOC], 4)
        self.assertIsNone(r["added_lines_total"])
        del projected["causality_tier"]
        self.assertIsNone(compute_surviving_roi([projected], [{"surviving_lines": 50}])["overall"][LOC])

    def test_extremes(self):
        for value in (10**400, 10**25, float("nan"), -1):
            data = compute_surviving_roi([record(value)], [commit("a")])
            json.dumps(data, allow_nan=False)
            if value != 10**25:
                self.assertIsNone(data["overall"][LOC])
        for amount in (1e307, 1e308):
            report = compute_surviving_roi([session(["a"], amount)] * 2, [commit("a", 1)])
            json.dumps(report, allow_nan=False)
            self.assertIsNone(report["overall"][LOC])
        r = compute_surviving_roi([session(["a"])], [commit("a", float("nan"), merged=True)])["overall"]
        self.assertIsNone(r[LOC])

    def test_linked_store_rows(self):
        ir = session(["a", "b"], 1.25)
        fact = dict(model=A, cost_usd=1.25, session_json=json.dumps(ir))
        cs = [commit("a", 40, repos_csv="wiki"), commit("b", 50, repos_csv="engine")]
        data = compute_surviving_roi([fact], cs)
        self.assertEqual(data["overall"]["net_surviving_lines"], 50)
        self.assertEqual(data["by_stratum"]["all"]["overall"][MERGED], 0.625)
        self.assertEqual(data["by_stratum"]["static_docs"]["overall"][LOC], 1.5625)

    def test_unrepresentable_lines_and_costs(self):
        for price, lines in ((1, 10**400), (5e-324, 500)):
            r = compute_surviving_roi([session(["a"], price)], [commit("a", lines)])["overall"]
            self.assertIsNone(r[LOC])
        for flag in ("is_merged", "reachable_from_target"):
            r = compute_surviving_roi([session(["a"])], [commit("a", **{flag: False})])["overall"]
            self.assertEqual(r["pending_unmerged_commits"], 1)
            self.assertIsNone(r[MERGED])

    def test_seed_27504_600_trials(self):
        rng = random.Random(27504)
        names = dict(zip(STRATA, ("engine", "paper", "bot-state")))
        tiers = [HOOK, PATCH, "WINDOW_HEURISTIC", "SHA_META", "NONE"]
        for trial in range(600):
            ss, cs, facts = [], [], []
            for i in range(rng.randrange(14)):
                oid = str(i)
                kind, tier = rng.choice(STRATA), rng.choice(tiers)
                lines = rng.randint(-75, 100)
                pending = rng.randrange(4) == 0
                rounds = rng.choice([None, 0, 1, 2, 5])
                price = rng.choice([None, float("nan"), 0.25, 2, 17, 1e25])
                if rng.randrange(5) == 0:
                    tokens = rng.choice([10**400, 10**18, 400_000])
                    s = record(tokens, rng.choice([A, B]))
                    s.linked_oids, s.causality_tier = [oid], tier
                    price = None if tokens == 10**400 else tokens * 2.5 / 1e6
                else:
                    s = session([oid], price, rng.choice([A, B]), tier)
                ss.append(s)
                cs.append(commit(oid, lines, repo_name=names[kind], merged=not pending,
                                 rounds_to_merge=rounds))
                facts.append((kind, tier, lines, pending, rounds, price))
            report = compute_surviving_roi(ss, cs, include_heuristics=True)
            json.dumps(report, allow_nan=False)
            for view, allowed in ((report, tiers[:2]), (report["heuristic_tier"], tiers[2:4])):
                rows = {k: v["overall"] for k, v in view["by_stratum"].items()}
                for key in ("sessions", "linked_merged_commits", "pending_unmerged_commits",
                            "net_surviving_lines", "added_lines_total", "surviving_lines_positive_sum"):
                    self.assertEqual(rows["all"][key], sum(rows[k][key] for k in STRATA), trial)
                for k, row in rows.items():
                    group = [f for f in facts if f[1] in allowed and k in ("all", f[0])]
                    merged = [f for f in group if not f[3]]
                    prices = [p for *_, p in group if p is not None and math.isfinite(p)]
                    counts = [f[4] for f in merged if f[4] is not None]
                    net = sum(f[2] for f in merged)
                    self.assertEqual(row["net_surviving_lines"], net)
                    self.assertEqual(row["merged_commits_denominator"], len(merged))
                    self.assertEqual(row["pending_unmerged_commits"], len(group) - len(merged))
                    self.assertEqual(row["priced_sessions"], len(prices))
                    self.assertEqual(row["median_rounds_to_merge"],
                                     statistics.median(counts) if counts else None)
                    for metric, denom in ((LOC, net / 100), (MERGED, len(merged))):
                        if len(prices) < len(group) or denom <= 0:
                            self.assertIsNone(row[metric])
                        else:
                            self.assertTrue(math.isclose(row[metric], math.fsum(prices) / denom))
