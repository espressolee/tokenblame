"""3.1.0: Claude calls outside the top-level usage (advisor, compaction in the API) and Claude Code's own sum."""
from __future__ import annotations

import contextlib
import io
import json
import re
from pathlib import Path
import sqlite3
import unittest

from test_fix310 import Case
from test_tb1_incremental import _iso
from tokenblame import cli, items, log_format, redact, schema
from tokenblame.harvesters import harvest_cache_path, parse_claude_jsonl

ROOT = Path(__file__).resolve().parents[1]
MAIN, OTHER = "claude-opus-5-5", "claude-fable-5-2"
TOP = (100, 20, 3000, 50)  # input, cache write, cache read, output


def usage(n: tuple) -> dict:
    return dict(zip(("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"), n))


def own(**models: tuple) -> str:
    """Claude Code's own sum: cumulative per model, without a time."""
    names = ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")
    return json.dumps({"type": "cost-state", "sessionId": "sid-a", "totalCostUSD": 1.0, "modelUsage": {
        "claude-" + m.replace("_", "-"): dict(zip(names, n)) for m, n in models.items()}}) + "\n"


class Logs(Case):
    def request(self, rid: str, extra: list[dict], n: tuple = TOP, lines: int = 3, side: bool = False,
                sid: str = "sid-a", **more) -> str:
        """One request, streamed on several lines that all repeat its usage: two own iterations and `extra`."""
        self.w.now += 60
        half = tuple(x // 2 for x in n)
        its = [{"type": "message", **usage(half)}, *extra, {"type": "message", **usage(half)}]
        return "".join(json.dumps({
            "type": "assistant", "sessionId": sid, "cwd": str(self.w.repos[0]), "gitBranch": "main", "version": "2.1.0",
            "timestamp": _iso(self.w.now), "requestId": rid, "uuid": f"{rid}-{i}", "isSidechain": side,
            "message": {"id": "m" + rid, "model": MAIN, "content": [{"type": "text", "text": "x"}],
                        "usage": {**usage(n), "iterations": its, **more}}}) + "\n" for i in range(lines))

    @staticmethod
    def advice(model: str = MAIN, n: tuple = (40000, 0, 0, 900)) -> dict:
        return {"type": "advisor_message", "model": model, **usage(n)}

    def log(self, text: str, name: str = "a") -> Path:
        f = self.w.claude / f"{name}.jsonl"
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a") as h:
            h.write(text)
        return f

    @staticmethod
    def sums(f: Path) -> dict:
        return {(r.model, r.speed_tier): (r.buckets.uncached_input, r.buckets.cache_write, r.buckets.cached_read,
                                          r.buckets.generated_output, r.request_count) for r in parse_claude_jsonl(f)}


class Advisor(Logs):
    def test_three_streamed_lines_count_the_advisor_once(self):
        f = self.log(self.request("r1", [self.advice()]))
        self.assertEqual(self.sums(f), {(MAIN, "standard"): (40100, 20, 3000, 950, 2)})

    def test_another_model_gets_its_own_record_and_price(self):
        f = self.log(self.request("r1", [self.advice(OTHER)]))
        self.assertEqual(self.sums(f), {(MAIN, "standard"): (*TOP, 1), (OTHER, "standard"): (40000, 0, 0, 900, 1)})
        main, other = parse_claude_jsonl(f)
        self.assertEqual((other.day, other.session_id, other.cwd, other.timestamp),
                         (main.day, main.session_id, main.cwd, main.timestamp))
        self.assertAlmostEqual(other.session_cost_usd(), (40000 * 8 + 900 * 40) / 1e6)

    def test_a_fast_request_does_not_make_its_advisor_fast(self):
        f = self.log(self.request("r1", [self.advice()], speed="fast"))
        self.assertEqual(self.sums(f), {(MAIN, "fast"): (*TOP, 1), (MAIN, "standard"): (40000, 0, 0, 900, 1)})

    def test_an_api_compaction_uses_the_model_of_the_request(self):
        f = self.log(self.request("r1", [{"type": "compaction", **usage((500, 0, 0, 70))}]))
        self.assertEqual(self.sums(f), {(MAIN, "standard"): (600, 20, 3000, 120, 2)})

    def test_message_iterations_are_never_added(self):
        f = self.log(self.request("r1", []))
        self.assertEqual(self.sums(f), {(MAIN, "standard"): (*TOP, 1)})

    def test_the_evidence_stays_with_the_request(self):
        plain = self.log(self.w.claude_lines("sid-a", self.w.repos[0]))
        want = parse_claude_jsonl(plain)[0]
        rows = plain.read_text().splitlines()
        d = json.loads(rows[0])
        d["message"]["usage"]["iterations"] = [self.advice(OTHER)]
        main, other = parse_claude_jsonl(self.log("\n".join([json.dumps(d), *rows[1:]]) + "\n", "b"))
        self.assertEqual((main.transcript_oids, main.commit_evidence, main.forensics),
                         (want.transcript_oids, want.commit_evidence, want.forensics))
        self.assertTrue(main.transcript_oids)
        self.assertEqual((other.transcript_oids, other.commit_evidence), ([], []))

    def test_cache_writes_of_the_advisor_keep_the_ttl_total_true(self):
        (r,) = parse_claude_jsonl(self.log(self.request("r1", [self.advice(n=(10, 700, 0, 5))])))
        self.assertEqual(r.forensics["ttl"]["cache_write_total"], r.buckets.cache_write)

    def test_subagent_log(self):
        self.log(self.request("r1", []))
        self.log(self.request("r2", [self.advice(OTHER)], side=True), "a/subagents/agent-1")
        self.assertEqual(self.same_as_fresh(), {"uncached_input": 40200, "cache_write": 40, "cached_read": 6000,
                                                "generated_output": 1000})

    def test_unknown_iteration_types_are_named_and_not_added(self):
        odd = [{"type": "critic_message", "model": OTHER, **usage((7, 0, 0, 7))}, {"type": "empty_message"},
               {"type": "advisor_message", **usage((7, 0, 0, 7))}, "text"]
        f = self.log(self.request("r1", odd))
        self.assertEqual(self.sums(f), {(MAIN, "standard"): (*TOP, 1)})
        got = log_format.format_warnings(parse_claude_jsonl(f))
        self.assertEqual([(w["field"], w["problem"], w["records"], w["sessions_not_measured"]) for w in got],
                         [("advisor_message", log_format.UNKNOWN_TYPE, 1, 0),
                          ("critic_message", log_format.UNKNOWN_TYPE, 1, 0)])

    def test_a_session_read_in_two_steps_equals_a_full_read(self):
        text = self.request("r1", [self.advice(OTHER)]) + own(opus_5_5=(200, 40, 9000, 60))
        first, rest = text.splitlines(True)[:2], text.splitlines(True)[2:]
        self.log("".join(first))
        self.same_as_fresh()
        self.log("".join(rest) + self.request("r2", [self.advice()]))
        got = self.same_as_fresh()
        self.assertEqual((got["uncached_input"], got["generated_output"]), (80200, 1900))
        self.w.check(self)

    def test_items_agree(self):
        f = self.log(self.request("r1", [self.advice(OTHER)]) + self.request("r2", [self.advice(OTHER)]))
        got = items.segment_file(f, "claude", [(3, "d1", 0.0)])
        self.assertFalse(got["mismatch"] or got["withheld"])
        self.assertEqual([[(r["model"], r["uncached_input"], r["requests"]) for r in s["rows"]]
                          for s in got["segments"]], [[(OTHER, 40000, 1), (MAIN, 100, 1)]] * 2)

    def test_rows_cached_by_older_code_are_read_again(self):
        self.log(self.request("r1", [self.advice()]))
        want = self.tokens()
        self.assertEqual(want["uncached_input"], 40100)
        with sqlite3.connect(harvest_cache_path(self.w.out)) as c:
            for path, text in c.execute("SELECT path, records_json FROM file_cache").fetchall():
                rows = [{**r, "observation_version": 1, "uncached_input": 100, "visible_output": 50}
                        for r in json.loads(text)]
                c.execute("UPDATE file_cache SET records_json = ? WHERE path = ?", (json.dumps(rows), path))
        c.close()
        self.assertEqual(self.tokens(), want)


class OwnSum(Logs):
    """One compaction: Claude Code's sum holds its tokens, the log has no request for it."""

    def background(self, **kw) -> dict:
        return self.w.build(self.w.out, **kw)["totals"]["claude_background"]

    def compacted(self) -> None:
        text = self.request("r1", [self.advice()])
        text += json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": _iso(self.w.now),
                            "compactMetadata": {"trigger": "auto", "preTokens": 5000}}) + "\n"
        self.log(self.request("r3", [], side=True), "a/subagents/agent-1")
        text += self.request("r2", [])
        # Ours up to here: three requests and one advisor. Claude Code has the compaction on top, and less cache write.
        self.log(text + own(opus_5_5=(300 + 40000 + 2190, 50, 9000 + 5000, 150 + 900 + 6800),
                            haiku_5_5=(11, 0, 0, 2)))

    def test_the_rest_stands_beside_the_totals(self):
        self.compacted()
        got = self.same_as_fresh()
        self.assertEqual(got, {"uncached_input": 40300, "cache_write": 60, "cached_read": 9000,
                               "generated_output": 1050})
        b = self.background()
        self.assertEqual(b["by_model"], {
            MAIN: {"uncached_input": 2190, "cache_write": 0, "cached_read": 5000, "generated_output": 6800},
            "claude-haiku-5-5": {"uncached_input": 11, "cache_write": 0, "cached_read": 0, "generated_output": 2}})
        self.assertEqual((b["tokens"], b["sessions"], b["sessions_unknown"], b["requests_after"]), (14003, 1, 0, 0))
        self.assertEqual(b, self.background(full=True))

    def test_after_the_last_sum_and_without_one_it_is_unknown(self):
        self.compacted()
        self.log(self.request("r4", []))
        self.log(self.request("r5", [], side=True), "a/subagents/agent-2")
        self.log(self.request("r6", [], sid="sid-b"), "b")
        b = self.background()
        self.assertEqual((b["tokens"], b["sessions"], b["sessions_unknown"], b["requests_after"]), (14003, 1, 1, 2))
        text = log_format.background_text(b)
        self.assertRegex(text, r"unknown for 1 session\b.*2 requests")

    def test_a_subagent_that_runs_across_the_sum_makes_it_unknown(self):
        self.log(self.request("s1", [], side=True), "a/subagents/agent-1")
        self.log(self.request("r1", []) + own(opus_5_5=(900, 40, 6000, 100)))
        self.log(self.request("s2", [], side=True), "a/subagents/agent-1")
        b = self.background()
        self.assertEqual((b["tokens"], b["sessions"], b["sessions_unknown"]), (0, 0, 1))

    def test_it_is_shown_and_does_not_leave_the_computer(self):
        self.compacted()
        built = self.w.build(self.w.out)
        self.assertIn("14,003", (self.w.out / "observatory.html").read_text(encoding="utf-8"))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["build", "--out-dir", str(self.w.out)])
        self.assertIn("14,003", out.getvalue())
        self.assertNotIn("claude_background", redact.build_shareable_ir(built)["totals"])

    def test_reading_on_after_a_sum_and_an_unknown_type_counts_neither_twice(self):
        self.log(self.request("r1", [{"type": "critic_message", **usage((7, 0, 0, 7))}]) + own(opus_5_5=(150, 20, 3000, 50)))
        self.w.build(self.w.out)
        for n in (1, 2):
            self.log(self.request(f"x{n}", []))
            self.w.check(self)
            t = json.loads((self.w.out / "observatory-ir.json").read_text(encoding="utf-8"))["totals"]
            self.assertEqual([w["records"] for w in t["format_warnings"]], [1])
            self.assertEqual((t["claude_background"]["tokens"], t["claude_background"]["requests_after"]), (50, n))

    def test_a_sum_that_cannot_be_read_is_unknown(self):
        self.log(self.request("r1", []) + json.dumps({"type": "cost-state", "modelUsage": {MAIN: {"inputTokens": "x"}}})
                 + "\n")
        self.assertEqual(self.background()["sessions_unknown"], 1)


class Prices(Case):
    def test_the_rates_are_those_of_the_price_page(self):
        for model, want in {"claude-opus-5-6": (4, 5, .2, 20), "claude-opus-5-5": (4, 5, .2, 20),
                            "claude-sonnet-5-6": (2, 2.5, .1, 10), "claude-sonnet-5-5": (2, 2.5, .1, 10),
                            "claude-haiku-5-5": (.1, .125, .01, .5)}.items():
            self.assertEqual(schema.resolve_model_pricing(model)[0], want, model)
            self.assertTrue(schema.PRICING_REFERENCES[model]["source_url"])
        self.assertEqual(schema.resolve_model_pricing("claude-opus-5-6", "fast")[0], (8, 10, .4, 40))


class Texts(Case):
    def test_the_missing_calls_are_named(self):
        for name in ("README.md", "docs/advanced.md", "ROADMAP.md", "tokenblame/log_format.py"):
            text = " ".join((ROOT / name).read_text(encoding="utf-8").replace("#", " ").split())
            self.assertNotIn("cause is not known", text, name)
            self.assertNotIn("5.3 %", text, name)
        doc = (ROOT / "docs" / "advanced.md").read_text(encoding="utf-8")
        part = doc.split("## Claude cost is a lower bound")[1].split("\n## ")[0]
        for words in ("dvisor", "ompaction", "probably", "400 sessions", "lower bound", "cost"):
            self.assertIn(words, part)
        self.assertGreaterEqual(len(re.findall(r"\d+(?:\.\d+)? %", part)), 4)


if __name__ == "__main__":
    unittest.main()
