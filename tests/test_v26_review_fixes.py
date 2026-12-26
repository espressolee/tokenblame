"""Repair 1/2 for the v2.6 Codex review (ctx_bd3e380bbda2): ported counterexamples F1-F8 plus controls.

Each class names the reviewer finding it ports. Reviewer originals:
clam/out/review318/test_adversarial.py and test_reachability.py.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import math
import random
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tokenblame import cli, ledger, survival  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.redact import build_shareable_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402
from tokenblame.schema import resolve_model_pricing  # noqa: E402
from tokenblame.store import write_observatory_store  # noqa: E402

UTC = dt.timezone.utc


def row(**changes):
    result = dict(schema_version=ledger.LEDGER_SCHEMA_VERSION, provider="claude",
                  session_id="s1", host_tag="host-a", model="claude-opus-4-6",
                  started_at="2026-10-01T10:00:00+00:00", ended_at="2026-10-01T11:00:00+00:00",
                  turn_count=10, uncached_input=1000, cache_write=2000, cached_read=3000,
                  visible_output=400, reasoning_output=100, api_equiv_cost_usd=0.0315)
    result.update(changes)
    return result


def session(**changes):
    obj = ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(row())))
    for key, value in changes.items():
        setattr(obj, key, value)
    return obj


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def write(self, name, rows):
        path = self.tmp / name
        ledger.write_ledger_jsonl(path, rows)
        return path


# ---------------------------------------------------------------- F1 privacy
class TestF1Privacy(unittest.TestCase):
    def test_export_model_cannot_carry_email_or_token(self):
        for canary in ("fixture318@example.invalid", "sk-review318-secret", "ghp_review318SecretToken"):
            with self.subTest(canary=canary):
                payload = json.dumps(ledger.export_ledger_records([session(model=canary)]))
                self.assertNotIn(canary, payload)

    def test_export_session_id_cannot_carry_prompt_email_or_token(self):
        for canary in ("PROMPT CANARY disclose the private deployment password",
                       "fixture318@example.invalid", "sk-review318-secret"):
            with self.subTest(canary=canary):
                payload = json.dumps(ledger.export_ledger_records([session(session_id=canary)]))
                self.assertNotIn(canary, payload)

    def test_scrubbed_session_id_is_deterministic(self):
        canary = "PROMPT CANARY disclose the private deployment password"
        a = ledger.export_ledger_records([session(session_id=canary)])[0]["session_id"]
        b = ledger.export_ledger_records([session(session_id=canary)])[0]["session_id"]
        self.assertEqual(a, b)

    def test_ordinary_models_survive_export_and_session_ids_do_not(self):
        for model in ("claude-opus-5-5", "gpt-5.1-codex", "qwen3:8b", "claude-opus-4@20250514", "gemini-2.5-pro"):
            with self.subTest(model=model):
                self.assertEqual(ledger.export_ledger_records([session(model=model)])[0]["model"], model)
        sid = "0b8f4c1e-6a2d-4f0e-9b1a-3c5d7e9f1a2b"
        self.assertRegex(ledger.export_ledger_records([session(session_id=sid)])[0]["session_id"], r"\Asess-[0-9a-f]{12}\Z")

    def _render(self, model):
        ir = build_observatory_ir(sessions=[session(model=model)], commits=[], episodes=[],
                                  repo_map={}, harvest_stats={}, discover_repos=False, compute_survival=False,
                                  as_of_epoch=dt.datetime(2026, 10, 2, tzinfo=UTC).timestamp())
        return render_observatory_html(build_shareable_ir(ir, salt="review318"))

    def test_shareable_html_cannot_carry_email_or_token_model(self):
        for canary in ("fixture318@example.invalid", "sk-review318-secret"):
            with self.subTest(canary=canary):
                self.assertNotIn(canary, self._render(canary))

    def test_shareable_keeps_plain_model(self):
        self.assertIn("claude-opus-4-6", self._render("claude-opus-4-6"))


# ---------------------------------------------------------------- F2 fast tier / imported cost
class TestF2ImportedCost(_TmpCase):
    def test_eligible_fast_tier_cost_is_preserved_in_merged_rows(self):
        original = session(model="claude-opus-5-5", speed_tier="fast", imported_cost_usd=None)
        standard = resolve_model_pricing(original.model)[0]
        fast = resolve_model_pricing(original.model, speed_tier="fast")[0]
        self.assertEqual(fast[0], 2 * standard[0])  # the fixture model really has a fast premium
        exported = ledger.export_ledger_records([original])
        merged, _ = ledger.merge_session_dicts_with_ledgers([], [self.write("fast.jsonl", exported)])
        self.assertEqual(merged[0]["api_equiv_cost_usd"], exported[0]["api_equiv_cost_usd"],
                         "a valid fast-mode ledger is imported at half its exported cost")

    def test_speed_tier_survives_export_import_reexport(self):
        original = session(model="claude-opus-5-5", speed_tier="fast", imported_cost_usd=None)
        exported = ledger.export_ledger_records([original])
        imported = ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(exported[0])))
        self.assertEqual(imported.speed_tier, "fast")
        again = ledger.export_ledger_records([imported])[0]
        self.assertEqual(again["api_equiv_cost_usd"], exported[0]["api_equiv_cost_usd"])

    def test_imported_cost_is_not_re_estimated_in_to_dict_or_store(self):
        # The source host's recorded cost (e.g. its own user pricing) differs from this host's rate card.
        rec = ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(row(api_equiv_cost_usd=7.0))))
        self.assertNotEqual(rec.buckets.estimate_cost_usd(rec.model), 7.0)
        self.assertEqual(rec.to_dict()["api_equiv_cost_usd"], 7.0)
        db = self.tmp / "obs.sqlite"
        write_observatory_store(db, {}, [rec], [], [])
        conn = sqlite3.connect(str(db))
        try:
            (cost,) = conn.execute("SELECT cost_usd FROM sessions_fact").fetchone()
        finally:
            conn.close()
        self.assertEqual(cost, 7.0, "store.py re-estimates an imported session instead of keeping its cost")

    def test_standard_row_without_speed_tier_still_imports_as_standard(self):
        rec = ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(row())))
        self.assertEqual(rec.speed_tier, "standard")
        self.assertNotIn("speed_tier", ledger.export_ledger_records([rec])[0])


# ---------------------------------------------------------------- F3 conflicts
class TestF3Conflicts(_TmpCase):
    def test_equal_score_conflict_is_refused_in_both_orders(self):
        a = self.write("a.jsonl", [row(model="unknown-private-model", api_equiv_cost_usd=1)])
        b = self.write("b.jsonl", [row(model="unknown-private-model", api_equiv_cost_usd=99, host_tag="host-b")])
        for order in ([a, b], [b, a]):
            with self.subTest(order=[p.name for p in order]):
                with self.assertRaisesRegex(ValueError, "conflict"):
                    ledger.merge_session_dicts_with_ledgers([], order)
                with self.assertRaisesRegex(ValueError, "conflict"):
                    ledger.merge_sessions_with_ledgers([], order)

    def test_quota_cli_refuses_conflict_instead_of_order_dependent_total(self):
        paths = [self.write(f"host{i}.jsonl", [row(model="private-unpriced-model", api_equiv_cost_usd=c)])
                 for i, c in enumerate((1, 99))]
        for ordering in (paths, list(reversed(paths))):
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(cli, "_load_quota_rows", return_value=[]), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.quota_command(self.tmp, None, None, reset_anchor="2026-10-01T00:00:00Z",
                                         used_pct=50, as_of="2026-10-02T00:00:00Z", no_refresh=True,
                                         as_json=True, import_ledgers=ordering)
            self.assertEqual(code, 2, f"quota accepted conflicting ledgers: {out.getvalue()[:200]}")
            self.assertIn("conflict", err.getvalue())

    def test_identical_rows_with_different_host_tags_are_order_independent(self):
        a = self.write("a.jsonl", [row(host_tag="host-a")])
        b = self.write("b.jsonl", [row(host_tag="host-b")])
        ab, _ = ledger.merge_session_dicts_with_ledgers([], [a, b])
        ba, _ = ledger.merge_session_dicts_with_ledgers([], [b, a])
        self.assertEqual(ab, ba)
        self.assertEqual(len(ab), 1)

    def test_exact_duplicates_and_unique_rows_still_merge(self):
        shared = row(session_id="shared")
        a = self.write("a.jsonl", [shared, row(session_id="only-a")])
        b = self.write("b.jsonl", [shared, row(session_id="only-b", host_tag="host-b")])
        merged, stats = ledger.merge_sessions_with_ledgers([], [a, b, a])
        self.assertEqual({s.session_id for s in merged}, {"shared", "only-a", "only-b"})
        self.assertEqual(stats["deduplicated_rows"], 3)


# ---------------------------------------------------------------- F4 start time
class TestF4StartTime(unittest.TestCase):
    def test_start_time_survives_export_import_reexport(self):
        original = row()
        imported = ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(original)))
        again = ledger.export_ledger_records([imported])[0]
        self.assertEqual(again["started_at"], original["started_at"])


# ---------------------------------------------------------------- F5 strict import
class TestF5StrictImport(unittest.TestCase):
    def test_duplicate_json_members_refused(self):
        raw = json.dumps(row())[:-1] + ', "cached_read": 999999999}'
        with self.assertRaisesRegex(ValueError, "duplicate"):
            ledger.parse_ledger_row(raw)

    def test_end_before_start_refused(self):
        with self.assertRaises(ValueError):
            ledger.parse_ledger_row(json.dumps(row(ended_at="2026-09-01T00:00:00Z")))

    def test_unsupported_schema_refused(self):
        with self.assertRaises(ValueError):
            ledger.parse_ledger_row(json.dumps(row(schema_version="tokenblame-ledger/not-a-version")))

    def test_zero_duration_and_current_schema_accepted(self):
        ok = ledger.parse_ledger_row(json.dumps(row(started_at="2026-10-01T11:00:00+00:00")))
        self.assertEqual(ok["schema_version"], ledger.LEDGER_SCHEMA_VERSION)


# ---------------------------------------------------------------- F6 huge counters
class TestF6Overflow(_TmpCase):
    def test_counter_above_json_safe_integer_refused(self):
        with self.assertRaises(ValueError):
            ledger.parse_ledger_row(json.dumps(row(cached_read=10 ** 309)))
        ledger.parse_ledger_row(json.dumps(row(cached_read=2 ** 53 - 1)))

    def test_oversized_integer_in_imported_ledger_does_not_crash_bloat_cli(self):
        path = self.write("huge.jsonl", [row(cached_read=10 ** 309)])
        with mock.patch.object(cli, "_load_quota_rows", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = cli.bloat_command(self.tmp, None, None, import_ledgers=[path], as_json=True, no_refresh=True)
            except OverflowError as exc:
                self.fail(f"CLI leaks OverflowError for an imported cached_read: {exc}")
        self.assertEqual(code, 2)


# ---------------------------------------------------------------- F7 / F8 survival
class TestF7F8Survival(unittest.TestCase):
    def inputs(self, surviving=100):
        epoch = dt.datetime(2026, 1, 1, tzinfo=UTC).timestamp()
        commits = {f"oid{i}": dict(epoch_sec=epoch) for i in range(5)}
        lines = {k: dict(added=20, surviving=surviving // 5) for k in commits}
        sessions = [dict(status="MEASURED", bucket_fidelity="4_bucket", causality_tier="EXACT_HOOK_OID",
                         model="fixture-model", provider="claude", linked_oids=[k], api_equiv_cost_usd=1)
                    for k in commits]
        return sessions, commits, lines, epoch + 30 * 86400

    def test_partial_unpriced_cost_is_not_measured_total(self):
        sessions, commits, lines, asof = self.inputs()
        sessions[0]["api_equiv_cost_usd"] = None
        result = survival.compute_surviving_efficiency(sessions, commits, lines, as_of_epoch=asof)["models"][0]
        self.assertNotEqual(result["status"], "MEASURED", "missing 1/5 session prices became a measured $4 total")
        self.assertIsNone(result["usd_per_100_surviving_lines"])

    def test_fully_priced_sample_is_still_measured(self):
        sessions, commits, lines, asof = self.inputs()
        result = survival.compute_surviving_efficiency(sessions, commits, lines, as_of_epoch=asof)["models"][0]
        self.assertEqual(result["status"], "MEASURED")
        self.assertEqual(result["usd_per_100_surviving_lines"], 5.0)

    def test_zero_guard_parameter_does_not_divide_by_zero(self):
        sessions, commits, lines, asof = self.inputs(surviving=0)
        try:
            result = survival.compute_surviving_efficiency(sessions, commits, lines, as_of_epoch=asof,
                                                           min_surviving_lines=0)
        except ValueError:
            return
        except ZeroDivisionError as exc:
            self.fail(f"zero minimum is accepted then divides by zero: {exc}")
        self.assertIsNone(result["models"][0]["usd_per_100_surviving_lines"])


# ---------------------------------------------------------------- parser properties (500 + 500)
def _random_row(rng, i):
    r = row(session_id=f"s{i}-{rng.randrange(10 ** 6)}", provider=rng.choice(["claude", "codex", "opencode"]),
            host_tag=rng.choice([None, "host-a", "host-b"]),
            model=rng.choice(["claude-opus-4-6", "claude-opus-5-5", "gpt-5.1-codex", "qwen3:8b"]),
            api_equiv_cost_usd=rng.choice([None, 0.0, round(rng.random() * 1000, 4)]))
    for field in ledger._INT_FIELDS:
        r[field] = rng.randrange(0, 2 ** 53)
    start = dt.datetime(2026, 1, 1, tzinfo=UTC) + dt.timedelta(seconds=rng.randrange(0, 300 * 86400))
    r["started_at"] = start.isoformat()
    r["ended_at"] = (start + dt.timedelta(seconds=rng.randrange(0, 86400))).isoformat()
    if rng.random() < 0.5:
        r["speed_tier"] = "fast"
    return r


class TestParserProperties(_TmpCase):
    def test_seeded_500_roundtrips(self):
        rng = random.Random(3182601)
        originals = []
        for i in range(500):
            parsed = ledger.parse_ledger_row(json.dumps(_random_row(rng, i)))
            self.assertEqual(ledger.parse_ledger_row(json.dumps(parsed)), parsed, f"case {i}")
            originals.append(parsed)
        self.assertEqual(ledger.load_imported_ledgers([self.write("random.jsonl", originals)]), originals)

    def test_seeded_500_malformed_refused(self):
        rng = random.Random(3182602)

        def mutate(r):
            kind = rng.randrange(10)
            if kind == 0:
                return json.dumps(r)[:-1] + f', "{rng.choice(list(r))}": 1}}'
            if kind == 1:
                r[rng.choice(ledger._INT_FIELDS)] = rng.choice([True, False, -1, -(2 ** 40), 1.5, "7", None])
            elif kind == 2:
                r[rng.choice(ledger._INT_FIELDS)] = rng.randrange(2 ** 53, 2 ** 80)
            elif kind == 3:
                r["schema_version"] = rng.choice(["tokenblame-ledger/9.9", "tokenblame-ledger/", "x", 1, None])
            elif kind == 4:
                r["ended_at"], r["started_at"] = "2025-01-01T00:00:00+00:00", "2025-01-02T00:00:00+00:00"
            elif kind == 5:
                r["speed_tier"] = rng.choice(["turbo", "", 1, None, "FAST "])
            elif kind == 6:
                r.pop(rng.choice(sorted(ledger._REQUIRED_IMPORT_KEYS)))
            elif kind == 7:
                return rng.choice(["[]", "{}", "null", "not json", json.dumps(list(r.items()))])
            elif kind == 8:
                r["api_equiv_cost_usd"] = rng.choice([-0.01, True, "1.0"])
                if rng.random() < 0.3:
                    return json.dumps(r)[:-1].replace(f'"api_equiv_cost_usd": {json.dumps(r["api_equiv_cost_usd"])}',
                                                      '"api_equiv_cost_usd": NaN') + "}"
            else:
                r[rng.choice(["provider", "session_id", "model", "started_at", "ended_at"])] = rng.choice(
                    ["", "   ", 5, None, True])
            return json.dumps(r)

        for i in range(500):
            text = mutate(_random_row(rng, i))
            with self.subTest(case=i, text=text[:120]), self.assertRaises(ValueError):
                ledger.parse_ledger_row(text)


if __name__ == "__main__":
    unittest.main()
