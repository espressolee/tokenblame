"""#378: per-work-item token/cost attribution (`tokenblame items`) keyed by the worker dispatch preamble."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tokenblame import harvesters
from tokenblame import items as tb_items

SID_A = "11111111-2222-3333-4444-555555555555"
SID_B = "66666666-7777-8888-9999-000000000000"
SID_C = "c00rd000-0000-0000-0000-000000000000"
CTX_A = "ctx_aaaaaaaaaaaa"
CTX_B = "ctx_bbbbbbbbbbbb"
CTX_FOLLOW = "ctx_ffffffffffff"
CTX_UNLINKED = "ctx_cccccccccccc"


def _preamble(orca_sid: str, dispatch: str, task: str = "task_0123456789ab", from_sid: str | None = None) -> str:
    return (
        "You are working inside Hub, a multi-agent IDE. You are a dispatched worker.\n"
        f"Your task ID is: {task}\n"
        f"Your coordinator's Hub session ID is: hub_session_id:{SID_C}\n"
        f"Your Hub session ID is: hub_session_id:{orca_sid}\n"
        f"  hub orchestration ask --from hub_session_id:{SID_C} --question 'q' --task-id {task} --dispatch-id ctx_999999999999\n"
        f"  hub orchestration send --from hub_session_id:{from_sid or orca_sid} --type worker_done "
        f"--subject 'x' --body 'y' --task-id {task} --dispatch-id {dispatch} --outcome succeeded\n"
        "=== TASK ===\nDo the thing."
    )


def _claude_user(sid: str, ts: str, text: str, *, tool_result: bool = False) -> str:
    if tool_result:
        content = [{"type": "tool_result", "tool_use_id": "toolu_1", "content": text}]
    else:
        content = [{"type": "text", "text": text}]
    return json.dumps({"type": "user", "sessionId": sid, "timestamp": ts, "cwd": "/w/x",
                       "message": {"role": "user", "content": content}})


def _claude_req(sid: str, ts: str, req: str, *, inp=100, cw=1000, cr=5000, out=200, cwd="/w/x") -> str:
    return json.dumps({
        "type": "assistant", "sessionId": sid, "requestId": req, "timestamp": ts, "cwd": cwd,
        "uuid": f"u-{req}",
        "message": {"id": f"msg-{req}", "model": "claude-opus-4-6", "role": "assistant",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input_tokens": inp, "cache_creation_input_tokens": cw,
                              "cache_read_input_tokens": cr, "output_tokens": out}},
    })


def _codex_meta(tid: str, ts: str, cwd: str = "/w/c", source: object = "vscode") -> str:
    return json.dumps({"timestamp": ts, "type": "session_meta",
                       "payload": {"id": tid, "cwd": cwd, "source": source, "timestamp": ts}})


def _codex_ctx(ts: str, model: str = "gpt-5.5") -> str:
    return json.dumps({"timestamp": ts, "type": "turn_context", "payload": {"model": model, "cwd": "/w/c"}})


def _codex_user(ts: str, text: str) -> str:
    return json.dumps({"timestamp": ts, "type": "response_item",
                       "payload": {"type": "message", "role": "user",
                                   "content": [{"type": "input_text", "text": text}]}})


class _Tok:
    def __init__(self) -> None:
        self.total = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_output_tokens": 0}

    def line(self, ts: str, inp: int, cached: int, out: int) -> str:
        last = {"input_tokens": inp, "cached_input_tokens": cached, "output_tokens": out,
                "reasoning_output_tokens": 0, "total_tokens": inp + out}
        for k in ("input_tokens", "cached_input_tokens", "output_tokens"):
            self.total[k] += last[k]
        tot = dict(self.total, total_tokens=self.total["input_tokens"] + self.total["output_tokens"])
        return json.dumps({"timestamp": ts, "type": "event_msg",
                           "payload": {"type": "token_count",
                                       "info": {"total_token_usage": tot, "last_token_usage": last}}})


def _items_payload() -> dict:
    return {"result": {"items": [
        {"number": 315, "title": "Thesis run", "status": "in_progress",
         "links": [{"kind": "dispatch", "ref": CTX_A, "latest": CTX_FOLLOW, "agent": "claude"},
                   {"kind": "automation", "ref": "auto-1"}]},
        {"number": 316, "title": "Other item", "status": "done",
         "links": [{"kind": "dispatch", "ref": CTX_B, "latest": None, "agent": "codex"}]},
    ], "nextCursor": None}}


class _Roots(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.home = Path(td.name)
        self.claude_root = self.home / ".claude" / "projects"
        self.codex_root = self.home / ".codex"
        (self.claude_root / "-w-x").mkdir(parents=True)
        (self.codex_root / "sessions" / "2026" / "12" / "20").mkdir(parents=True)
        env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "Asia/Shanghai"})
        env.start()
        self.addCleanup(env.stop)

    def write(self, path: Path, lines: list[str]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path


class MaxLinesHook(_Roots):
    def test_claude_prefix_parse_equals_parse_of_truncated_file(self):
        sid = "c0ffee00-0000-0000-0000-000000000001"
        lines = [_claude_req(sid, "2026-12-20T01:00:00Z", "r1"),
                 _claude_user(sid, "2026-12-20T01:01:00Z", "hi"),
                 _claude_req(sid, "2026-12-20T01:02:00Z", "r2", out=999)]
        full = self.write(self.claude_root / "-w-x" / f"{sid}.jsonl", lines)
        cut = self.write(self.home / "cut" / f"{sid}.jsonl", lines[:2])
        a = harvesters.parse_claude_jsonl(full, max_lines=2)
        b = harvesters.parse_claude_jsonl(cut)
        self.assertEqual([r.buckets.to_dict() for r in a], [r.buckets.to_dict() for r in b])
        self.assertEqual(sum(r.request_count for r in a), 1)

    def test_codex_prefix_parse_equals_parse_of_truncated_file(self):
        tok = _Tok()
        lines = [_codex_meta("t1", "2026-12-20T01:00:00Z"), _codex_ctx("2026-12-20T01:00:01Z"),
                 tok.line("2026-12-20T01:01:00Z", 1000, 400, 50),
                 tok.line("2026-12-20T01:02:00Z", 3000, 1000, 70)]
        full = self.write(self.codex_root / "sessions" / "2026" / "12" / "20" / "rollout-t1.jsonl", lines)
        a = harvesters.parse_codex_rollout(full, max_lines=3)
        self.assertEqual(sum(r.request_count for r in a), 1)
        self.assertEqual(sum(r.buckets.generated_output for r in a), 50)


class PreambleDetection(unittest.TestCase):
    def test_worker_preamble_yields_its_dispatch(self):
        self.assertEqual(tb_items.preamble_dispatches(_preamble(SID_A, CTX_A)), [CTX_A])

    def test_mismatched_from_session_is_not_a_preamble(self):
        # A coordinator pasting another worker's command template is not that worker's own preamble.
        self.assertEqual(tb_items.preamble_dispatches(_preamble(SID_A, CTX_A, from_sid=SID_B)), [])

    def test_bare_dispatch_mention_is_not_a_preamble(self):
        self.assertEqual(tb_items.preamble_dispatches(f"please check --dispatch-id {CTX_A}"), [])


class ClaudeSegments(_Roots):
    def _worker(self) -> Path:
        sid = "c0ffee00-0000-0000-0000-00000000000a"
        return self.write(self.claude_root / "-w-x" / f"{sid}.jsonl", [
            _claude_req(sid, "2026-12-20T00:59:00Z", "r0", out=7),            # before any preamble
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=100),
            _claude_req(sid, "2026-12-20T01:02:00Z", "r2", out=200),
            # a coordinator-style tool_result quoting another preamble must not open a segment
            _claude_user(sid, "2026-12-20T01:03:00Z", _preamble(SID_B, CTX_B), tool_result=True),
            _claude_req(sid, "2026-12-20T01:04:00Z", "r3", out=300),
            _claude_user(sid, "2026-12-20T02:00:00Z", _preamble(SID_A, CTX_B)),  # follow-up dispatch, other item
            _claude_req(sid, "2026-12-20T02:01:00Z", "r4", out=4000),
        ])

    def test_requests_are_attributed_to_the_latest_preceding_preamble(self):
        self._worker()
        rep = tb_items.build_items_report(
            _items_payload(), claude_root=self.claude_root, codex_root=self.codex_root,
            since_day="2026-12-15", until_day="2026-12-21")
        by_item = {r["item"]: r for r in rep["items"]}
        self.assertEqual(by_item[315]["exact"]["generated_output"], 600)
        self.assertEqual(by_item[316]["exact"]["generated_output"], 4000)
        self.assertEqual(by_item[315]["exact"]["method"], "dispatch_preamble")
        self.assertEqual(rep["unattributed"]["pre_dispatch"]["generated_output"], 7)
        self.assertEqual(rep["totals"]["all"]["generated_output"], 4607)
        self.assertEqual(rep["reconciliation"]["mismatched_files"], 0)
        # API-equivalent USD is the rate-card price of exactly these buckets
        exp_315 = (300 * 5.0 + 3000 * 6.25 + 15000 * 0.5 + 600 * 25.0) / 1e6
        self.assertAlmostEqual(by_item[315]["exact"]["api_equiv_usd"], exp_315, places=6)

    def test_window_filters_by_request_day(self):
        self._worker()
        rep = tb_items.build_items_report(
            _items_payload(), claude_root=self.claude_root, codex_root=self.codex_root,
            since_day="2026-12-21", until_day="2026-12-21")
        self.assertEqual(rep["items"], [])
        self.assertEqual(rep["totals"]["all"]["generated_output"], 0)

    def test_claude_subagent_inherits_single_dispatch_parent_exactly(self):
        psid = "c0ffee00-0000-0000-0000-00000000000b"
        self.write(self.claude_root / "-w-x" / f"{psid}.jsonl", [
            _claude_user(psid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(psid, "2026-12-20T01:01:00Z", "p1", out=10),
        ])
        self.write(self.claude_root / "-w-x" / psid / "subagents" / "agent-x.jsonl", [
            _claude_req(psid, "2026-12-20T01:05:00Z", "s1", out=55),
        ])
        rep = tb_items.build_items_report(
            _items_payload(), claude_root=self.claude_root, codex_root=self.codex_root,
            since_day="2026-12-15", until_day="2026-12-21")
        r315 = {r["item"]: r for r in rep["items"]}[315]
        self.assertEqual(r315["exact"]["generated_output"], 65)
        self.assertIn("parent_link", r315["exact"]["methods"])


class CodexSegmentsAndBuckets(_Roots):
    def test_codex_worker_child_unlinked_and_control_plane(self):
        day = self.codex_root / "sessions" / "2026" / "12" / "20"
        tok = _Tok()
        self.write(day / "rollout-w1.jsonl", [
            _codex_meta("w1", "2026-12-20T03:00:00Z"), _codex_ctx("2026-12-20T03:00:01Z"),
            _codex_user("2026-12-20T03:00:02Z", _preamble(SID_B, CTX_B)),
            tok.line("2026-12-20T03:01:00Z", 10_000, 4_000, 500),
        ])
        tok2 = _Tok()
        self.write(day / "rollout-child.jsonl", [
            _codex_meta("child", "2026-12-20T03:02:00Z",
                        source={"subagent": {"thread_spawn": {"parent_thread_id": "w1", "depth": 1}}}),
            _codex_ctx("2026-12-20T03:02:01Z"),
            tok2.line("2026-12-20T03:03:00Z", 2_000, 0, 33),
        ])
        tok3 = _Tok()
        self.write(day / "rollout-u.jsonl", [
            _codex_meta("u", "2026-12-20T04:00:00Z"), _codex_ctx("2026-12-20T04:00:01Z"),
            _codex_user("2026-12-20T04:00:02Z", _preamble(SID_B, CTX_UNLINKED)),
            tok3.line("2026-12-20T04:01:00Z", 1_000, 0, 11),
        ])
        tok4 = _Tok()
        bot_home = self.home / "hub" / "bots" / "coord"
        env = mock.patch.dict(os.environ, {"TOKENBLAME_CONTROL_PLANE_PATHS": str(self.home / "hub" / "bots" / "*")})
        env.start()
        self.addCleanup(env.stop)
        self.write(day / "rollout-bot.jsonl", [
            _codex_meta("bot", "2026-12-20T05:00:00Z", cwd=str(bot_home)),
            _codex_ctx("2026-12-20T05:00:01Z"),
            _codex_user("2026-12-20T05:00:02Z", f"dispatching --dispatch-id {CTX_A}"),
            tok4.line("2026-12-20T05:01:00Z", 1_000, 0, 22),
        ])
        rep = tb_items.build_items_report(
            _items_payload(), claude_root=self.claude_root, codex_root=self.codex_root,
            since_day="2026-12-15", until_day="2026-12-21")
        r316 = {r["item"]: r for r in rep["items"]}[316]
        self.assertEqual(r316["exact"]["generated_output"], 533)
        self.assertEqual(r316["exact"]["by_provider"]["codex"]["generated_output"], 533)
        self.assertEqual(rep["unattributed"]["dispatch_unlinked"]["generated_output"], 11)
        self.assertEqual(rep["unattributed"]["control_plane"]["generated_output"], 22)
        self.assertEqual(rep["totals"]["all"]["generated_output"], 566)
        self.assertNotIn(315, {r["item"] for r in rep["items"]})  # bot's mention of CTX_A is not attribution
        u = rep["totals"]["unattributed"]
        self.assertAlmostEqual(rep["totals"]["unattributed_share_output"], u["generated_output"] / 566, places=6)

    def test_unlinked_dispatch_resolves_through_orca_follow_up_chain(self):
        day = self.codex_root / "sessions" / "2026" / "12" / "20"
        tok = _Tok()
        self.write(day / "rollout-u.jsonl", [
            _codex_meta("u", "2026-12-20T04:00:00Z"), _codex_ctx("2026-12-20T04:00:01Z"),
            _codex_user("2026-12-20T04:00:02Z", _preamble(SID_B, CTX_UNLINKED)),
            tok.line("2026-12-20T04:01:00Z", 1_000, 0, 11),
        ])
        chain = {CTX_UNLINKED: "ctx_dddddddddddd", "ctx_dddddddddddd": CTX_B}
        calls: list[str] = []

        def parent_of(ctx: str):
            calls.append(ctx)
            return chain.get(ctx)

        rep = tb_items.build_items_report(
            _items_payload(), claude_root=self.claude_root, codex_root=self.codex_root,
            since_day="2026-12-15", until_day="2026-12-21", dispatch_parent=parent_of)
        r316 = {r["item"]: r for r in rep["items"]}[316]
        self.assertEqual(r316["exact"]["generated_output"], 11)
        self.assertEqual(r316["exact"]["method"], "follow_up_chain")
        self.assertEqual(rep["unattributed"]["dispatch_unlinked"]["generated_output"], 0)
        self.assertEqual(calls, [CTX_UNLINKED, "ctx_dddddddddddd"])  # memoised walk, stops at a linked id

    def test_follow_up_latest_dispatch_maps_to_item(self):
        d2i, meta = tb_items.dispatch_item_map(_items_payload())
        self.assertEqual(d2i[CTX_FOLLOW], [315])
        self.assertEqual(d2i[CTX_A], [315])
        self.assertEqual(meta[316]["title"], "Other item")


class ItemsCli(_Roots):
    def test_cli_prints_items_and_unattributed_share(self):
        sid = "c0ffee00-0000-0000-0000-00000000000c"
        self.write(self.claude_root / "-w-x" / f"{sid}.jsonl", [
            _claude_user(sid, "2026-12-20T01:00:00Z", _preamble(SID_A, CTX_A)),
            _claude_req(sid, "2026-12-20T01:01:00Z", "r1", out=100),
        ])
        ij = self.home / "items.json"
        ij.write_text(json.dumps(_items_payload()), encoding="utf-8")
        from tokenblame.cli import main
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["items", "--items-json", str(ij), "--claude-root", str(self.claude_root),
                       "--codex-root", str(self.codex_root), "--as-of", "2026-12-21T12:00:00+08:00",
                       "--days", "7"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("#315", out)
        self.assertIn("unattributed", out.lower())
        self.assertIn("API-equivalent", out)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = main(["items", "--items-json", str(ij), "--claude-root", str(self.claude_root),
                       "--codex-root", str(self.codex_root), "--as-of", "2026-12-21T12:00:00+08:00", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["schema"], "tokenblame-items/1.0")
        self.assertEqual(data["window"]["since_day"], "2026-12-15")

    def test_items_and_parent_commands_page_with_cursor(self):
        import sys

        p1 = {"result": {"items": [_items_payload()["result"]["items"][0]], "nextCursor": "c2"}}
        p2 = {"result": {"items": [_items_payload()["result"]["items"][1]], "nextCursor": None}}
        script = self.home / "fake_items.py"
        script.write_text(
            "import json, sys\n"
            f"P1, P2 = {json.dumps(json.dumps(p1))}, {json.dumps(json.dumps(p2))}\n"
            "if sys.argv[1] == 'parent':\n"
            "    print(json.dumps({'result': {'dispatch': {'id': sys.argv[2], 'followUpOf': 'ctx_bbbbbbbbbbbb' "
            "if sys.argv[2] == 'ctx_cccccccccccc' else None}}}))\n"
            "else:\n"
            "    print(P2 if '--cursor' in sys.argv else P1)\n", encoding="utf-8")
        day = self.codex_root / "sessions" / "2026" / "12" / "20"
        tok = _Tok()
        self.write(day / "rollout-u.jsonl", [
            _codex_meta("u", "2026-12-20T04:00:00Z"), _codex_ctx("2026-12-20T04:00:01Z"),
            _codex_user("2026-12-20T04:00:02Z", _preamble(SID_B, CTX_UNLINKED)),
            tok.line("2026-12-20T04:01:00Z", 1_000, 0, 11),
        ])
        from tokenblame.cli import main
        buf = io.StringIO()
        env = {"TOKENBLAME_ITEMS_COMMAND": f"{sys.executable} -I {script} list",
               "TOKENBLAME_DISPATCH_PARENT_COMMAND": f"{sys.executable} -I {script} parent {{dispatch}}"}
        with mock.patch.dict(os.environ, env), redirect_stdout(buf):
            rc = main(["items", "--claude-root", str(self.claude_root), "--codex-root", str(self.codex_root),
                       "--as-of", "2026-12-21T12:00:00+08:00", "--json"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual({r["item"]: r["exact"]["generated_output"] for r in data["items"]}, {316: 11})
        self.assertEqual(data["items"][0]["exact"]["method"], "follow_up_chain")
        self.assertTrue(data["dispatch_chain_resolver"])

    def test_no_item_source_is_an_error(self):
        from tokenblame.cli import main
        err = io.StringIO()
        with mock.patch.dict(os.environ, {"TOKENBLAME_ITEMS_COMMAND": ""}), redirect_stdout(io.StringIO()), \
                mock.patch("sys.stderr", err):
            rc = main(["items", "--claude-root", str(self.claude_root), "--codex-root", str(self.codex_root)])
        self.assertEqual(rc, 2)
        self.assertIn("TOKENBLAME_ITEMS_COMMAND", err.getvalue())


if __name__ == "__main__":
    unittest.main()
