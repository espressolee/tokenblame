"""#378 round 1: review findings B1 (quoted preamble), B2 (.zst twins), B3 (cross-boundary revisions) and M1
(follow-up ancestry) for `tokenblame items`, each from the review's fixture recipe."""
from __future__ import annotations

import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from test_items_378 import (
    CTX_A,
    CTX_B,
    CTX_UNLINKED,
    SID_A,
    SID_B,
    _claude_req,
    _claude_user,
    _codex_ctx,
    _codex_meta,
    _codex_user,
    _items_payload,
    _preamble,
    _Roots,
    _Tok,
)
from tokenblame import harvesters
from tokenblame import items as tb_items

_B = ("uncached_input", "cache_write", "cache_read", "generated_output")
WIDE = ("2026-12-01", "2026-12-31")


def _quoted(inner: str) -> str:
    return "Please review this transcript\n```text\n" + inner + "\n```\n"


class _Case(_Roots):
    def report(self, **kw):
        return tb_items.build_items_report(_items_payload(), claude_root=self.claude_root,
                                           codex_root=self.codex_root, since_day=WIDE[0], until_day=WIDE[1], **kw)

    def claude_file(self, name: str, lines: list[str]) -> Path:
        return self.write(self.claude_root / "-w-x" / f"{name}.jsonl", lines)

    def codex_file(self, name: str, lines: list[str]) -> Path:
        return self.write(self.codex_root / "sessions" / "2026" / "12" / "20" / f"rollout-{name}.jsonl", lines)

    @staticmethod
    def by_item(rep) -> dict[int, int]:
        return {r["item"]: r["exact"]["generated_output"] for r in rep["items"]}


class B1QuotedPreamble(_Case):
    """A pasted / quoted preamble must not open a dispatch segment; an ambiguous one is unattributed."""

    def test_quote_claude(self):
        sid = "c0ffee00-0000-0000-0000-0000000000b1"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _quoted(_preamble(SID_B, CTX_B))),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertNotIn(316, self.by_item(rep))
        self.assertEqual(rep["totals"]["exact_attributed"]["generated_output"], 0)
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)  # round 2: was no_dispatch

    def test_quoted_codex(self):
        tok = _Tok()
        self.codex_file("q1", [
            _codex_meta("q1", "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _codex_user("2026-12-20T03:00:02Z", _quoted(_preamble(SID_B, CTX_B))),
            tok.line("2026-12-20T03:01:00Z", 100, 30, 19),
        ])
        rep = self.report()
        self.assertNotIn(316, self.by_item(rep))
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 19)  # round 2: was no_dispatch

    def test_redirect_quote_inside_own_task_keeps_own_dispatch(self):
        sid = "c0ffee00-0000-0000-0000-0000000000b2"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A) + "\n" + _quoted(_preamble(SID_B, CTX_B))),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 17})

    def test_unfenced_second_preamble_in_one_message_is_ambiguous(self):
        sid = "c0ffee00-0000-0000-0000-0000000000b3"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A) + "\n" + _preamble(SID_B, CTX_B)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)
        self.assertIn("preamble_ambiguous", rep["unattributed_reasons"])

    def test_later_preamble_for_another_session_is_ambiguous(self):
        sid = "c0ffee00-0000-0000-0000-0000000000b4"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _claude_user(sid, "2026-12-20T02:00:00Z", _preamble(SID_B, CTX_B)),   # not this worker's session
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {315: 5})
        self.assertEqual(rep["unattributed"]["preamble_ambiguous"]["generated_output"], 17)

    def test_same_session_follow_up_preamble_still_opens_a_segment(self):
        sid = "c0ffee00-0000-0000-0000-0000000000b5"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=5),
            _claude_user(sid, "2026-12-20T02:00:00Z", _preamble(SID_A, CTX_B)),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r2", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 5, 316: 17})

    def test_real_layout_with_templates_in_a_fenced_shell_block(self):
        text = _preamble(SID_A, CTX_A).replace("  hub orchestration ask", "```sh\n  hub orchestration ask")
        text = text.replace("=== TASK ===", "```\n=== TASK ===")
        self.assertIn("```sh", text)
        self.assertEqual(tb_items.preamble_binding(text), ("dispatch", f"hub_session_id:{SID_A}", CTX_A))
        sid = "c0ffee00-0000-0000-0000-0000000000b7"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", text),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        self.assertEqual(self.by_item(self.report()), {315: 17})

    def test_bare(self):
        sid = "c0ffee00-0000-0000-0000-0000000000b6"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", f"please check --dispatch-id {CTX_B}"),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["no_dispatch"]["generated_output"], 17)


@unittest.skipUnless(harvesters._zstd_backend() is not None and shutil.which("zstd"), "needs zstd")
class B2ZstTwins(_Case):
    def test_twins(self):
        tok = _Tok()
        p = self.codex_file("a", [
            _codex_meta("a", "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _codex_user("2026-12-20T03:00:02Z", _preamble(SID_A, CTX_A)),
            tok.line("2026-12-20T03:01:00Z", 100, 30, 19),
        ])
        subprocess.run(["zstd", "-q", str(p)], check=True)       # keeps rollout-a.jsonl next to rollout-a.jsonl.zst
        self.assertTrue(p.with_name(p.name + ".zst").is_file())
        recs, stats = harvesters.harvest_all(cache_db=self.home / "c.sqlite", codex_root=self.codex_root,
                                             use_default_roots=False)
        stock_out = sum(r.buckets.generated_output for r in recs if r.provider == "codex")
        self.assertEqual(stock_out, 19)
        rep = self.report()
        r315 = {r["item"]: r for r in rep["items"]}[315]["exact"]
        self.assertEqual(r315["generated_output"], 19)
        self.assertEqual(r315["requests"], 1)
        self.assertEqual(r315["sessions"], 1)
        self.assertEqual(rep["reconciliation"]["files"], 1)


class B3CrossBoundaryRevision(_Case):
    def _revised(self, second_ts: str) -> None:
        sid = "c0ffee00-0000-0000-0000-0000000000c1"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
            _claude_user(sid, "2026-12-20T02:00:00Z", _preamble(SID_A, CTX_B)),
            _claude_req(sid, second_ts, "r1", out=21),          # the same request, revised after the boundary
        ])

    def _check(self, rep) -> None:
        self.assertEqual(rep["totals"]["all"]["generated_output"], 21)            # stock parse keeps the last copy
        self.assertEqual(self.by_item(rep), {})                                    # ownership withheld
        self.assertEqual(rep["unattributed"]["revised_across_boundary"]["generated_output"], 21)
        self.assertEqual(rep["reconciliation"]["revised_files"], 1)
        self.assertEqual(rep["reconciliation"]["mismatched_files"], 0)
        visible = sum(r["exact"]["generated_output"] + ((r["heuristic"] or {}).get("generated_output") or 0)
                      for r in rep["items"])
        self.assertEqual(visible + rep["totals"]["unattributed"]["generated_output"], 21)

    def test_rekey(self):
        self._revised("2026-12-21T01:00:00Z")
        self._check(self.report())

    def test_samekey(self):
        self._revised("2026-12-20T02:01:00Z")
        self._check(self.report())

    def test_unrevised_requests_beside_a_revision_keep_their_owner(self):
        sid = "c0ffee00-0000-0000-0000-0000000000c2"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
            _claude_req(sid, "2026-12-20T01:02:00Z", "r2", out=100),
            _claude_user(sid, "2026-12-20T02:00:00Z", _preamble(SID_A, CTX_B)),
            _claude_req(sid, "2026-12-20T02:01:00Z", "r1", out=21),
            _claude_req(sid, "2026-12-20T02:02:00Z", "r3", out=300),
        ])
        rep = self.report()
        self.assertEqual(self.by_item(rep), {315: 100, 316: 300})
        self.assertEqual(rep["unattributed"]["revised_across_boundary"]["generated_output"], 21)


class B3Invariant(_Case):
    """Sum of every emitted row (items exact + heuristic + unattributed) == stock parse, per provider and bucket."""

    def test_emitted_rows_equal_stock_parse_per_provider_and_bucket(self):
        s1, s2, s3, s4 = (f"c0ffee00-0000-0000-0000-0000000000d{i}" for i in range(1, 5))
        self.claude_file(s1, [
            _claude_req(s1, "2026-12-20T00:59:00Z", "r0", out=7),
            _claude_user(s1, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(s1, "2026-12-20T01:01:00Z", "r1", out=100),
            _claude_user(s1, "2026-12-20T02:00:00Z", _preamble(SID_A, CTX_B)),
            _claude_req(s1, "2026-12-20T02:01:00Z", "r2", out=200),
            _claude_req(s1, "2026-12-21T02:02:00Z", "r1", inp=3, cw=4, cr=5, out=21),   # revision across a boundary
        ])
        self.write(self.claude_root / "-w-x" / s1 / "subagents" / "agent-x.jsonl", [
            _claude_req(s1, "2026-12-20T02:05:00Z", "s1", out=55)])
        self.claude_file(s2, [
            _claude_user(s2, "2026-12-20T01:00:00Z", _quoted(_preamble(SID_B, CTX_B))),
            _claude_req(s2, "2026-12-20T01:01:00Z", "q1", out=17)])
        self.claude_file(s3, [
            _claude_user(s3, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A) + "\n" + _preamble(SID_B, CTX_B)),
            _claude_req(s3, "2026-12-20T01:01:00Z", "a1", out=13)])
        self.claude_file(s4, [_claude_req(s4, "2026-12-19T01:01:00Z", "i1", out=3)])
        tok, tok2, tok3 = _Tok(), _Tok(), _Tok()
        self.codex_file("w1", [
            _codex_meta("w1", "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            tok.line("2026-12-20T03:00:30Z", 50, 0, 2),
            _codex_user("2026-12-20T03:00:40Z", _preamble(SID_B, CTX_B)),
            tok.line("2026-12-20T03:01:00Z", 10_000, 4_000, 500),
            _codex_user("2026-12-20T03:10:00Z", _preamble(SID_B, CTX_UNLINKED)),
            tok.line("2026-12-20T03:11:00Z", 1_000, 0, 11),
        ])
        self.codex_file("child", [
            _codex_meta("child", "2026-12-20T03:02:00Z",
                        source={"subagent": {"thread_spawn": {"parent_thread_id": "w1", "depth": 1}}}),
            _codex_ctx("2026-12-20T03:02:01Z"), tok2.line("2026-12-20T03:05:00Z", 2_000, 0, 33)])
        self.codex_file("plain", [
            _codex_meta("plain", "2026-12-20T05:00:00Z"), _codex_ctx("2026-12-20T05:00:01Z"),
            tok3.line("2026-12-20T05:01:00Z", 1_000, 0, 22)])

        rep = self.report()
        recs, _st = harvesters.harvest_all(cache_db=self.home / "c.sqlite", claude_root=self.claude_root,
                                           codex_root=self.codex_root, use_default_roots=False)
        stock = {p: dict.fromkeys(_B, 0) for p in ("claude", "codex")}
        for r in recs:
            if r.status != "MEASURED" or r.bucket_fidelity != "4_bucket" or not WIDE[0] <= r.day <= WIDE[1]:
                continue
            b = r.buckets
            for f, v in zip(_B, (b.uncached_input, b.cache_write, b.cached_read, b.generated_output)):
                stock[r.provider][f] += v
        self.assertGreater(stock["claude"]["generated_output"], 0)
        self.assertGreater(stock["codex"]["generated_output"], 0)
        bp = rep["totals"]["by_provider"]
        for prov in ("claude", "codex"):
            emitted = dict.fromkeys(_B, 0)
            for r in rep["items"]:
                for side in (r["exact"], r["heuristic"] or {}):
                    for f in _B:
                        emitted[f] += ((side.get("by_provider") or {}).get(prov) or {}).get(f, 0)
            for f in _B:
                emitted[f] += bp[prov]["unattributed"][f]
            self.assertEqual(emitted, stock[prov], prov)
            self.assertEqual({f: bp[prov]["all"][f] for f in _B}, stock[prov], prov)
        for f in _B:   # the unattributed reasons partition the unattributed total
            self.assertEqual(sum(v[f] for v in rep["unattributed"].values()), rep["totals"]["unattributed"][f])


class M1FollowUpAncestry(_Case):
    """Only the requested dispatch record's own `followUpOf` is follow-up ancestry."""

    def _run(self, mode: str):
        script = self.home / "fake_parent.py"
        script.write_text(
            "import json, sys\n"
            "mode, ctx = sys.argv[1], sys.argv[2]\n"
            "d = {'id': ctx, 'followUpOf': None, 'retryOfDispatchId': None, 'creatorDispatchId': None}\n"
            f"if mode == 'creator': d['creatorDispatchId'] = '{CTX_B}'\n"
            f"if mode == 'retry': d['retryOfDispatchId'] = '{CTX_B}'\n"
            f"if mode == 'follow': d['followUpOf'] = '{CTX_A}'\n"
            f"if mode == 'wrong_id': d.update(id='ctx_zzzzzzzzzzzz', followUpOf='{CTX_B}')\n"
            "out = {'ok': True, 'result': {'dispatch': d}}\n"
            f"if mode == 'nested': out['result']['worker'] = {{'followUpOf': '{CTX_B}'}}\n"
            "print(json.dumps(out))\n", encoding="utf-8")
        sid = "c0ffee00-0000-0000-0000-0000000000e1"
        self.claude_file(sid, [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_UNLINKED)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=17),
        ])
        resolver = tb_items.command_dispatch_parent([sys.executable, "-I", str(script), mode, "{dispatch}"])
        return self.report(dispatch_parent=resolver)

    def _assert_unlinked(self, rep) -> None:
        self.assertEqual(self.by_item(rep), {})
        self.assertEqual(rep["unattributed"]["dispatch_unlinked"]["generated_output"], 17)

    def test_creator(self):
        self._assert_unlinked(self._run("creator"))

    def test_retry(self):
        self._assert_unlinked(self._run("retry"))

    def test_nested(self):
        self._assert_unlinked(self._run("nested"))

    def test_wrong_record(self):
        self._assert_unlinked(self._run("wrong_id"))

    def test_follow(self):
        rep = self._run("follow")
        self.assertEqual(self.by_item(rep), {315: 17})
        r315 = rep["items"][0]["exact"]
        self.assertEqual(r315["method"], "follow_up_chain")
        self.assertEqual(rep["follow_up_paths"][CTX_UNLINKED],
                         {"via": "followUpOf", "chain": [CTX_UNLINKED, CTX_A], "items": [315]})


if __name__ == "__main__":
    unittest.main()
