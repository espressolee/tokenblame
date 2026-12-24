"""Fix round 1 (item 380): how records of one Claude request id are counted. All fixtures are synthetic."""
from __future__ import annotations

import json
import random
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

from tokenblame import schema
from tokenblame.harvesters import IncrementalCache, harvest_all, parse_claude_jsonl
from tokenblame.items import segment_file

ROOT = Path(__file__).resolve().parents[1]
BASE = "ee165bb"
OPUS56, OPUS55, DATED = "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5-6-20261215"


def rec(rid, mid, model=OPUS56, inp=0, out=0, cw=0, cr=0, ts="2026-12-22T01:00:00.000Z", tool=None, n=0):
    msg = {"model": model, "role": "assistant",
           "content": [{"type": "tool_use", "id": tool, "name": "Read", "input": {}} if tool
                       else {"type": "text", "text": "ok"}],
           "usage": {"input_tokens": inp, "output_tokens": out, "cache_creation_input_tokens": cw,
                     "cache_read_input_tokens": cr}}
    if mid is not None:
        msg["id"] = mid
    row = {"type": "assistant", "uuid": f"u{n}-{rid}-{mid}-{inp}-{out}-{cw}-{cr}-{model}", "sessionId": "s-1",
           "timestamp": ts, "message": msg}
    if rid is not None:
        row["requestId"] = rid
    return row


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "s-1.jsonl"

    def write(self, rows):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return self.path

    def parse(self, rows, parser=parse_claude_jsonl):
        """[(model, requests, input, cache_write, cache_read, output)] sorted."""
        return sorted((r.model, r.request_count, r.buckets.uncached_input, r.buckets.cache_write,
                       r.buckets.cached_read, r.buckets.generated_output) for r in parser(self.write(rows)))


class MissingMessageId(_Tmp):  # F3
    def test_partial_without_id_then_final_with_id(self):
        self.assertEqual(self.parse([rec("r1", None, inp=100, out=5), rec("r1", "m1", inp=100, out=50)]),
                         [(OPUS56, 1, 100, 0, 0, 50)])

    def test_final_without_id_after_id(self):
        self.assertEqual(self.parse([rec("r1", "m1", inp=100, out=5), rec("r1", None, inp=100, out=50)]),
                         [(OPUS56, 1, 100, 0, 0, 50)])

    def test_record_without_id_joins_the_open_answer(self):
        self.assertEqual(self.parse([rec("r1", "m1", inp=1, out=2), rec("r1", "m2", inp=3, out=4),
                                     rec("r1", None, inp=30, out=40)]),
                         [(OPUS56, 2, 31, 0, 0, 42)])


class SameMessageId(_Tmp):  # F4
    def test_model_string_change_is_one_answer_and_last_wins(self):
        self.assertEqual(self.parse([rec("r1", "m1", OPUS56, inp=100, out=5),
                                     rec("r1", "m1", DATED, inp=100, out=50)]), [(DATED, 1, 100, 0, 0, 50)])

    def test_without_request_id(self):
        self.assertEqual(self.parse([rec(None, "m1", OPUS56, inp=100, out=5),
                                     rec(None, "m1", DATED, inp=100, out=50)]), [(DATED, 1, 100, 0, 0, 50)])


class ZeroAnswers(_Tmp):  # F5
    def test_empty_first_attempt_leaves_no_row(self):
        self.assertEqual(self.parse([rec("r1", "m1", OPUS56), rec("r1", "m2", OPUS55, inp=100, out=50)]),
                         [(OPUS55, 1, 100, 0, 0, 50)])

    def test_empty_second_attempt_leaves_no_row(self):
        self.assertEqual(self.parse([rec("r1", "m2", OPUS55, inp=100, out=50), rec("r1", "m1", OPUS56)]),
                         [(OPUS55, 1, 100, 0, 0, 50)])

    def test_trailing_zero_never_wipes_a_single_answer(self):
        self.assertEqual(self.parse([rec("r1", "m1", inp=100, out=50), rec("r1", "m1")]),
                         [(OPUS56, 1, 100, 0, 0, 50)])

    def test_trailing_zero_never_wipes_either_of_two_answers(self):
        rows = [rec("r1", "m1", OPUS56, inp=100, out=50), rec("r1", "m2", OPUS55, inp=200, out=80),
                rec("r1", "m1", OPUS56), rec("r1", "m2", OPUS55)]
        self.assertEqual(self.parse(rows), [(OPUS55, 1, 200, 0, 0, 80), (OPUS56, 1, 100, 0, 0, 50)])

    def test_tool_call_of_a_dropped_empty_answer_is_kept(self):
        recs = parse_claude_jsonl(self.write([rec("r1", "m1", OPUS56, tool="t1"),
                                              rec("r1", "m2", OPUS55, inp=1, out=1)]))
        self.assertEqual([(r.model, r.request_count) for r in recs], [(OPUS55, 1)])
        self.assertEqual(recs[0].forensics["tool_order"], [["Read"]])

    def test_report_written_by_a_dropped_empty_answer_is_kept(self):
        first = rec("r1", "m1", OPUS56)
        first["message"]["content"] = [{"type": "tool_use", "id": "w1", "name": "Write",
                                        "input": {"file_path": "/repo/out/REPORT.md"}}]
        result = {"type": "user", "timestamp": "2026-12-22T01:00:01.000Z",
                  "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "w1", "content": "ok"}]}}
        recs = parse_claude_jsonl(self.write([first, result, rec("r1", "m2", OPUS55, inp=1, out=1)]))
        self.assertEqual([c["path"] for r in recs for c in r.result_candidates], ["/repo/out/REPORT.md"])

    def test_all_answers_empty_is_one_request(self):
        self.assertEqual(self.parse([rec("r1", "m1", OPUS56), rec("r1", "m2", OPUS55)]), [(OPUS55, 1, 0, 0, 0, 0)])


class SplitKey(_Tmp):  # F7
    def test_each_token_kind_alone_makes_a_second_answer(self):
        for kind in ("inp", "out", "cw", "cr"):
            with self.subTest(kind=kind):
                got = self.parse([rec("r1", "m1", inp=1), rec("r1", "m2", **{kind: 7})])
                self.assertEqual(got[0][1], 2)
                self.assertEqual(sum(got[0][2:]), 8)

    def test_three_answers_are_three_requests(self):
        got = self.parse([rec("r1", "m1", inp=1), rec("r1", "m2", inp=2), rec("r1", "m3", inp=4)])
        self.assertEqual(got, [(OPUS56, 3, 7, 0, 0, 0)])

    def test_same_second_id_under_two_requests_does_not_collide(self):
        got = self.parse([rec("r1", "m1", inp=1), rec("r1", "shared", inp=2),
                          rec("r2", "m3", inp=4), rec("r2", "shared", inp=8)])
        self.assertEqual(got, [(OPUS56, 4, 15, 0, 0, 0)])


class ItemsAgreeWithParser(_Tmp):
    """`segment_file` with one dispatch boundary before line 1: nothing may be withheld or moved."""

    def segments(self, rows):
        got = segment_file(self.write(rows), "claude", [(1, "d1", 0.0)])
        flat = [[(r["model"], r["requests"], r["uncached_input"]) for r in s["rows"]] for s in got["segments"]]
        return flat, got["withheld"], got["revised"], got["mismatch"]

    def test_empty_second_answer_across_a_boundary(self):
        self.assertEqual(self.segments([rec("r1", "m1", inp=100, out=50), rec("r1", "m2", OPUS55)]),
                         ([[(OPUS56, 1, 100)], []], [], False, False))

    def test_empty_first_answer_across_a_boundary(self):
        self.assertEqual(self.segments([rec("r1", "m1"), rec("r1", "m2", OPUS55, inp=100, out=50)]),
                         ([[], [(OPUS55, 1, 100)]], [], False, False))

    def test_trailing_zero_record_across_a_boundary(self):
        self.assertEqual(self.segments([rec("r1", "m1", inp=100, out=50), rec("r1", "m1")]),
                         ([[(OPUS56, 1, 100)], []], [], False, False))

    def test_two_real_answers_are_booked_where_each_ran(self):
        self.assertEqual(self.segments([rec("r1", "m1", inp=100, out=50), rec("r1", "m2", OPUS55, inp=7, out=1)]),
                         ([[(OPUS56, 1, 100)], [(OPUS55, 1, 7)]], [], False, False))

    def test_one_answer_revised_across_a_boundary_is_still_withheld(self):
        flat, withheld, revised, mismatch = self.segments(
            [rec("r1", "m1", inp=100, out=5), rec("r1", "m1", inp=100, out=50)])
        self.assertEqual((flat, revised, mismatch), ([[], []], True, False))
        self.assertEqual([(r["model"], r["uncached_input"]) for r in withheld], [(OPUS56, 100)])


class Cache(_Tmp):
    """A transcript cached by the previous Claude parser is parsed again; a purged one keeps its record."""

    def test_old_claude_rows_are_reparsed_and_purged_ones_kept(self):
        base_dir = self.path.parent
        root = base_dir / "projects" / "-p"
        root.mkdir(parents=True)
        for name, hour in (("live", 1), ("gone", 2)):  # at one time they would be one moved log
            self.path = root / f"{name}.jsonl"
            self.write([rec(name, "m1", inp=5, out=1, ts=f"2026-12-22T0{hour}:00:00.000Z")])
        db = base_dir / "cache.sqlite"
        harvest_all(db, claude_root=base_dir / "projects", use_default_roots=False)
        cache = IncrementalCache(db)
        for path, blob in cache.conn.execute("SELECT path, records_json FROM file_cache").fetchall():
            old = [dict(r, observation_version=1) for r in json.loads(blob)]
            cache.conn.execute("UPDATE file_cache SET records_json = ? WHERE path = ?", (json.dumps(old), path))
        cache.close()
        (root / "gone.jsonl").unlink()
        recs, stats = harvest_all(db, claude_root=base_dir / "projects", use_default_roots=False)
        self.assertEqual((stats["cache_misses"], stats["retained_purged_records"], len(recs)), (1, 1, 2))


class Notes(unittest.TestCase):  # F6
    def test_rule_does_not_claim_the_logs_lack_the_cache_write_split(self):
        self.assertNotIn("logs do not split", schema._CLAUDE_RULE)
        self.assertIn("rate card", schema._CLAUDE_RULE)

    def test_opus_55_has_a_reference(self):
        self.assertEqual(schema.PRICING_REFERENCES["claude-opus-5-5"]["captured"], "2026-12-22")


def _base_parser():
    """`parse_claude_jsonl` as committed at BASE, or None when this checkout does not hold that commit."""
    got = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASE}:tokenblame/harvesters.py"],
                         capture_output=True, text=True)
    if got.returncode != 0:
        return None
    mod = types.ModuleType("tokenblame._base_harvesters")
    sys.modules[mod.__name__] = mod
    exec(compile(got.stdout, mod.__name__, "exec"), mod.__dict__)
    return mod.parse_claude_jsonl


class EqualsBase(_Tmp):
    """Generated sequences in which no request id carries two different non-empty message ids."""

    def rows(self, rng):
        out = []
        for n in range(rng.randint(1, 8)):
            rid = rng.choice(["r1", "r2", "r3", None])
            # one message id per request id; without a request id the message id is the key itself
            mid = rng.choice([None, f"m-{rid}" if rid else rng.choice(["m-a", "m-b"])])
            zero = rng.random() < 0.3
            count = lambda: 0 if zero else rng.choice([0, 1, 5, 120_000])  # noqa: E731
            out.append(rec(rid, mid, rng.choice([OPUS56, OPUS55, DATED]), inp=count(), out=count(), cw=count(),
                           cr=count(), n=n, tool=rng.choice([None, None, f"t{n}"]),
                           ts=f"2026-12-{rng.choice([21, 22])}T{rng.randint(0, 23):02d}:00:00.000Z"))
        return out

    @staticmethod
    def wipes(rows):
        """Indexes of all-zero records that follow real counts of their request and are not followed by real ones."""
        last_real, last = {}, {}
        for i, r in enumerate(rows):
            key = r.get("requestId") or r["message"].get("id") or f"line-{i}"
            last[key] = i
            if any(r["message"]["usage"].values()):
                last_real[key] = i
        return {key: i for key, i in last_real.items() if last[key] != i}

    def test_equality_with_base(self):
        base = _base_parser()
        if base is None:
            self.skipTest(f"commit {BASE} is not in this checkout")
        rng = random.Random(380)
        equal = wiped = 0
        for case in range(1500):
            rows = self.rows(rng)
            path = self.write(rows)
            def full(parser):
                out = []
                for r in parser(path):
                    d = r.to_dict()
                    d["buckets"].pop("cache_write_unsplit", None)  # newer than BASE; it changes no count and no cost
                    out.append(json.dumps([d, r.forensics], sort_keys=True))
                return sorted(out)
            if not self.wipes(rows):
                self.assertEqual(full(parse_claude_jsonl), full(base), f"case {case}: {rows}")
                equal += 1
                continue
            # base lets the trailing zero record wipe counts: the new counts are those of the last real record
            wiped += 1
            last_real = {}
            for i, r in enumerate(rows):
                if any(r["message"]["usage"].values()):
                    last_real[r.get("requestId") or r["message"].get("id") or f"line-{i}"] = r["message"]["usage"]
            got = parse_claude_jsonl(path)
            self.assertEqual(sum(r.buckets.uncached_input for r in got),
                             sum(u["input_tokens"] for u in last_real.values()), f"case {case}: {rows}")
            self.assertEqual(sum(r.buckets.generated_output for r in got),
                             sum(u["output_tokens"] for u in last_real.values()), f"case {case}: {rows}")
        self.assertGreaterEqual(equal, 500)
        self.assertGreater(wiped, 50)


if __name__ == "__main__":
    unittest.main()
