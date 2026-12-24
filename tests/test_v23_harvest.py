"""v2.3 parser changes: result-file candidates, Claude thinking fallback / TTL gaps / compaction,
loop counters, and the Antigravity CLI store with per-step-day splitting.

Every transcript here is SYNTHETIC: built inline with generic paths under /home/dev.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from tokenblame import harvesters
from tokenblame.harvesters import (
    _build_forensics,
    _cache_dict_to_record,
    _record_to_cache_dict,
    deliverable_target,
    harvest_all,
    parse_antigravity_transcript,
    parse_claude_jsonl,
    parse_codex_rollout,
    report_path_claims,
)
from tokenblame.schema import SessionRecord

R = "/home/dev/work/deliverables-20261209"
CWD = "/home/dev/work/demo"
T0 = dt.datetime(2026, 12, 1, 1, 0, 0, tzinfo=dt.timezone.utc)


def _iso(sec: float) -> str:
    return (T0 + dt.timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _asst(req, sec, blocks, out=10, think_tok=0, cw=0, cw5=0, cw1h=0, inp=10, cr=0, uuid=None, cwd=CWD):
    return {"type": "assistant", "requestId": req, "uuid": uuid or f"{req}-{len(blocks)}", "timestamp": _iso(sec),
            "sessionId": "sess-v23", "cwd": cwd, "isSidechain": False,
            "message": {"model": "claude-opus-5-5", "id": "msg-" + req, "content": blocks,
                        "usage": {"input_tokens": inp, "cache_creation_input_tokens": cw,
                                  "cache_read_input_tokens": cr, "output_tokens": out,
                                  "output_tokens_details": {"thinking_tokens": think_tok},
                                  "cache_creation": {"ephemeral_5m_input_tokens": cw5,
                                                     "ephemeral_1h_input_tokens": cw1h}}}}


def _use(tid, name, inp):
    return {"type": "tool_use", "id": tid, "name": name, "input": inp}


def _result(tid, sec, is_error=False):
    return {"type": "user", "timestamp": _iso(sec), "sessionId": "sess-v23",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                     "is_error": is_error, "content": "ok"}]}}


def _write_lines(td: str, lines: list[dict], name: str = "sess-v23.jsonl") -> Path:
    p = Path(td) / name
    p.write_text("".join(json.dumps(x) + "\n" for x in lines))
    return p


def _candidate_paths(recs: list[SessionRecord]) -> list[str]:
    return [c["path"] for r in recs for c in r.result_candidates]


class TestDeliverableTarget(unittest.TestCase):
    def test_listed_deliverable_names_pass(self):
        for p in (f"{R}/1/REPORT.md", f"{R}/2/GATE_REPORT.md", f"{R}/3/READOUT_main.json",
                  f"{R}/4/AUTOPSY.md", f"{R}/5/REVIEW_peer.md"):
            self.assertEqual(deliverable_target(p), p, p)

    def test_other_names_and_shapes_are_rejected(self):
        for p in (f"{R}/1/README.md", f"{R}/1/spec_x.md", f"{R}/1/REPORT_94_2.md", f"{R}/1/notes.json",
                  "~/work/REPORT.md", "", None, 7):
            self.assertIsNone(deliverable_target(p), p)

    def test_relative_path_resolves_against_absolute_cwd_and_is_normalized(self):
        self.assertEqual(deliverable_target("stage/REPORT.md", cwd=f"{R}/9"), f"{R}/9/stage/REPORT.md")
        self.assertEqual(deliverable_target(f"{R}/9/x/../REPORT.md"), f"{R}/9/REPORT.md")
        self.assertIsNone(deliverable_target("REPORT.md"))
        self.assertIsNone(deliverable_target("REPORT.md", cwd="relative/dir"))


class TestReportPathClaims(unittest.TestCase):
    def test_claim_records_command_words_and_simple_options_only(self):
        cmd = (f"mytool send --from me --type done --subject s --body 'long free text here' "
               f"--report-path '{R}/7/REPORT.md' && echo ok")
        claims = report_path_claims(cmd)
        self.assertEqual(len(claims), 1)
        c = claims[0]
        self.assertEqual(c["path"], f"{R}/7/REPORT.md")
        self.assertEqual(c["words"], ["mytool", "send"])
        self.assertEqual(c["opts"].get("--type"), "done")
        self.assertNotIn("--body", c["opts"])  # free text is never stored

    def test_equals_form_and_full_path_executable(self):
        claims = report_path_claims(f"/opt/bin/mytool send --type=done --report-path={R}/8/REPORT.md")
        self.assertEqual(claims[0]["words"], ["mytool", "send"])
        self.assertEqual(claims[0]["opts"]["--type"], "done")

    def test_no_flag_or_unbalanced_quotes_gives_no_claim(self):
        self.assertEqual(report_path_claims(f"cat {R}/7/REPORT.md"), [])
        self.assertEqual(report_path_claims("mytool send --report-path 'unbalanced"), [])


class TestClaudeResultCandidates(unittest.TestCase):
    def test_answered_write_and_edit_link_once_reads_mentions_and_errors_do_not(self):
        rpt = f"{R}/11/REPORT.md"
        lines = [
            _asst("A", 0, [_use("t1", "Write", {"file_path": rpt, "content": "x"})]),
            _result("t1", 1),
            _asst("B", 2, [_use("t2", "Edit", {"file_path": rpt, "old_string": "a", "new_string": "b"})]),
            _result("t2", 3),
            _asst("C", 4, [_use("t3", "Read", {"file_path": f"{R}/11/REVIEW_x.md"})]),
            _result("t3", 5),
            _asst("D", 6, [{"type": "text", "text": f"see {R}/12/REPORT.md"}]),
            _asst("E", 7, [_use("t4", "Write", {"file_path": f"{R}/13/REPORT.md"})]),
            _result("t4", 8, is_error=True),
            _asst("F", 9, [_use("t5", "Write", {"file_path": f"{R}/14/REPORT.md"})]),  # never answered
            {"type": "user", "timestamp": _iso(10), "sessionId": "sess-v23",
             "message": {"role": "user", "content": f"[done] payload reportPath={R}/15/REPORT.md --report-path {R}/15/REPORT.md"}},
        ]
        with tempfile.TemporaryDirectory() as td:
            recs = parse_claude_jsonl(_write_lines(td, lines))
        self.assertEqual(_candidate_paths(recs), [rpt])
        self.assertEqual(recs[0].result_candidates[0]["via"], "write")

    def test_bash_report_flag_is_a_claim_with_command_words(self):
        rpt = f"{R}/16/REPORT.md"
        lines = [
            _asst("A", 0, [_use("t1", "Bash", {"command": f"mytool send --type done --report-path {rpt}"})]),
            _result("t1", 1),
            _asst("B", 2, [_use("t2", "Bash", {"command": f"mytool send --type escalation --body 'see {rpt}'"})]),
            _result("t2", 3),
        ]
        with tempfile.TemporaryDirectory() as td:
            recs = parse_claude_jsonl(_write_lines(td, lines))
        cands = [c for r in recs for c in r.result_candidates]
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["via"], "report")
        self.assertEqual(cands[0]["words"], ["mytool", "send"])

    def test_candidate_lands_on_the_day_segment_of_its_request(self):
        rpt = f"{R}/17/REPORT.md"
        lines = [
            _asst("A", 0, [_use("t1", "Write", {"file_path": rpt})]),
            _result("t1", 1),
            _asst("B", 2 * 86400, [{"type": "text", "text": "later"}]),
        ]
        with tempfile.TemporaryDirectory() as td:
            recs = parse_claude_jsonl(_write_lines(td, lines))
        by_day = {r.day: [c["path"] for c in r.result_candidates] for r in recs}
        self.assertEqual(sorted(len(v) for v in by_day.values()), [0, 1])
        first_day = min(by_day)
        self.assertEqual(by_day[first_day], [rpt])


class TestCodexResultCandidates(unittest.TestCase):
    def _rollout(self, td: str, items: list[dict]) -> Path:
        rows = [
            {"type": "session_meta", "timestamp": "2026-12-09T03:00:00Z", "payload": {"id": "codex-v23", "cwd": f"{R}/21"}},
            {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": f"{R}/21"}},
        ]
        rows += [{"type": "response_item", "timestamp": "2026-12-09T03:00:01Z", "payload": it} for it in items]
        rows.append({"type": "event_msg", "timestamp": "2026-12-09T03:00:02Z",
                     "payload": {"type": "token_count", "info": {
                         "total_token_usage": {"input_tokens": 100, "output_tokens": 50},
                         "last_token_usage": {"input_tokens": 100, "output_tokens": 50}}}})
        p = Path(td) / "rollout.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        return p

    def test_apply_patch_add_update_link_delete_failed_and_unanswered_do_not(self):
        patch = ("*** Begin Patch\n*** Add File: REPORT.md\n+x\n*** Update File: " + f"{R}/21/AUTOPSY.md\n@@\n-a\n+b\n"
                 "*** Delete File: " + f"{R}/21/REVIEW_old.md\n*** Add File: notes.md\n+y\n*** End Patch")
        with tempfile.TemporaryDirectory() as td:
            recs = parse_codex_rollout(self._rollout(td, [
                {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c1", "input": patch},
                {"type": "custom_tool_call_output", "call_id": "c1", "output": "Success. Updated the following files"},
                {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c2",
                 "input": f"*** Begin Patch\n*** Add File: {R}/21/X_REPORT.md\n+z\n*** End Patch"},
                {"type": "custom_tool_call_output", "call_id": "c2", "output": "apply_patch verification failed: x"},
                {"type": "custom_tool_call", "name": "apply_patch", "call_id": "c3",
                 "input": f"*** Begin Patch\n*** Add File: {R}/21/Y_REPORT.md\n+z\n*** End Patch"}]))
        self.assertEqual(_candidate_paths(recs), [f"{R}/21/REPORT.md", f"{R}/21/AUTOPSY.md"])

    def test_exec_report_flag_claims_and_cat_does_not(self):
        cmd = f"mytool send --type done --subject s --report-path '{R}/21/REPORT.md'"
        with tempfile.TemporaryDirectory() as td:
            recs = parse_codex_rollout(self._rollout(td, [
                {"type": "function_call", "name": "exec_command", "call_id": "c1",
                 "arguments": json.dumps({"cmd": f"cat {R}/20/REPORT.md"})},
                {"type": "function_call_output", "call_id": "c1", "output": "Process exited with code 0"},
                {"type": "function_call", "name": "exec_command", "call_id": "c2", "arguments": json.dumps({"cmd": cmd})},
                {"type": "function_call_output", "call_id": "c2", "output": "Process exited with code 0\nsent"},
                {"type": "function_call", "name": "exec_command", "call_id": "c3",
                 "arguments": json.dumps({"cmd": cmd.replace("21/REPORT", "22/REPORT")})},
                {"type": "function_call_output", "call_id": "c3", "output": "Process exited with code 1"}]))
        cands = [c for r in recs for c in r.result_candidates]
        self.assertEqual([c["path"] for c in cands], [f"{R}/21/REPORT.md"])
        self.assertEqual(cands[0]["via"], "report")


class TestCacheAndRevision(unittest.TestCase):
    def test_cache_round_trip_keeps_candidates_and_tolerates_old_rows(self):
        s = SessionRecord(session_id="c", provider="claude", model="m", status="MEASURED", bucket_fidelity="4_bucket",
                          day="2026-12-09", timestamp="", result_candidates=[{"path": f"{R}/1/REPORT.md", "via": "write"}])
        d = _record_to_cache_dict(s)
        self.assertEqual(_cache_dict_to_record(d).result_candidates, s.result_candidates)
        d.pop("result_candidates")
        self.assertEqual(_cache_dict_to_record(d).result_candidates, [])

    def test_parser_revision_is_the_next_tokenblame_revision(self):
        # writer v3 (#330, DESIGN_WRITER_V3 section 2) + v3-complete fields: parser revision v3.1
        self.assertEqual(harvesters.PARSER_REVISION, "v3.1")

    def test_candidates_never_reach_the_ir_row(self):
        s = SessionRecord(session_id="c", provider="claude", model="m", status="MEASURED", bucket_fidelity="4_bucket",
                          day="2026-12-09", timestamp="", result_candidates=[{"path": f"{R}/1/REPORT.md", "via": "write"}])
        self.assertNotIn("result_candidates", s.to_dict())
        self.assertNotIn(R, json.dumps(s.to_dict()))


class TestClaudeThinkingTtlCompaction(unittest.TestCase):
    def _transcript(self, td) -> Path:
        def _tool(name):
            return {"type": "tool_use", "id": f"id-{name}-{os.urandom(3).hex()}", "name": name,
                    "input": {"file_path": "/x"} if name == "Read" else {"command": "ls"}}
        lines = [
            # A: thinking text but thinking_tokens == 0 -> char fallback (200 chars -> 50 tokens)
            _asst("A", 0, [{"type": "thinking", "thinking": "t" * 200, "signature": "s"}], 100, 0,
                  cw=1000, cw5=1000, uuid="A1"),
            _asst("A", 1, [_tool("Read")], 100, 0, cw=1000, cw5=1000, uuid="A2"),
            # B: thinking_tokens reported -> used as-is
            _asst("B", 60, [{"type": "thinking", "thinking": "u" * 4000, "signature": "s"}, _tool("Bash")], 80, 30,
                  uuid="B1"),
            {"type": "system", "subtype": "compact_boundary", "timestamp": _iso(70), "sessionId": "sess-v23",
             "compactMetadata": {"trigger": "auto", "preTokens": 150000, "postTokens": 9000}},
            # C: after a 600 s gap (5m TTL cliff)
            _asst("C", 660, [_tool("Read")], 20, 0, cw=5000, cw5=5000, uuid="C1"),
            # D: after a 4000 s gap (beyond 1 h) on the 1 h TTL
            _asst("D", 4660, [_tool("Read")], 20, 0, cw=3000, cw1h=3000, uuid="D1"),
        ]
        return _write_lines(td, lines)

    def test_thinking_fallback_ttl_gaps_and_compaction(self):
        with tempfile.TemporaryDirectory() as td:
            recs = parse_claude_jsonl(self._transcript(td))
        self.assertEqual(len(recs), 1)
        r = recs[0]
        b = r.buckets
        self.assertEqual(b.generated_output, 220)  # output_tokens already include thinking
        self.assertEqual(b.reasoning_output, 50 + 30)
        self.assertEqual(b.uncached_input, 40)
        self.assertEqual(b.cache_write, 9000)
        fx = r.forensics
        th = fx["thinking"]
        self.assertEqual(th["blocks"], 2)
        self.assertEqual(th["token_count_requests"], 1)
        self.assertEqual(th["char_fallback_requests"], 1)
        self.assertEqual(th["char_fallback_chars"], 200)
        self.assertEqual(th["char_fallback_est_tokens"], 50)
        ttl = fx["ttl"]
        self.assertEqual(ttl["gaps_gt_300s"], 2)
        self.assertEqual(ttl["gaps_300_3600s"], 1)
        self.assertEqual(ttl["gaps_gt_3600s"], 1)
        self.assertEqual(ttl["spike_cache_write_after_gap"], 8000)
        self.assertEqual(ttl["spike_cache_write_300_3600s"], 5000)
        self.assertEqual(ttl["cache_write_total"], 9000)
        self.assertEqual(ttl["cache_write_5m"], 6000)
        self.assertEqual(ttl["cache_write_1h"], 3000)
        cp = fx["compactions"]
        self.assertEqual((cp["boundaries"], cp["reads_before"], cp["reads_after"], cp["read_spike"]), (1, 1, 2, 1))


class TestForensicsLoopCounters(unittest.TestCase):
    def test_build_forensics_records_early_turns_and_loop_counters(self):
        rec = SessionRecord(session_id="s", provider="claude", model="m", status="MEASURED",
                            bucket_fidelity="4_bucket", day="2026-12-01", timestamp="")
        turns = [(1, 1000, 0, 10, ["Read"]), (2, 200, 800, 10, ["Bash:grep"]), (3, 50, 5000, 10, ["Bash:grep"]),
                 (4, 50, 5000, 10, ["Bash:grep"])]
        fx = _build_forensics(turns, rec)
        self.assertEqual(fx["turns"], 4)
        self.assertEqual(fx["early_turns"], {"n": 2, "fresh_input": 1200, "cached_read": 800})
        self.assertEqual(fx["max_streak"], 3)
        self.assertEqual(fx["max_repeat"], 3)
        self.assertIn("top_spikes", fx)
        self.assertIn("loop_warning", fx)


class TestAntigravityCliStore(unittest.TestCase):
    def _write_transcript(self, brain: Path, conv: str, lines: list[dict]) -> Path:
        p = brain / conv / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text("".join(json.dumps(x) + "\n" for x in lines))
        return p

    def test_default_roots_include_the_cli_store_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            brain = home / ".gemini" / "antigravity-cli" / "brain"
            p = self._write_transcript(brain, "conv-cli-1", [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-01T01:00:00Z", "content": "hi"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-01T01:00:05Z",
                 "model": "gemini-3-pro-preview", "input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 20},
            ])
            before = (p.stat().st_mtime_ns, p.read_bytes())
            # Path.home() reads USERPROFILE on Windows and HOME elsewhere.
            with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
                recs, _stats = harvest_all(home / "cache.sqlite")
            agy = [r for r in recs if r.provider == "antigravity"]
            self.assertEqual(len(agy), 1)
            self.assertEqual(agy[0].session_id, "conv-cli-1")
            self.assertEqual(agy[0].buckets.visible_output, 20)
            self.assertEqual((p.stat().st_mtime_ns, p.read_bytes()), before)

    def test_token_less_multi_day_transcript_is_split_by_step_day(self):
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            p = self._write_transcript(brain, "conv-legacy", [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-11-20T01:00:00Z", "content": "a" * 400},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-20T01:05:00Z", "content": "b" * 800},
                {"step_index": 2, "type": "USER_INPUT", "created_at": "2026-11-22T03:00:00Z", "content": "c" * 400},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-11-22T03:30:00Z", "content": "d" * 800},
            ])
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}):
                recs = parse_antigravity_transcript(p, {})
            self.assertEqual(sorted(r.day for r in recs), ["2026-11-20", "2026-11-22"])
            by_day = {r.day: r for r in recs}
            late = dt.datetime.fromisoformat("2026-11-22T03:30:00+00:00").timestamp()
            self.assertEqual(by_day["2026-11-22"].epoch_sec, late)
            self.assertEqual(by_day["2026-11-22"].estimated_output_tokens, 200)
            self.assertEqual(by_day["2026-11-20"].estimated_input_tokens, 100)
            self.assertTrue(all(r.status == "UNEXPOSED_LOCALLY" for r in recs))


if __name__ == "__main__":
    unittest.main()
