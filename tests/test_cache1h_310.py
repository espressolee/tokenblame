"""3.1.0: one-hour cache writes cost twice the input price, five-minute writes 1.25 times. The tokens stay the same."""
from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import unittest

from test_gap310 import MAIN, OTHER, Logs
from tokenblame import bloat, cli, items, ledger, prescribe, quota, schema
from tokenblame.harvesters import harvest_cache_path, parse_claude_jsonl
from tokenblame.schema import TokenBuckets

M = 1_000_000


def split(five: int, hour: int) -> dict:
    return {"cache_creation": {"ephemeral_5m_input_tokens": five, "ephemeral_1h_input_tokens": hour}}


class Split(Logs):
    def one(self, n: tuple, extra: list[dict] = (), rid: str = "r1", **more):
        return self.log(self.request(rid, list(extra), n=n, **more))

    def buckets(self, f) -> TokenBuckets:
        (r,) = parse_claude_jsonl(f)
        return r.buckets

    def test_each_part_has_its_own_rate(self):
        b = self.buckets(self.one((0, 3 * M, 0, 0), **split(M, 2 * M)))
        self.assertEqual((b.cache_write, b.cache_write_1h, b.cache_write_unsplit), (3 * M, 2 * M, 0))
        self.assertAlmostEqual(b.estimate_cost_usd(MAIN), 5 + 2 * 8)
        self.assertAlmostEqual(b.estimate_cost_usd(MAIN, "fast"), 2 * (5 + 2 * 8))

    def test_every_claude_model(self):
        for model, (r_in, r_cw, _r, _o, _s) in schema.MODEL_RATE_CARD_PER_1M.items():
            b = TokenBuckets(cache_write=2 * M, cache_write_1h=M)
            if model.startswith("claude-"):
                self.assertAlmostEqual(r_cw, 1.25 * r_in, msg=model)
                self.assertAlmostEqual(b.estimate_cost_usd(model), 3.25 * r_in, msg=model)
            else:
                self.assertAlmostEqual(b.estimate_cost_usd(model), 2 * r_cw, msg=model)

    def test_a_rate_from_the_users_file_is_used_for_all_writes(self):
        with schema.user_pricing({MAIN: (1.0, 3.0, 1.0, 1.0)}):
            self.assertAlmostEqual(TokenBuckets(cache_write=M, cache_write_1h=M).estimate_cost_usd(MAIN), 3.0)

    def test_what_has_no_split_gets_the_five_minute_rate_and_is_counted(self):
        for more, want in (({}, (0, 100)), (split(10, 60), (60, 30)), (split(60, 60), (0, 100)),
                           ({"cache_creation": "x"}, (0, 100)), (split(0, 100), (100, 0))):
            with self.subTest(more):
                b = TokenBuckets()
                for r in parse_claude_jsonl(self.log(self.request("r1", [], n=(0, 100, 0, 0), **more), f"s{self.w.n}")):
                    b.add(r.buckets)
                self.w.n += 1
                self.assertEqual((b.cache_write, b.cache_write_1h, b.cache_write_unsplit), (100, *want))

    def test_advisor(self):
        f = self.one((0, 0, 0, 0), [{**self.advice(OTHER, (0, M, 0, 0)), **split(0, M)}])
        self.assertAlmostEqual(sum(r.session_cost_usd() or 0 for r in parse_claude_jsonl(f)), 16.0)

    def test_every_place_says_the_same(self):
        for i in range(3):
            self.one((M, 2 * M, M, M), [{**self.advice(OTHER, (0, M, 0, 0)), **split(0, M)}], rid=f"r{i}",
                     **split(M // 2, M))
        want = 3 * (4 + 0.5 * 5 + 8 + 0.5 * 5 + 0.2 + 20 + 16)
        got = self.same_as_fresh()
        self.assertEqual(got["cache_write"], 3 * 3 * M)
        ir = json.loads((self.w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(ir["totals"]["api_equiv_cost_usd"], want, 2)
        self.assertEqual(ir["totals"]["measured_buckets"]["cache_write_1h"], 6 * M)
        self.assertEqual(ir["totals"]["measured_buckets"]["cache_write_unsplit"], 3 * M // 2)
        self.assertAlmostEqual(sum(m["api_equiv_cost_usd"] for m in ir["models"]), want, 2)
        with contextlib.closing(sqlite3.connect(self.w.out / "observatory.sqlite")) as c:
            rows = [json.loads(r[0]) for r in c.execute("SELECT session_json FROM sessions_fact")]
            self.assertAlmostEqual(c.execute("SELECT sum(cost_usd) FROM sessions_fact").fetchone()[0], want, 2)
        self.assertAlmostEqual(sum(r["api_equiv_cost_usd"] for r in rows), want, 2)
        q = quota.calibrate_quota(rows, reset_anchor="2020-01-01T00:00:00Z", next_reset="2090-01-01T00:00:00Z",
                                  used_pct=50, provider="claude")
        self.assertAlmostEqual(q["window_api_equiv_usd"], want, 2)
        seg = items.segment_file(self.w.claude / "a.jsonl", "claude", [(3, "d1", 0.0)])
        self.assertAlmostEqual(sum(r["cost"] for s in seg["segments"] for r in s["rows"]), want, 6)
        for r in rows:  # without a stored cost the ledger computes the same
            (out,) = ledger.export_ledger_records([{k: v for k, v in r.items() if k != "api_equiv_cost_usd"}])
            self.assertAlmostEqual(out["api_equiv_cost_usd"], r["api_equiv_cost_usd"], 4)
        with contextlib.redirect_stdout(io.StringIO()) as text:
            cli.main(["build", "--shareable", "--out-dir", str(self.w.out)])
        self.assertRegex(text.getvalue(), r"1,500,000 .*5-minute rate")
        for name in ("observatory.html", "shareable-observatory.html"):
            self.assertIn("1,500,000", (self.w.out / name).read_text(encoding="utf-8"), name)
        public = json.loads((self.w.out / "shareable-ir.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(public["totals"]["api_equiv_cost_usd"], want, 2)

    def test_a_restart_and_a_write_after_a_break_cost_the_rate_of_the_session(self):
        row = {"model": MAIN, "status": "MEASURED", "bucket_fidelity": "4_bucket", "session_id": "s",
               "provider": "claude", "speed_tier": "standard", "request_count": 10, "api_equiv_cost_usd": 50.0,
               "buckets": {"uncached_input": 0, "cache_write": M, "cache_write_1h": M, "cached_read": 0},
               "forensics": {"ttl": {"cache_write_total": M, "spike_cache_write_after_gap": M, "gaps_gt_300s": 1}}}
        got = bloat.analyze_session_bloat(row, seed_tokens=M)
        self.assertAlmostEqual(got["restart_cost_usd"], 8.0)
        (ttl,) = [p for p in prescribe.build_prescriptions([row])["prescriptions"] if p["tokens"] == M]
        self.assertAlmostEqual(ttl["usd"], 8.0)

    def test_an_imported_session_costs_the_same_in_the_totals_and_in_its_row(self):
        f = self.one((0, M, 0, 0), **split(0, M))
        (r,) = parse_claude_jsonl(f)
        path = self.w.home / "other.jsonl"
        ledger.write_ledger_jsonl(path, ledger.export_ledger_records([r], host_tag="other"))
        f.unlink()
        built = self.w.build(self.w.out)
        self.assertEqual(built["totals"]["measured_buckets"]["cache_write"], 0)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["build", "--out-dir", str(self.w.out), "--import-ledger", str(path)])
        ir = json.loads((self.w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(ir["totals"]["api_equiv_cost_usd"], 8.0)


class OldStore(Logs):
    def age(self, counters: bool = True) -> None:
        """Rows as an older version wrote them: no split in the row, and the counters of `forensics.ttl` or not."""
        with contextlib.closing(sqlite3.connect(harvest_cache_path(self.w.out))) as c, c:
            for path, text in c.execute("SELECT path, records_json FROM file_cache").fetchall():
                rows = [{k: v for k, v in {**r, "observation_version": 1}.items()
                         if k not in ("cache_write_1h", "cache_write_unsplit")} for r in json.loads(text)]
                for r in rows if not counters else ():
                    del r["forensics"]["ttl"]
                c.execute("UPDATE file_cache SET records_json = ? WHERE path = ?", (json.dumps(rows), path))

    def one(self, n: tuple, **more):
        return self.log(self.request("r1", [], n=n, **more))

    def cost(self) -> float:
        return self.w.build(self.w.out)["totals"]["api_equiv_cost_usd"]

    def test_a_log_that_is_still_there_is_read_again(self):
        self.one((0, 2 * M, 0, 0), **split(M, M))
        want = self.cost()
        self.age(counters=False)
        self.assertEqual((self.cost(), want), (13.0, 13.0))

    def test_a_deleted_log_gets_the_split_of_its_kept_counters(self):
        f = self.one((0, 2 * M, 0, 0), **split(M // 2, M))
        self.cost()
        self.age()
        f.unlink()
        self.assertEqual(self.cost(), 13.0)
        b = self.w.build(self.w.out)["totals"]["measured_buckets"]
        self.assertEqual((b["cache_write"], b["cache_write_1h"], b["cache_write_unsplit"]), (2 * M, M, M // 2))

    def test_a_deleted_log_without_counters_is_named(self):
        f = self.one((0, 2 * M, 0, 0), **split(0, 2 * M))
        self.cost()
        self.age(counters=False)
        f.unlink()
        built = self.w.build(self.w.out)
        self.assertEqual(built["totals"]["measured_buckets"]["cache_write"], 0)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["build", "--out-dir", str(self.w.out), "--import-ledger", str(path)])
        ir = json.loads((self.w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertAlmostEqual(ir["totals"]["api_equiv_cost_usd"], 8.0)


class OldStore(Logs):
    def age(self, counters: bool = True) -> None:
        """Rows as an older version wrote them: no split in the row, and the counters of `forensics.ttl` or not."""
        with contextlib.closing(sqlite3.connect(harvest_cache_path(self.w.out))) as c, c:
            for path, text in c.execute("SELECT path, records_json FROM file_cache").fetchall():
                rows = [{k: v for k, v in {**r, "observation_version": 1}.items()
                         if k not in ("cache_write_1h", "cache_write_unsplit")} for r in json.loads(text)]
                for r in rows if not counters else ():
                    del r["forensics"]["ttl"]
                c.execute("UPDATE file_cache SET records_json = ? WHERE path = ?", (json.dumps(rows), path))

    def one(self, n: tuple, **more):
        return self.log(self.request("r1", [], n=n, **more))

    def cost(self) -> float:
        return self.w.build(self.w.out)["totals"]["api_equiv_cost_usd"]

    def test_a_log_that_is_still_there_is_read_again(self):
        self.one((0, 2 * M, 0, 0), **split(M, M))
        want = self.cost()
        self.age(counters=False)
        self.assertEqual((self.cost(), want), (13.0, 13.0))

    def test_a_deleted_log_gets_the_split_of_its_kept_counters(self):
        f = self.one((0, 2 * M, 0, 0), **split(M // 2, M))
        self.cost()
        self.age()
        f.unlink()
        self.assertEqual(self.cost(), 13.0)
        b = self.w.build(self.w.out)["totals"]["measured_buckets"]
        self.assertEqual((b["cache_write"], b["cache_write_1h"], b["cache_write_unsplit"]), (2 * M, M, M // 2))

    def test_a_deleted_log_without_counters_is_named(self):
        f = self.one((0, 2 * M, 0, 0), **split(0, 2 * M))
        self.cost()
        self.age()
        with contextlib.closing(sqlite3.connect(harvest_cache_path(self.w.out))) as c, c:
            for path, text in c.execute("SELECT path, records_json FROM file_cache").fetchall():
                rows = [{**r, "forensics": {k: v for k, v in r["forensics"].items() if k != "ttl"}}
                        for r in json.loads(text)]
                c.execute("UPDATE file_cache SET records_json = ? WHERE path = ?", (json.dumps(rows), path))
        f.unlink()
        built = self.w.build(self.w.out)
        self.assertEqual(built["totals"]["api_equiv_cost_usd"], 10.0)
        self.assertEqual(built["totals"]["measured_buckets"]["cache_write_unsplit"], 2 * M)


class SavedRate(Logs):
    ARGS = ("--reset-anchor", "2020-01-01T00:00:00Z", "--next-reset", "2090-01-01T00:00:00Z")

    def quota(self, *args: str) -> tuple[dict, str]:
        out = []
        for extra in (["--json"], []):
            with contextlib.redirect_stdout(io.StringIO()) as text:
                self.assertEqual(cli.main(["quota", "--no-refresh", "--out-dir", str(self.w.out), *args, *extra]), 0)
            out.append(text.getvalue())
        return json.loads(out[0]), out[1]

    def saved(self, provider: str, old: bool) -> None:
        self.log(self.request("r1", [], n=(0, M, 0, 0), **split(0, M)))
        self.w.build(self.w.out)
        self.quota(*self.ARGS, "--usd-per-pct", "2", "--provider", provider, "--save")
        path = self.w.out / "quota_calibration.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("rate_warning", data)
        if old:
            del data["cache_write_rates"]
            path.write_text(json.dumps(data), encoding="utf-8")

    def page(self) -> str:
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["build", "--out-dir", str(self.w.out), "--quota-file", str(self.w.out / "quota_calibration.json")])
        return (self.w.out / "observatory.html").read_text(encoding="utf-8")

    def test_an_old_rate_is_named_everywhere_and_stays_old_when_saved_again(self):
        self.saved("claude", old=True)
        for args in ((), ("--save",), ()):
            data, text = self.quota(*args)
            self.assertIn("fit it again", data["rate_warning"])
            self.assertIn("fit it again", text)
        self.assertIn("fit it again", self.page())

    def test_a_rate_of_this_version_or_a_given_one_has_no_warning(self):
        self.saved("claude", old=False)
        self.assertNotIn("rate_warning", self.quota()[0])
        self.assertNotIn("fit it again", self.page())
        self.saved("claude", old=True)
        self.assertNotIn("rate_warning", self.quota("--usd-per-pct", "3")[0])

    def test_codex_rates_are_not_affected(self):
        self.saved("codex", old=True)
        self.assertNotIn("rate_warning", self.quota()[0])


class TwoAnswers(Logs):
    """The split of one requestId by message id, together with the advisor and Claude Code's own sum."""

    def answer(self, mid: str, n: tuple, its: list[dict] = ()) -> str:
        d = json.loads(self.request("r1", [], n=n, lines=1))
        d["message"].update(id=mid)
        d["message"]["usage"]["iterations"] = list(its)
        d["uuid"] = mid + str(n)
        return json.dumps(d) + "\n"

    def test_both_answers_and_both_advisors_count(self):
        f = self.log(self.answer("m1", (10, 0, 0, 1), [self.advice(OTHER, (5, 0, 0, 1))])
                     + self.answer("m2", (20, 0, 0, 2), [self.advice(OTHER, (7, 0, 0, 1))]))
        self.assertEqual(self.sums(f), {(MAIN, "standard"): (30, 0, 0, 3, 2), (OTHER, "standard"): (12, 0, 0, 2, 2)})

    def test_an_answer_with_only_advisor_tokens_is_not_dropped(self):
        f = self.log(self.answer("m1", (10, 0, 0, 1)) + self.answer("m2", (0, 0, 0, 0), [self.advice(OTHER, (7, 0, 0, 1))]))
        self.assertEqual(self.sums(f)[OTHER, "standard"], (7, 0, 0, 1, 1))

    def test_a_second_answer_in_a_later_step(self):
        self.log(self.answer("m1", (10, 0, 0, 1)))
        self.w.build(self.w.out)
        self.log(self.answer("m2", (20, 0, 0, 2)))
        self.w.check(self)
        self.assertEqual(self.same_as_fresh()["uncached_input"], 30)


if __name__ == "__main__":
    unittest.main()
