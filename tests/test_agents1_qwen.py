"""Unit 1 (Qwen Code): failing-first tests for Qwen Code harvesting and unrecorded cache_write reporting. Made-up logs."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_tb1_incremental import World, _iso
from tokenblame import cli, harvesters, log_format

T0 = "2026-12-10T01:00:00Z"
T1 = "2026-12-10T01:01:00Z"
T2 = "2026-12-10T01:02:00Z"


def _ledger_line(sid: str, model: str, inp: int, cached: int, outp: int, thoughts: int = 0, *,
                 total: int | None = None, auth_type: str = "qwen-oauth", source: str = "main",
                 ts: str = T1, rid: str | None = None) -> str:
    d: dict = {
        "sessionId": sid, "model": model, "timestamp": ts,
        "inputTokens": inp, "cachedTokens": cached, "outputTokens": outp, "thoughtsTokens": thoughts,
        "authType": auth_type, "source": source,
    }
    if total is not None:
        d["totalTokens"] = total
    if rid is not None:
        d["id"] = rid
    return json.dumps(d) + "\n"


def _chat_line(sid: str, uuid: str, *, model: str | None = "qwen3-coder", prompt: int = 500, cached: int = 100,
               cand: int = 60, thoughts: int = 20, total: int | None = 580, cwd: str = "/work/my_app",
               branch: str = "main", ts: str = T1, forked_from: dict | None = None,
               is_sidechain: bool = False, agent_id: str | None = None) -> str:
    um: dict = {
        "promptTokenCount": prompt,
        "cachedContentTokenCount": cached,
        "candidatesTokenCount": cand,
        "thoughtsTokenCount": thoughts,
    }
    if total is not None:
        um["totalTokenCount"] = total
    d: dict = {
        "type": "assistant", "sessionId": sid, "uuid": uuid, "timestamp": ts,
        "cwd": cwd, "gitBranch": branch, "usageMetadata": um,
    }
    if model is not None:
        d["model"] = model
    if forked_from is not None:
        d["forkedFrom"] = forked_from
    if is_sidechain:
        d["isSidechain"] = True
    if agent_id is not None:
        d["agentId"] = agent_id
    return json.dumps(d) + "\n"


class TestQwenHarvester(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name).resolve() / "qwen"
        self.cache = Path(self.td.name).resolve() / "cache.sqlite"
        self.env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_monthly_ledger_is_source_and_gets_cwd_and_branch_from_chat(self):
        # Ledger has main + subagent lines for q-s1
        self._write("usage/token-usage-2026-12.jsonl", (
            _ledger_line("q-s1", "qwen3-coder", 1000, 400, 120, 30, total=1120, auth_type="qwen-oauth", source="main", ts=T1)
            + _ledger_line("q-s1", "qwen3-coder", 500, 100, 80, 20, total=580, auth_type="qwen-oauth", source="reviewer", ts=T2)
        ))
        # Chat, subagent, telemetry sidecar, ledger sidecar, runtime sidecar, and usage_record.jsonl must NOT double-count!
        self._write("projects/-work-my-app/chats/q-s1.jsonl",
                    _chat_line("q-s1", "u1", prompt=1000, cached=400, cand=90, thoughts=30, total=1120,
                               cwd="/work/my_app", branch="feat/demo"))
        self._write("projects/-work-my-app/subagents/q-s1/agent-1.jsonl",
                    _chat_line("q-s1", "u2", model=None, prompt=500, cached=100, cand=60, thoughts=20, total=580,
                               is_sidechain=True, agent_id="agent-1"))
        self._write("projects/-work-my-app/chats/q-s1.telemetry.json",
                    json.dumps({"type": "system", "subtype": "ui_telemetry", "sessionId": "q-s1",
                                "systemPayload": {"uiEvent": {"input_token_count": 9999}}}) + "\n")
        self._write("projects/-work-my-app/chats/q-s1.ledger.jsonl",
                    _chat_line("q-side", "u-side", prompt=9999, cached=0, cand=999, thoughts=0, total=10998))
        self._write("projects/-work-my-app/chats/q-s1.runtime.json", json.dumps({"sessionId": "q-s1"}))
        self._write("usage_record.jsonl", json.dumps({"sessionId": "q-s1", "inputTokens": 9999, "outputTokens": 999}) + "\n")

        recs, stats = harvesters.harvest_all(self.cache, use_default_roots=False, qwen_root=self.root)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r.provider, r.session_id, r.model, r.request_count), ("qwen", "q-s1", "qwen3-coder", 2))
        self.assertEqual((r.cwd, r.git_branch), ("/work/my_app", "feat/demo"))
        self.assertEqual((r.buckets.uncached_input, r.buckets.cache_write, r.buckets.cached_read,
                          r.buckets.visible_output, r.buckets.reasoning_output, r.buckets.generated_output),
                         (1000, 0, 500, 150, 50, 200))
        self.assertEqual(stats["qwen_sessions"], 1)

    def test_auth_type_controls_whether_reasoning_is_part_of_output(self):
        # Without totalTokens: rely on authType directly.
        self._write("usage/token-usage-2026-12.jsonl", (
            _ledger_line("q-oai", "demo-oai", 200, 50, 100, 30, auth_type="openai")
            + _ledger_line("q-oair", "demo-oair", 200, 50, 100, 30, auth_type="openai-responses")
            + _ledger_line("q-qoa", "demo-qoa", 200, 50, 100, 30, auth_type="qwen-oauth")
            + _ledger_line("q-qsub", "demo-qsub", 200, 50, 100, 30, auth_type="qwen-subscription")
            + _ledger_line("q-gem", "demo-gem", 200, 50, 100, 30, auth_type="gemini")
            + _ledger_line("q-vtx", "demo-vtx", 200, 50, 100, 30, auth_type="vertex-ai")
            # With totalTokens proving reasoning is extra even if authType is omitted
            + _ledger_line("q-tot", "demo-tot", 200, 50, 100, 30, total=330, auth_type="")
        ))
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, qwen_root=self.root)
        by_sid = {r.session_id: r for r in recs}
        for sid in ("q-oai", "q-oair", "q-qoa", "q-qsub"):
            b = by_sid[sid].buckets
            self.assertEqual((b.visible_output, b.reasoning_output, b.generated_output), (70, 30, 100), sid)
        for sid in ("q-gem", "q-vtx", "q-tot"):
            b = by_sid[sid].buckets
            self.assertEqual((b.visible_output, b.reasoning_output, b.generated_output), (100, 30, 130), sid)

    def test_fallback_to_chat_archive_subagents_and_glued_json(self):
        # Glued JSON objects on one line (`}{`) + older inline ui_telemetry that must be ignored.
        glued = (
            _chat_line("q-chat", "u1", model="qwen3-coder", prompt=500, cached=100, cand=60, thoughts=20, total=580, ts=T1).rstrip("\n")
            + _chat_line("q-chat", "u2", model="qwen3-coder", prompt=300, cached=50, cand=40, thoughts=10, total=340, ts=T2)
            + json.dumps({"type": "system", "subtype": "ui_telemetry", "sessionId": "q-chat", "timestamp": T2,
                          "systemPayload": {"uiEvent": {"input_token_count": 9999, "output_token_count": 999}}}) + "\n"
        )
        self._write("projects/-work-proj/chats/q-chat.jsonl", glued)
        # Subagent file has NO model field on assistant record; model comes from agent-a1.meta.json.
        self._write("projects/-work-proj/subagents/q-chat/agent-a1.meta.json", json.dumps({"model": "qwen3-fast"}))
        self._write("projects/-work-proj/subagents/q-chat/agent-a1.jsonl",
                    _chat_line("q-chat", "u-sub", model=None, prompt=400, cached=100, cand=50, thoughts=0, total=450,
                               is_sidechain=True, agent_id="a1", ts=T2))
        # Archived chat file
        self._write("projects/-work-proj/chats/archive/q-arch.jsonl",
                    _chat_line("q-arch", "u-arch", model="qwen3-coder", prompt=200, cached=0, cand=30, thoughts=0, total=230, ts=T1))

        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, qwen_root=self.root)
        by_key = {(r.session_id, r.model, r.is_sidechain): r for r in recs}
        self.assertIn(("q-chat", "qwen3-coder", False), by_key)
        main = by_key[("q-chat", "qwen3-coder", False)]
        # u1: total-prompt=80 (cand 60 + thoughts 20 => vis 60, reas 20); u2: total-prompt=40 (cand 40 incl 10 => vis 30, reas 10)
        self.assertEqual((main.request_count, main.buckets.uncached_input, main.buckets.cached_read,
                          main.buckets.visible_output, main.buckets.reasoning_output), (2, 650, 150, 90, 30))
        sub = [r for r in recs if r.is_sidechain][0]
        self.assertEqual((sub.model, sub.parent_session_id, sub.buckets.uncached_input, sub.buckets.visible_output),
                         ("qwen3-fast", "q-chat", 300, 50))
        self.assertIn(("q-arch", "qwen3-coder", False), by_key)

    def test_forked_chat_records_count_once(self):
        # Case A: original chat + branch chat
        self._write("projects/p/chats/q-orig.jsonl",
                    _chat_line("q-orig", "u1", prompt=600, cached=100, cand=50, thoughts=0, total=650, ts=T1))
        self._write("projects/p/chats/q-branch.jsonl", (
            _chat_line("q-branch", "u1", prompt=600, cached=100, cand=50, thoughts=0, total=650, ts=T1,
                       forked_from={"sessionId": "q-orig", "messageUuid": "u1"})
            + _chat_line("q-branch", "u2", prompt=300, cached=0, cand=25, thoughts=0, total=325, ts=T2)
        ))
        # Case B: original is in ledger, branch is chat-only
        self._write("usage/token-usage-2026-12.jsonl",
                    _ledger_line("q-led", "qwen3-coder", 700, 200, 80, 0, total=780, ts=T1))
        self._write("projects/p/chats/q-led-branch.jsonl",
                    _chat_line("q-led-branch", "u-led", prompt=700, cached=200, cand=80, thoughts=0, total=780, ts=T1,
                               forked_from={"sessionId": "q-led", "messageUuid": "u-led"}))
        # Case C: original deleted, two branches copy u-del -> counts once!
        for bid in ("q-del-b1", "q-del-b2"):
            self._write(f"projects/p/chats/{bid}.jsonl",
                        _chat_line(bid, "u-del", prompt=400, cached=0, cand=40, thoughts=0, total=440, ts=T1,
                                   forked_from={"sessionId": "q-deleted", "messageUuid": "u-del"}))

        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, qwen_root=self.root)
        # Expected uncached_input: q-orig(500) + q-branch new(300) + q-led(500) + u-del once(400) = 1700
        self.assertEqual(sum(r.buckets.uncached_input for r in recs), 1700)
        self.assertEqual(sum(r.buckets.generated_output for r in recs), 50 + 25 + 80 + 40)

    def test_qwen_home_and_runtime_dir_move_folder(self):
        w = World(self)
        alt_home = w.home / "custom-qwen"
        p = alt_home / "usage" / "token-usage-2026-12.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text(_ledger_line("q-env", "qwen3-coder", 300, 50, 40, 0, total=340), encoding="utf-8")
        with mock.patch.dict(os.environ, {"QWEN_HOME": str(alt_home)}):
            recs, _ = harvesters.harvest_all(w.home / "c1.sqlite", use_default_roots=True)
        self.assertEqual([r.session_id for r in recs if r.provider == "qwen"], ["q-env"])

        rt_dir = w.home / "qwen-runtime"
        rp = rt_dir / "projects" / "p" / "chats" / "q-rt.jsonl"
        rp.parent.mkdir(parents=True)
        rp.write_text(_chat_line("q-rt", "u-rt", prompt=250, cached=50, cand=30, thoughts=0, total=280,
                                 cwd=str(w.repos[0])), encoding="utf-8")
        with mock.patch.dict(os.environ, {"QWEN_HOME": str(alt_home), "QWEN_RUNTIME_DIR": str(rt_dir)}):
            recs, _ = harvesters.harvest_all(w.home / "c2.sqlite", use_default_roots=True)
        self.assertEqual(sorted(r.session_id for r in recs if r.provider == "qwen"), ["q-env", "q-rt"])

    def test_same_uuid_across_qwen_home_and_runtime_dir_counts_once(self):
        w = World(self)
        alt_home = w.home / "qwen-home"
        rt_dir = w.home / "qwen-rt"
        dup = _chat_line("q-dup", "u-same-1", prompt=600, cached=100, cand=80, thoughts=0, total=680,
                         cwd=str(w.repos[0]), ts=T1)
        extra = _chat_line("q-dup", "u-rt-only", prompt=300, cached=0, cand=40, thoughts=0, total=340,
                           cwd=str(w.repos[0]), ts=T2)
        p1 = alt_home / "projects" / "p" / "chats" / "q-dup.jsonl"
        p1.parent.mkdir(parents=True)
        p1.write_text(dup, encoding="utf-8")
        p2 = rt_dir / "projects" / "p" / "chats" / "q-dup.jsonl"
        p2.parent.mkdir(parents=True)
        p2.write_text(dup + extra, encoding="utf-8")
        with mock.patch.dict(os.environ, {"QWEN_HOME": str(alt_home), "QWEN_RUNTIME_DIR": str(rt_dir)}):
            recs, _ = harvesters.harvest_all(w.home / "c-dup.sqlite", use_default_roots=True)
        qwen = [r for r in recs if r.provider == "qwen"]
        self.assertEqual(len(qwen), 1)
        self.assertEqual((qwen[0].request_count, qwen[0].buckets.uncached_input, qwen[0].buckets.cached_read,
                          qwen[0].buckets.generated_output), (2, 800, 100, 120))

    def test_row_identity_empty_uuid_and_same_uuid_different_calls(self):
        # 1) Empty uuid: identical (time, model, counts) across two roots counts once; different model/time/counts stay distinct.
        w = World(self)
        alt_home = w.home / "q-id-home"
        rt_dir = w.home / "q-id-rt"
        empty_dup = _chat_line("q-empty", "", model="qwen3-coder", prompt=500, cached=100, cand=60, thoughts=0, total=560,
                               cwd=str(w.repos[0]), ts=T1)
        empty_diff_ts = _chat_line("q-empty", "", model="qwen3-coder", prompt=500, cached=100, cand=60, thoughts=0, total=560,
                                   cwd=str(w.repos[0]), ts=T2)
        empty_diff_model = _chat_line("q-empty", "", model="qwen3-fast", prompt=500, cached=100, cand=60, thoughts=0, total=560,
                                      cwd=str(w.repos[0]), ts=T1)
        # 2) Same non-empty uuid with different time or different counts -> distinct calls.
        same_uid_1 = _chat_line("q-same-uid", "u-reuse", model="qwen3-coder", prompt=400, cached=0, cand=50, thoughts=0,
                                total=450, cwd=str(w.repos[0]), ts=T1)
        same_uid_diff_ts = _chat_line("q-same-uid", "u-reuse", model="qwen3-coder", prompt=400, cached=0, cand=50, thoughts=0,
                                      total=450, cwd=str(w.repos[0]), ts=T2)
        same_uid_diff_cnt = _chat_line("q-same-uid", "u-reuse", model="qwen3-coder", prompt=700, cached=0, cand=90, thoughts=0,
                                       total=790, cwd=str(w.repos[0]), ts=T1)
        for root_dir, sid, body in (
            (alt_home, "q-empty", empty_dup + empty_diff_ts),
            (rt_dir, "q-empty", empty_dup + empty_diff_model),
            (alt_home, "q-same-uid", same_uid_1 + same_uid_diff_ts + same_uid_diff_cnt),
        ):
            p = root_dir / "projects" / "p" / "chats" / f"{sid}.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, encoding="utf-8")
        with mock.patch.dict(os.environ, {"QWEN_HOME": str(alt_home), "QWEN_RUNTIME_DIR": str(rt_dir)}):
            recs, _ = harvesters.harvest_all(w.home / "c-id.sqlite", use_default_roots=True)
        empty_recs = [r for r in recs if r.provider == "qwen" and r.session_id == "q-empty"]
        self.assertEqual(sum(r.request_count for r in empty_recs), 3)
        self.assertEqual(sum(r.buckets.uncached_input for r in empty_recs), 1200)
        same_recs = [r for r in recs if r.provider == "qwen" and r.session_id == "q-same-uid"]
        self.assertEqual(len(same_recs), 1)
        self.assertEqual((same_recs[0].request_count, same_recs[0].buckets.uncached_input,
                          same_recs[0].buckets.generated_output), (3, 1500, 190))

    def test_cache_writes_unrecorded_reported_in_ir_cli_and_html(self):
        w = World(self)
        qdir = w.home / ".qwen"
        lp = qdir / "usage" / "token-usage-2026-12.jsonl"
        lp.parent.mkdir(parents=True)
        lp.write_text(_ledger_line("q-rep", "qwen3-coder", 800, 200, 90, 10, total=890, ts=_iso(w.now)), encoding="utf-8")
        cp = qdir / "projects" / "p" / "chats" / "q-rep.jsonl"
        cp.parent.mkdir(parents=True)
        cp.write_text(_chat_line("q-rep", "u1", cwd=str(w.repos[0]), ts=_iso(w.now)), encoding="utf-8")

        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
        ir = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        sh = json.loads((w.out / "shareable-ir.json").read_text(encoding="utf-8"))
        html = (w.out / "observatory.html").read_text(encoding="utf-8")
        sh_html = (w.out / "shareable-observatory.html").read_text(encoding="utf-8")

        # Session dict explicitly flags unrecorded cache_write
        sess = [s for fd in ir["feed"] for s in fd["session_list"] if s["provider"] == "qwen"][0]
        self.assertEqual(sess.get("unrecorded_buckets"), ["cache_write"])
        self.assertTrue(sess["buckets"].get("cache_write_unrecorded"))
        # Totals, CLI stdout, and both HTML pages say cache writes are not recorded (not measured 0)
        for doc in (ir, sh):
            unrec = doc["totals"].get("unrecorded_buckets") or []
            self.assertEqual([(u["agent"], u["bucket"], u["sessions"]) for u in unrec], [("qwen", "cache_write", 1)])
        for text in (said.getvalue(), html, sh_html):
            self.assertIn("qwen", text.lower())
            self.assertIn("cache_write", text)
            self.assertIn("not recorded", text.lower())
        self.assertIn('data-provider="qwen"', html)
        self.assertEqual([m["provider"] for m in sh["models"]], ["qwen"])

    def test_missing_and_unknown_format(self):
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, qwen_root=self.root / "missing")
        self.assertEqual(recs, [])
        # Malformed ledger token field + unknown chat record type with tokens
        self._write("usage/token-usage-2026-12.jsonl", json.dumps({
            "sessionId": "q-bad", "model": "qwen3-coder", "timestamp": T1,
            "inputTokens": "500", "cachedTokens": 0, "outputTokens": 50,
        }) + "\n")
        self._write("projects/p/chats/q-odd.jsonl", json.dumps({
            "type": "usage_v2", "sessionId": "q-odd", "timestamp": T1,
            "tokenUsage": {"inputTokens": 100, "outputTokens": 20},
        }) + "\n")
        recs, _ = harvesters.harvest_all(self.cache, use_default_roots=False, qwen_root=self.root)
        warns = log_format.format_warnings(recs)
        self.assertEqual(
            [(w["agent"], w["field"], w["problem"], w["sessions_not_measured"]) for w in warns],
            [("qwen", "inputTokens", "not a number", 1), ("qwen", "usage_v2", "unknown record type", 1)],
        )
        self.assertTrue(all(r.status == log_format.NOT_READ for r in recs))


if __name__ == "__main__":
    unittest.main()
