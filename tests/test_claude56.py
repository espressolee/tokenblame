"""Claude 5.6 price rows, model id forms, and Claude transcript parsing.

Every fixture is synthetic: only the key shapes of Claude Code 2.1.354 records and made-up token numbers.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tokenblame import schema
from tokenblame.harvesters import harvest_all, parse_claude_jsonl

M = 1_000_000


def _line(rid, mid, model, *, inp=10, out=100, think=40, cw=0, cr=0, effort="high", side=False,
          ts="2026-12-22T01:00:00.000Z", block="text", session="s-56", extra_top=None, extra_usage=None):
    content = {"type": "thinking", "thinking": "x" * 40} if block == "thinking" else {"type": "text", "text": "ok"}
    usage = {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cw,
             "cache_read_input_tokens": cr,
             "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": cw},
             "output_tokens_details": {"thinking_tokens": think}, "speed": "standard", "iterations": [
                 {"type": "message", "input_tokens": inp, "output_tokens": out}],
             **(extra_usage or {})}
    return {"type": "assistant", "requestId": rid, "uuid": f"{rid}-{mid}-{block}", "sessionId": session,
            "timestamp": ts, "isSidechain": side, "effort": effort, "perTurnEffort": effort,
            "requestedModel": model, "thinkingDurationMs": 10,
            "message": {"id": mid, "model": model, "role": "assistant", "content": [content], "usage": usage},
            **(extra_top or {})}


def _write(path: Path, rows) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


class PriceRows(unittest.TestCase):
    def _rates(self, model):
        return schema.resolve_model_pricing(model)[0]

    def test_official_rows(self):
        # (input, 5m write, cache read, output), pricing page captured 2026-12-22
        self.assertEqual(self._rates("claude-opus-5-6"), (4.0, 5.0, 0.20, 20.0))
        self.assertEqual(self._rates("claude-sonnet-5-6"), (2.0, 2.5, 0.10, 10.0))
        self.assertEqual(self._rates("claude-opus-5-5"), (4.0, 5.0, 0.20, 20.0))
        self.assertEqual(self._rates("claude-sonnet-5-5"), (2.0, 2.5, 0.10, 10.0))
        self.assertEqual(self._rates("claude-haiku-5-5"), (0.10, 0.125, 0.01, 0.50))

    def test_haiku_55_is_labelled_an_estimate(self):
        # the 100,000-token tier is per request and is not modelled
        self.assertEqual(schema.resolve_model_pricing("claude-haiku-5-5")[1], schema.ESTIMATED_PRICING_SOURCE)
        self.assertIn("100,000", schema.PRICING_REFERENCES["claude-haiku-5-5"]["rule"])

    def test_references_have_url_and_capture_date(self):
        for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-haiku-5-5"):
            ref = schema.PRICING_REFERENCES[model]
            self.assertTrue(ref["source_url"].startswith("https://platform.claude.com/"), model)
            self.assertEqual(ref["captured"], "2026-12-22", model)

    def test_fast_mode(self):
        rates, source = schema.resolve_model_pricing("claude-opus-5-6", speed_tier="fast")
        self.assertEqual((rates, source), ((8.0, 10.0, 0.40, 40.0), "official_fast_mode"))
        self.assertEqual(schema.resolve_model_pricing("claude-sonnet-5-6", speed_tier="fast")[0],
                         (2.0, 2.5, 0.10, 10.0))


class ModelIdForms(unittest.TestCase):
    FORMS = ("{m}", "{m}-20261201", "global.anthropic.{m}", "anthropic.{m}", "us.anthropic.{m}-v1:0",
             "eu.anthropic.{m}-20261201-v1:0", "apac.anthropic.{m}-v2", "{m}@20261201", "{m}[1m]",
             "{m}-high", "{m}-xhigh[1m]", "anthropic/{m}", "global.anthropic.{m}[1m]", "{m}-20261201-medium")

    def test_every_form_resolves(self):
        for base in ("claude-opus-5-6", "claude-sonnet-5-6"):
            want = schema.MODEL_RATE_CARD_PER_1M.get(base)
            self.assertIsNotNone(want, base)
            for form in self.FORMS:
                raw = form.format(m=base)
                with self.subTest(raw=raw):
                    self.assertEqual(schema.resolve_model_pricing(raw), (want[:4], want[4]))

    def test_fast_suffix_survives_decorations(self):
        for raw in ("claude-opus-5-6-fast[1m]", "global.anthropic.claude-opus-5-6-v1:0-fast",
                    "claude-opus-5-6-high-fast@20261201", "claude-opus-5-6-fast-20261201"):
            with self.subTest(raw=raw):
                self.assertEqual(schema.resolve_model_pricing(raw)[0], (8.0, 10.0, 0.40, 40.0))

    def test_unknown_future_id_stays_unpriced(self):
        for raw in ("claude-opus-5-7", "claude-opus-5-7-20270101", "global.anthropic.claude-opus-5-7-v1:0",
                    "claude-sonnet-5-7@20270101", "claude-opus-5-7[1m]", "claude-opus-5-7-fast", "claude-opus-6",
                    "claude-opus-5-60", "claude-opus-5-6-preview"):
            with self.subTest(raw=raw):
                self.assertEqual(schema.resolve_model_pricing(raw), (None, "unpriced"))

    def test_dated_card_keys_still_resolve(self):
        for raw, key in (("claude-sonnet-4-20250514", "claude-sonnet-4-20250514"),
                         ("claude-sonnet-4@20250514", "claude-sonnet-4-20250514"),
                         ("anthropic.claude-3-5-sonnet-20241022-v2:0", "claude-3-5-sonnet-20241022"),
                         ("claude-haiku-4-5-20251001", "claude-haiku-4-5-20251001")):
            with self.subTest(raw=raw):
                self.assertEqual(schema.normalize_model_id(raw), key)


class Parser(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _parse(self, rows):
        return {r.model: r for r in parse_claude_jsonl(_write(self.root / "s.jsonl", rows))}

    def test_always_on_thinking_not_lost_and_not_added_twice(self):
        rec = self._parse([_line("r1", "m1", "claude-opus-5-6", out=100, think=40, block="thinking"),
                           _line("r1", "m1", "claude-opus-5-6", out=100, think=40)])["claude-opus-5-6"]
        self.assertEqual((rec.buckets.visible_output, rec.buckets.reasoning_output), (60, 40))
        self.assertEqual(rec.buckets.generated_output, 100)

    def test_effort_fields_do_not_change_the_model(self):
        rows = [_line("r1", "m1", "claude-sonnet-5-6", effort="max", extra_top={"effort": {"level": "max"}}),
                _line("r2", "m2", "claude-sonnet-5-6", effort=None),
                _line("r3", "m3", "claude-sonnet-5-6", extra_usage={"effort": "low"})]
        recs = self._parse(rows)
        self.assertEqual(list(recs), ["claude-sonnet-5-6"])
        self.assertEqual(recs["claude-sonnet-5-6"].request_count, 3)

    def test_fallback_to_55_prices_each_request_by_its_answering_model(self):
        # synthetic: no fallback record was found in real logs
        recs = self._parse([_line("r1", "m1", "claude-sonnet-5-6", inp=M, out=0, think=0),
                            _line("r2", "m2", "claude-opus-5-5", inp=M, out=0, think=0),
                            _line("r3", "m3", "claude-sonnet-5-6", inp=M, out=0, think=0)])
        self.assertAlmostEqual(recs["claude-sonnet-5-6"].session_cost_usd(), 4.0)
        self.assertAlmostEqual(recs["claude-opus-5-5"].session_cost_usd(), 4.0)

    def test_repeated_records_of_one_request_count_once(self):
        rows = [_line("r1", "m1", "claude-opus-5-6", block="thinking")] + [_line("r1", "m1", "claude-opus-5-6")] * 3
        rec = self._parse(rows)["claude-opus-5-6"]
        self.assertEqual((rec.request_count, rec.buckets.uncached_input, rec.buckets.generated_output), (1, 10, 100))

    def test_attempt_and_answer_sharing_a_request_id_are_not_merged(self):
        # synthetic: no request with two message ids was found in real logs
        recs = self._parse([_line("r1", "m1", "claude-opus-5-6", inp=7, out=30, think=0),
                            _line("r1", "m2", "claude-opus-5-5", inp=9, out=50, think=0),
                            _line("r1", "m2", "claude-opus-5-5", inp=9, out=50, think=0)])
        self.assertEqual(sorted(recs), ["claude-opus-5-5", "claude-opus-5-6"])
        self.assertEqual([(r.request_count, r.buckets.uncached_input, r.buckets.generated_output)
                          for _, r in sorted(recs.items())], [(1, 9, 50), (1, 7, 30)])

    def test_same_model_retry_under_one_request_id_counts_both(self):
        # synthetic
        rec = self._parse([_line("r1", "m1", "claude-opus-5-6", inp=7),
                           _line("r1", "m2", "claude-opus-5-6", inp=9)])["claude-opus-5-6"]
        self.assertEqual((rec.request_count, rec.buckets.uncached_input), (2, 16))

    def test_empty_second_message_does_not_replace_real_usage(self):
        # synthetic
        recs = self._parse([_line("r1", "m1", "claude-opus-5-6", inp=7, out=30, think=0),
                            _line("r1", "m2", "claude-opus-5-5", inp=0, out=0, think=0)])
        self.assertEqual(list(recs), ["claude-opus-5-6"])
        self.assertEqual(recs["claude-opus-5-6"].buckets.generated_output, 30)

    def test_sidechain_records_counted_once(self):
        root = self.root / "projects" / "-proj"
        _write(root / "s-56.jsonl", [_line("r1", "m1", "claude-opus-5-6", inp=11)])
        _write(root / "s-56" / "subagents" / "agent-a1.jsonl",
               [_line("r2", "m2", "claude-sonnet-5-6", inp=13, side=True)] * 2)
        recs, _stats = harvest_all(self.root / "cache.sqlite", claude_root=self.root / "projects",
                                   use_default_roots=False)
        claude = [r for r in recs if r.provider == "claude"]
        self.assertEqual(sorted((r.model, r.is_sidechain, r.request_count, r.buckets.uncached_input)
                                for r in claude),
                         [("claude-opus-5-6", False, 1, 11), ("claude-sonnet-5-6", True, 1, 13)])


if __name__ == "__main__":
    unittest.main()
