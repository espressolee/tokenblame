"""Synthetic Codex usage. Never read a user's rollout."""
from contextlib import redirect_stdout
import io
import json
import os
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tokenblame import cli
from tokenblame.harvesters import (
    IncrementalCache, _cache_dict_to_record, _record_to_cache_dict, harvest_all, parse_codex_rollout,
)
from tokenblame.joiner import build_observatory_ir
from tokenblame.schema import PRICING_REFERENCES, TokenBuckets, resolve_model_pricing, user_pricing

MODEL = "gpt-6.3-astra"


def usage(n, cached, output, **fields):
    return dict(input_tokens=n, cached_input_tokens=cached, output_tokens=output, **fields)


def events(*requests, model=MODEL, **context):
    yield {"type": "turn_context", "payload": dict(model=model, **context)}
    totals = {}
    for request in requests:
        for key, value in request.items():
            if type(value) is int:
                totals[key] = totals.get(key, 0) + value
        info = {"total_token_usage": totals.copy(), "last_token_usage": request}
        yield {"type": "event_msg", "payload": {"type": "token_count", "info": info}}


class AstraPrice(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        self.path = self.home / ".codex" / "sessions" / "fixture.jsonl"
        self.path.parent.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENBLAME_")}
        env.update(HOME=root.name, USERPROFILE=root.name, TOKENBLAME_TZ="UTC")
        self.enterContext(patch.dict(os.environ, env, clear=True))

    def parse(self, rows):
        self.path.write_text("".join(json.dumps(dict(timestamp="2026-01-01T12:00:00Z", **row))
                                     + "\n" for row in rows), encoding="utf-8")
        return parse_codex_rollout(self.path)

    def test_boundary_mixed(self):
        short = usage(272000, 271000, 500, reasoning_output_tokens=300)
        long = usage(272001, 271001, 500, reasoning_output_tokens=300)
        rec, = self.parse(events(short, long))
        self.assertEqual(rec.request_count, 2)
        self.assertEqual(rec.buckets.generated_output, 1000)
        self.assertAlmostEqual(rec.buckets.estimate_cost_usd(MODEL), 0.3992008)
        self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], 0.3992008)
        for request, expected in [(short, 0.1364), (long, 0.2628008)]:
            one, = self.parse(events(request))
            self.assertEqual(one.to_dict()["api_equiv_cost_usd"], expected)

    def test_exact_card_and_isolation(self):
        self.assertEqual(resolve_model_pricing(MODEL), ((8, 10, 0.4, 40), "official_snapshot"))
        self.assertEqual(resolve_model_pricing(MODEL, "priority"), ((16, 20, 0.8, 80), "official_fast_mode"))
        self.assertEqual(PRICING_REFERENCES[MODEL]["captured"], "2026-12-12")
        for model in (MODEL + "-fast", MODEL + "-preview", "other/" + MODEL, "gpt-6.30-astra"):
            self.assertEqual(resolve_model_pricing(model), (None, "unpriced"))
        rows = list(events(usage(300000, 299000, 500), service_tier="priority"))
        rows.extend(events(usage(10000, 5000, 200), model="gpt-6.2-astra"))
        fast, other = self.parse(rows)
        self.assertEqual(fast.speed_tier, "fast")
        self.assertEqual(fast.to_dict()["api_equiv_cost_usd"], 0.5704)
        self.assertEqual(other.speed_tier, "standard")
        self.assertEqual(other.to_dict()["pricing_source"], "astra_tier_alias")
        self.assertEqual(other.to_dict()["api_equiv_cost_usd"], 0.065)

    def test_speeds_replays_and_unsupported(self):
        rows = list(events(usage(200000, 100000, 500), usage(200000, 100000, 500, speed="fast")))
        replay = json.loads(json.dumps(rows[1]))
        replay["payload"]["info"]["total_token_usage"]["extra"] = 1
        rec, = self.parse([*rows, rows[2], replay])
        self.assertEqual((rec.request_count, rec.speed_tier), (2, "mixed"))
        self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], 2.58)
        for tier in ("flex", "batch", "auto", None, [], "mixed"):
            bad, = self.parse(events(usage(100, 0, 10), service_tier=tier))
            self.assertIsNone(bad.to_dict()["api_equiv_cost_usd"])
            self.assertEqual(bad.to_dict()["pricing_source"], "unpriced")
        bad, = self.parse(events(usage(100, 0, 10), usage(100, 0, 10, speed="other")))
        ir = build_observatory_ir([rec, bad], [], [], {}, {}, discover_repos=False, compute_survival=False)
        coverage = ir["totals"]["pricing_coverage"]
        self.assertEqual((coverage["official_sessions"], coverage["unpriced_sessions"]), (1, 1))
        self.assertEqual(coverage["unpriced_generated_output"], 20)

    def test_explicit_write_durations(self):
        for duration, expected in (("30m", 2.20), ("12h", 4.20)):
            rec, = self.parse(events(usage(275000, 175000, 1000, cache_write_input_tokens=100000,
                                            cache_write_ttl=duration)))
            self.assertEqual(rec.buckets.uncached_input, 0)
            self.assertEqual(rec.buckets.cache_write, 100000)
            self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], expected)
        request = usage(1000, 500, 50, cache_write_input_tokens=200)
        rec, = self.parse(events(request))
        self.assertIsNone(rec.to_dict()["api_equiv_cost_usd"])
        with user_pricing({MODEL: (1, 2, 3, 4)}):
            self.assertAlmostEqual(rec.buckets.estimate_cost_usd(MODEL), 0.0024)
            self.assertEqual(rec.to_dict()["pricing_source"], "user_pricing_file")

    def test_cumulative_only_and_partial(self):
        self.assertIsNone(TokenBuckets(uncached_input=300000).estimate_cost_usd(MODEL))
        rows = list(events(usage(272001, 270000, 1000), usage(272000, 200000, 500)))
        for row in rows[1:]:
            del row["payload"]["info"]["last_token_usage"]
            rec, = self.parse(rows)
            self.assertEqual(rec.buckets.generated_output, 1500)
            self.assertEqual(rec.buckets.cached_read, 470000)
            self.assertIsNone(rec.to_dict()["api_equiv_cost_usd"])
            self.assertEqual(rec.to_dict()["pricing_source"], "unpriced")

    def test_missing_or_conflicting_evidence(self):
        for request in ({"input_tokens": 100, "output_tokens": 10}, usage(100, 0, 10, speed="fast"),
                        usage(100, 0, 10, cache_write_ttl="30m"), usage(100, 0, 10, cache_write_other=1)):
            rec, = self.parse(events(request, service_tier="standard"))
            self.assertIsNone(rec.to_dict()["api_equiv_cost_usd"])
        rows = list(events(usage(10, 2, 1)))
        rows[1]["payload"]["info"]["total_token_usage"] = {}
        rec, = self.parse(rows)
        self.assertIsNone(rec.to_dict()["api_equiv_cost_usd"])
        rec, = self.parse(events(usage(1, 1, 0)))
        self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], 0.0000004)

    def test_public_pricing_files(self):
        import owner_scan

        root = Path(__file__).resolve().parents[1]
        for name in ("tokenblame/schema.py", "tokenblame/harvesters.py",
                     "docs/astra63-pricing.md", "tests/test_astra63_price.py"):
            pattern = owner_scan.TEST_BANNED if name.startswith("tests/") else owner_scan.SHIPPED_BANNED
            for n, line in enumerate((root / name).read_text(encoding="utf-8").splitlines(), 1):
                self.assertIsNone(pattern.search(line), f"{name}:{n}")

    def test_seeded_request_and_cache(self):
        rng = random.Random(630324)
        for i in range(600):
            n = rng.randrange(1, 650000)
            read = rng.randrange(n + 1)
            w1 = rng.randrange(n - read + 1)
            w2 = rng.randrange(n - read - w1 + 1)
            fresh = n - read - w1 - w2
            out = rng.randrange(1, 20000)
            tier = rng.choice(("standard", "priority", "fast"))
            req = usage(n, read, out, cache_write_input_tokens=w1 + w2, cache_write_30m_input_tokens=w1,
                        cache_write_12h_input_tokens=w2, reasoning_output_tokens=rng.randrange(out + 1))
            # Independent integer arithmetic in tenths of a microdollar.
            units = (80 * fresh + 4 * read + 400 * out + 100 * w1 + 200 * w2 if n <= 272000
                     else 160 * fresh + 8 * read + 600 * out + 200 * w1 + 400 * w2)
            expected = units * (1 if tier == "standard" else 2) / 10000000
            rec, = self.parse(events(req, speed_tier=tier))
            cached = json.loads(json.dumps(_record_to_cache_dict(rec)))
            self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], expected, i)
            self.assertEqual(_cache_dict_to_record(cached).to_dict(), rec.to_dict(), i)
            cached["astra_requests_v1"][0][1] += 1
            self.assertIsNone(_cache_dict_to_record(cached).to_dict()["api_equiv_cost_usd"], i)
            bad = req.copy()
            key, value = rng.choice([("cached_input_tokens", n + 1), ("cached_input_tokens", -1),
                                     ("input_tokens", "bad"), ("output_tokens", True),
                                     ("reasoning_output_tokens", out + 1), ("service_tier", "unsupported"),
                                     ("cache_write_input_tokens", w1 + w2 + 1), ("cache_write_ttl", "1h")])
            bad[key] = value
            invalid, = self.parse(events(bad))
            self.assertIsNone(invalid.to_dict()["api_equiv_cost_usd"], i)
            self.assertEqual(invalid.to_dict()["pricing_source"], "unpriced", i)

    def test_old_live_and_archived_cache(self):
        rec, = self.parse(events(usage(300000, 290000, 1000), service_tier="priority"))
        db = self.home / "cache.sqlite"
        cache = IncrementalCache(db)
        old = _record_to_cache_dict(rec)
        del old["astra_requests_v1"]
        old["speed_tier"] = "standard"
        other = self.path.with_name("other.jsonl")
        other.write_text("{}\n", encoding="utf-8")
        for path, model in [(self.path, MODEL), (other, "gpt-6-astra"),
                            (self.path.with_name("gone.jsonl"), MODEL),
                            (self.path.with_name("archive.jsonl"), "gpt-6-astra")]:
            stat = path.stat() if path.exists() else self.path.stat()
            record = dict(old, model=model, session_id=path.stem)
            cache.conn.execute("INSERT INTO file_cache VALUES (?, 'codex', ?, ?, ?, ?)",
                               (str(path), stat.st_mtime_ns, stat.st_size, json.dumps([record]), int(path.exists())))
        cache.close()
        for hits in (1, 2):
            records, stats = harvest_all(db, codex_root=self.home / ".codex", use_default_roots=False)
            self.assertEqual(stats["cache_hits"], hits)
            self.assertEqual(stats["retained_purged_records"], 2)
            costs = {r.session_id: r.to_dict()["api_equiv_cost_usd"] for r in records}
            self.assertEqual(costs, {"fixture": 0.904, "other": 0.44, "gone": None, "archive": 0.44})

    def test_controlled_calls_build_summary_and_quota(self):
        def distribute(count, *tokens):
            for i in range(count):
                ordinary, cached, generated = [v // count + (i < v % count) for v in tokens]
                yield usage(ordinary + cached, cached, generated, reasoning_output_tokens=generated // 2)

        short = list(distribute(355, 1066951, 33444224, 136932))
        long = list(distribute(312, 378457, 159623168, 114706))
        self.assertTrue(all(u["input_tokens"] <= 272000 for u in short))
        self.assertTrue(all(u["input_tokens"] > 272000 for u in long))
        for calls, cost in [(short, 27.3905776), (long, 140.6362064), (short + long, 168.026784)]:
            rec, = self.parse(events(*calls))
            self.assertEqual(rec.request_count, len(calls))
            self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], cost)

        out = self.home / "out"
        opts = {"reset_anchor": "2026-01-01T00:00:00Z", "as_of": "2026-01-01T18:00:00Z",
                "usd_per_pct": 4.0, "provider": "codex", "model": MODEL}
        for hits in (0, 1):
            result = cli.build_command(None, None, out, None, None, quota_opts=opts)
            self.assertEqual(result["harvest_stats"]["cache_hits"], hits)
            self.assertEqual(result["totals"]["api_equiv_cost_usd"], 168.03)
            self.assertEqual(result["totals"]["cost_subtotals"]["official_usd"], 168.03)
            self.assertIn("$168.03", (out / "observatory.html").read_text(encoding="utf-8"))
            ir = json.loads((out / "observatory-ir.json").read_text(encoding="utf-8"))
            self.assertEqual(ir["quota"]["window_api_equiv_usd"], 168.0268)
            self.assertEqual(ir["quota"]["burn_24h_api_equiv_usd"], 168.0268)
            self.assertEqual(ir["quota"]["used_pct"], 42.0067)
            with redirect_stdout(io.StringIO()) as display:
                summary = cli.summary_command(out, out, out, model_filter=MODEL)
            self.assertIn("Est. Cost: $168.03", display.getvalue())
            self.assertEqual(summary["query_engine"], "sqlite_indexed")
            self.assertEqual(summary["top_models"][0]["api_equiv_cost_usd"], 168.03)
            with patch.object(cli, "query_summary_from_store", return_value=None), redirect_stdout(io.StringIO()):
                fallback = cli.summary_command(out, out, out, model_filter=MODEL, as_json=True)
            self.assertEqual(fallback["totals"]["api_equiv_cost_usd"], 168.03)

        price_file = self.home / "prices.json"
        price_file.write_text(json.dumps({"models": {MODEL: {"input": 1, "cache_write": 2,
                                                             "cache_read": 0, "output": 1}}}), encoding="utf-8")
        override = cli.build_command(None, None, out, None, None, pricing_file=price_file)
        self.assertEqual(override["totals"]["cost_subtotals"]["user_file_usd"], 1.70)
        self.assertEqual(override["pricing_file"]["priced_sessions"], 1)
        restored = cli.build_command(None, None, out, None, None)
        self.assertEqual(restored["totals"]["api_equiv_cost_usd"], 168.03)
