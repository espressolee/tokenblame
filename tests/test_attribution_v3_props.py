"""TokenBlame writer v3 (#330): harvest-side EXACT commit attribution.

U1 harvester tests, U2 joiner 6-gate resolver tests, and U3 seeded property tests P1-P6
(`DESIGN_WRITER_V3.md` sections 2-3). Every fixture is synthetic and built only from the key and
type shapes observed in real Claude Code / Codex transcripts; no transcript text is copied here.
Stdlib `unittest` only.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tokenblame import harvesters as H  # noqa: E402
from tokenblame.schema import CommitEvidence, SessionRecord  # noqa: E402

OID_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
OID_B = "b1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
OID_OLD = "c0ffee00e5f60718293a4b5c6d7e8f9012345678"
T0 = "2026-12-01T10:00:00.000Z"
T1 = "2026-12-01T10:00:05.000Z"
T2 = "2026-12-01T10:00:09.000Z"
T3 = "2026-12-01T10:30:00.000Z"
E0 = 1796119200.0  # T0 as UTC epoch


def _ts(sec: float) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ---------------------------------------------------------------------------------------------
# Synthetic fixture builders (key/type shapes only)
# ---------------------------------------------------------------------------------------------

def cl_assistant(ts, req, tool_id, command, cwd="/w/repo", session="S1", agent_id=None, name="Bash"):
    d = {
        "parentUuid": None, "isSidechain": agent_id is not None, "userType": "external", "cwd": cwd,
        "sessionId": session, "version": "2.0.0", "gitBranch": "main", "type": "assistant",
        "message": {
            "model": "claude-opus-4-5", "id": f"msg_{req}", "type": "message", "role": "assistant",
            "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": {"command": command}}],
            "usage": {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
        },
        "requestId": req, "uuid": f"u-{req}-{tool_id}", "timestamp": ts,
    }
    if agent_id is not None:
        d["agentId"] = agent_id
    return d


def cl_result(ts, tool_id, stdout="", *, session="S1", cwd="/w/repo", is_error=None, tur="dict",
              git_sha=None, interrupted=False, timed_out=None, stderr="", content=None, agent_id=None):
    blk = {"type": "tool_result", "tool_use_id": tool_id,
           "content": stdout if content is None else content}
    if is_error is not None:
        blk["is_error"] = is_error
    d = {
        "parentUuid": None, "isSidechain": agent_id is not None, "userType": "external", "cwd": cwd,
        "sessionId": session, "version": "2.0.0", "gitBranch": "main", "type": "user",
        "message": {"role": "user", "content": [blk]}, "uuid": f"r-{tool_id}", "timestamp": ts,
    }
    if tur == "dict":
        t = {"stdout": stdout, "stderr": stderr, "interrupted": interrupted, "isImage": False,
             "noOutputExpected": False}
        if timed_out is not None:
            t["timedOutAfterMs"] = timed_out
        if git_sha is not None:
            t["gitOperation"] = {"commit": {"sha": git_sha, "branch": "main", "kind": "committed"}}
        d["toolUseResult"] = t
    elif tur is not None:
        d["toolUseResult"] = tur
    if agent_id is not None:
        d["agentId"] = agent_id
    return d


def cx_meta(ts, sid="cx-1", cwd="/w/repo", git=None, **extra):
    p = {"id": sid, "timestamp": ts, "cwd": cwd, "originator": "codex_cli", "cli_version": "0.1",
         "source": "cli"}
    if git is not None:
        p["git"] = git
    p.update(extra)
    return {"timestamp": ts, "type": "session_meta", "payload": p}


def cx_turn(ts, cwd="/w/repo", model="gpt-5-codex"):
    return {"timestamp": ts, "type": "turn_context", "payload": {"cwd": cwd, "model": model}}


def cx_tokens(ts, n=1):
    u = {"input_tokens": 100 * n, "cached_input_tokens": 0, "output_tokens": 10 * n,
         "reasoning_output_tokens": 0, "total_tokens": 110 * n}
    return {"timestamp": ts, "type": "event_msg",
            "payload": {"type": "token_count", "info": {"total_token_usage": u, "last_token_usage": u}}}


def cx_fn_call(ts, call_id, name, args):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "function_call", "name": name, "arguments": json.dumps(args), "call_id": call_id}}


def cx_fn_out(ts, call_id, output):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "function_call_output", "call_id": call_id, "output": output}}


def cx_exec_call(ts, call_id, js):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "custom_tool_call", "status": "completed", "call_id": call_id, "name": "exec",
                        "input": js}}


def cx_exec_out(ts, call_id, items):
    return {"timestamp": ts, "type": "response_item",
            "payload": {"type": "custom_tool_call_output", "call_id": call_id,
                        "output": [{"type": "input_text", "text": t} for t in items]}}


def js_exec(cmd, workdir=None):
    args = "cmd: " + json.dumps(cmd)
    if workdir:
        args += ", workdir: " + json.dumps(workdir)
    return "const r = await tools.exec_command({" + args + "});\ntext(r);\n"


def gen3_item(output, exit_code=0):
    return json.dumps({"chunk_id": "c1", "exit_code": exit_code, "original_token_count": 3,
                       "output": output, "wall_time_seconds": 0.1})


GEN3_HEADER = "Script completed\nOutput:\n"


def write_jsonl(path: Path, rows, sep="\n"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(sep.join(json.dumps(r, ensure_ascii=False) for r in rows).encode("utf-8") + b"\n")
    return path


def zstd_compress(data: bytes) -> bytes:
    try:
        from compression import zstd  # type: ignore[import-not-found]
        return zstd.compress(data)
    except ImportError:
        pass
    exe = shutil.which("zstd")
    if not exe:
        raise unittest.SkipTest("no zstd backend")
    return subprocess.run([exe, "-q", "-c"], input=data, capture_output=True, check=True).stdout


def ok_evidence(recs):
    return [e for r in recs for e in r.commit_evidence if e.status == "ok"]


def all_evidence(recs):
    return [e for r in recs for e in r.commit_evidence]


class _Tmp(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()


# =============================================================================================
# U1: harvester
# =============================================================================================

class U1HarvesterBasics(_Tmp):
    def test_parser_revision_v3(self):
        self.assertEqual(H.PARSER_REVISION, "v3.1")  # v3-complete fields (first request, tool paths, fork replay)

    def test_exec_is_shell_tool(self):
        self.assertIn("exec", H._SHELL_TOOL_NAMES)

    def test_session_record_has_lifetime_and_evidence_fields(self):
        r = SessionRecord(session_id="s", provider="claude", model="m", status="MEASURED",
                          bucket_fidelity="4_bucket", day="2026-12-01", timestamp="")
        self.assertEqual(r.session_start_epoch, 0.0)
        self.assertEqual(r.session_end_epoch, 0.0)
        self.assertEqual(r.commit_evidence, [])
        self.assertEqual(r.exact_oids, [])

    def test_commit_evidence_roundtrip_and_malformed(self):
        ev = CommitEvidence(oid_token="abc1234", is_full_oid=False, evidence_kind="commit_stdout",
                            evidence_cwd="/w/repo", call_epoch=1.0, result_epoch=2.0, agent_id=None,
                            call_id="t1", status="ok", reason="")
        self.assertEqual(CommitEvidence.from_dict(ev.to_dict()), ev)
        for bad in ({}, {"oid_token": 123}, {"oid_token": "zz"}, {"oid_token": "abc12"},
                    {"oid_token": "abc1234", "evidence_kind": "bogus"}, [], "x", None,
                    {"oid_token": "abc1234", "evidence_kind": "commit_stdout", "status": "maybe"}):
            self.assertIsNone(CommitEvidence.from_dict(bad), bad)

    def test_iter_lines_splits_only_on_newline(self):
        p = self.tmp / "x.jsonl"
        p.write_bytes('{"a":"x y z\rw"}\n{"b":1}\n{"c":'.encode("utf-8"))
        lines = list(H.iter_jsonl_lines(p))
        self.assertEqual(len(lines), 3)
        self.assertEqual(json.loads(lines[0], strict=False)["a"], "x y z\rw")
        self.assertEqual(lines[2], '{"c":')

    def test_iter_lines_zst_stream_both_backends(self):
        raw = '{"a":"x y"}\n{"b":2}\n'.encode("utf-8")
        p = self.tmp / "r.jsonl.zst"
        p.write_bytes(zstd_compress(raw))
        got = list(H.iter_jsonl_lines(p))
        self.assertEqual([json.loads(x) for x in got], [{"a": "x y"}, {"b": 2}])
        if shutil.which("zstd"):
            with mock.patch.object(H, "_zstd_backend", return_value="cli"):
                self.assertEqual(list(H.iter_jsonl_lines(p)), got)

    def test_iter_lines_corrupt_zst_never_raises(self):
        raw = b"".join(b'{"n":%d,"pad":"%s"}\n' % (i, b"q" * 200) for i in range(400))
        comp = zstd_compress(raw)
        p = self.tmp / "bad.jsonl.zst"
        for cut in (len(comp) // 3, len(comp) - 5):
            p.write_bytes(comp[:cut])
            for backend in ("auto", "cli"):
                if backend == "cli" and not shutil.which("zstd"):
                    continue
                ctx = mock.patch.object(H, "_zstd_backend", return_value="cli") if backend == "cli" \
                    else mock.patch.object(H, "_zstd_backend", wraps=H._zstd_backend)
                with ctx:
                    lines = list(H.iter_jsonl_lines(p))  # must not raise
                self.assertLess(len([ln for ln in lines if ln.strip()]), 401)


class U1Claude(_Tmp):
    def _parse(self, rows, name="S1.jsonl", sep="\n"):
        p = write_jsonl(self.tmp / "proj" / name, rows, sep=sep)
        return H.parse_claude_jsonl(p)

    def test_lifetime_start_end(self):
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", "ls"),
            cl_result(T1, "t1", "x"),
            cl_assistant(T3, "r2", "t2", "ls"),
        ])
        self.assertTrue(recs)
        for r in recs:
            self.assertAlmostEqual(r.session_start_epoch, E0, places=3)
            self.assertAlmostEqual(r.session_end_epoch, E0 + 1800, places=3)
        self.assertAlmostEqual(max(r.epoch_sec for r in recs), E0 + 1800, places=3)

    def test_git_operation_evidence(self):
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", 'git commit -m "x"'),
            cl_result(T1, "t1", "", git_sha=OID_A[:7]),
        ])
        evs = ok_evidence(recs)
        self.assertEqual(len(evs), 1)
        e = evs[0]
        self.assertEqual((e.oid_token, e.is_full_oid, e.evidence_kind), (OID_A[:7], False, "git_operation"))
        self.assertEqual(e.evidence_cwd, "/w/repo")
        self.assertAlmostEqual(e.call_epoch, E0, places=3)
        self.assertAlmostEqual(e.result_epoch, E0 + 5, places=3)

    def test_branch_line_and_cwd_targets(self):
        cases = [
            ('git add -A && git commit -m "x"', "/w/repo"),
            ('cd /w/other && git commit -m "x"', "/w/other"),
            ('git -C /w/third commit -m "x"', "/w/third"),
            ("git commit -F - <<'EOF'\nsubject\n\nbody\nEOF", "/w/repo"),
            ('cd sub && git commit -m "x"', "/w/repo/sub"),
        ]
        for cmd, want_cwd in cases:
            with self.subTest(cmd=cmd):
                recs = self._parse([
                    cl_assistant(T0, "r1", "t1", cmd),
                    cl_result(T1, "t1", f"[main {OID_A[:7]}] x\n 1 file changed"),
                ])
                evs = ok_evidence(recs)
                self.assertEqual([(e.oid_token, e.evidence_kind) for e in evs], [(OID_A[:7], "commit_stdout")])
                self.assertEqual(evs[0].evidence_cwd, want_cwd)

    def test_full_oid_needs_committing_command(self):
        out = f"[main {OID_A[:7]}] x\n{OID_A}\n"
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", 'git commit -m x && git rev-parse HEAD'),
            cl_result(T1, "t1", out),
        ])
        toks = sorted((e.oid_token, e.evidence_kind) for e in ok_evidence(recs))
        self.assertEqual(toks, [(OID_A[:7], "commit_stdout"), (OID_A, "full_oid")])
        self.assertTrue(any(e.is_full_oid for e in ok_evidence(recs)))

    def test_read_only_commands_give_no_evidence(self):
        for cmd in ("git log -3", "git show HEAD", "cat notes.txt", "git rev-parse HEAD", "git log --oneline"):
            with self.subTest(cmd=cmd):
                recs = self._parse([
                    cl_assistant(T0, "r1", "t1", cmd),
                    cl_result(T1, "t1", f"[main {OID_A[:7]}] x\ncommit {OID_A}\n"),
                ])
                self.assertEqual(all_evidence(recs), [])

    def test_failure_gates(self):
        good_out = f"[main {OID_A[:7]}] x"
        variants = {
            "is_error": dict(is_error=True, tur="Error: exit 1"),
            "non_dict_tur": dict(tur="Error: something"),
            "tur_list": dict(tur=[]),
            "interrupted": dict(interrupted=True),
            "timed_out": dict(timed_out=120000),
            "git_fail_text": dict(stderr="fatal: could not lock"),
        }
        for name, kw in variants.items():
            with self.subTest(name=name):
                recs = self._parse([
                    cl_assistant(T0, "r1", "t1", 'git commit -m x'),
                    cl_result(T1, "t1", good_out, git_sha=OID_A[:7] if kw.get("tur", "dict") == "dict" else None, **kw),
                ])
                self.assertEqual(ok_evidence(recs), [])
                # failed commit-creation evidence still contests (never credits)
                self.assertTrue(all(e.status == "contest" for e in all_evidence(recs)))
                self.assertTrue(all_evidence(recs))

    def test_content_list_blocks(self):
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", 'git commit -m x'),
            cl_result(T1, "t1", "", content=[{"type": "text", "text": f"[main {OID_A[:7]}] x"}]),
        ])
        self.assertEqual([e.oid_token for e in ok_evidence(recs)], [OID_A[:7]])

    def test_subagent_shares_parent_session(self):
        p = self.tmp / "proj" / "PARENT" / "subagents" / "agent-aaa.jsonl"
        write_jsonl(p, [
            cl_assistant(T0, "r1", "t1", 'git commit -m x', session="PARENT", agent_id="aaa"),
            cl_result(T1, "t1", f"[main {OID_A[:7]}] x", session="PARENT", agent_id="aaa"),
        ])
        recs = H.parse_claude_jsonl(p)
        self.assertEqual({r.session_id for r in recs}, {"PARENT"})
        evs = ok_evidence(recs)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].agent_id, "aaa")

    def test_u2028_and_cr_do_not_split(self):
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", 'git commit -m "a b\rc"'),
            cl_result(T1, "t1", f"[main {OID_A[:7]}] a b "),
        ])
        self.assertEqual([e.oid_token for e in ok_evidence(recs)], [OID_A[:7]])

    def test_torn_result_line_contests_only(self):
        good = json.dumps(cl_result(T1, "t1", f"[main {OID_A[:7]}] x"), ensure_ascii=False)
        head = json.dumps(cl_assistant(T0, "r1", "t1", "git commit -m x"))
        p = self.tmp / "proj" / "S1.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(head + "\n" + good[: good.index(OID_A[:7]) + 12], encoding="utf-8")
        recs = H.parse_claude_jsonl(p)
        self.assertEqual(ok_evidence(recs), [])
        self.assertTrue(all_evidence(recs))  # the torn line's token still contests
        self.assertTrue(all(e.status == "contest" and e.reason == "torn_line" for e in all_evidence(recs)))

    def test_evidence_dedup_same_call(self):
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", 'git commit -m x'),
            cl_result(T1, "t1", f"[main {OID_A[:7]}] x", git_sha=OID_A[:7]),
            cl_result(T1, "t1", f"[main {OID_A[:7]}] x", git_sha=OID_A[:7]),
        ])
        evs = ok_evidence(recs)
        # one per (call, token, kind); duplicate replayed result lines add nothing
        self.assertEqual(sorted(e.evidence_kind for e in evs), ["commit_stdout", "git_operation"])

    def test_evidence_not_in_to_dict_but_cached(self):
        recs = self._parse([
            cl_assistant(T0, "r1", "t1", 'git commit -m x'),
            cl_result(T1, "t1", f"[main {OID_A[:7]}] x"),
        ])
        self.assertTrue(ok_evidence(recs))
        d = recs[0].to_dict()
        self.assertNotIn("commit_evidence", d)
        self.assertNotIn("/w/repo", json.dumps({k: v for k, v in d.items() if k != "cwd"}))
        back = [H._cache_dict_to_record(json.loads(json.dumps(H._record_to_cache_dict(r)))) for r in recs]
        self.assertEqual([r.commit_evidence for r in back], [r.commit_evidence for r in recs])
        self.assertEqual([r.session_start_epoch for r in back], [r.session_start_epoch for r in recs])
        self.assertEqual([r.session_end_epoch for r in back], [r.session_end_epoch for r in recs])


class U1Codex(_Tmp):
    def _parse(self, rows, name="rollout-2026-12-01T10-00-00-cx-1.jsonl", zst=False):
        p = self.tmp / "sessions" / "2026" / "12" / "01" / name
        write_jsonl(p, rows)
        if zst:
            zp = p.with_name(p.name + ".zst")
            zp.write_bytes(zstd_compress(p.read_bytes()))
            p.unlink()
            p = zp
        return H.parse_codex_rollout(p)

    def _base(self, git=None):
        return [cx_meta(T0, git=git or {"commit_hash": OID_OLD, "branch": "main",
                                         "repository_url": "https://example.invalid/o/repo.git"}),
                cx_turn(T0)]

    def test_git_meta_keys(self):
        recs = self._parse(self._base() + [cx_tokens(T1)])
        self.assertEqual(recs[0].git_sha, OID_OLD)
        self.assertEqual(recs[0].git_origin_url, "https://example.invalid/o/repo.git")
        legacy = self._parse([cx_meta(T0, git={"sha": OID_OLD, "origin_url": "u"}), cx_turn(T0), cx_tokens(T1)],
                             name="rollout-legacy.jsonl")
        self.assertEqual((legacy[0].git_sha, legacy[0].git_origin_url), (OID_OLD, "u"))

    def test_lifetime(self):
        recs = self._parse(self._base() + [cx_tokens(T1), cx_tokens(T3, 2)])
        self.assertAlmostEqual(recs[0].session_start_epoch, E0, places=3)
        self.assertAlmostEqual(recs[0].session_end_epoch, E0 + 1800, places=3)

    def test_gen1_shell_json_output(self):
        ok = json.dumps({"output": f"[main {OID_A[:7]}] x\n", "metadata": {"exit_code": 0, "duration_seconds": 0.1}})
        bad = json.dumps({"output": f"[main {OID_A[:7]}] x\n", "metadata": {"exit_code": 1}})
        for out, n_ok in ((ok, 1), (bad, 0)):
            with self.subTest(n_ok=n_ok):
                recs = self._parse(self._base() + [
                    cx_fn_call(T1, "c1", "shell", {"command": ["bash", "-lc", 'git commit -m x'], "workdir": "/w/repo"}),
                    cx_fn_out(T2, "c1", out), cx_tokens(T2)])
                self.assertEqual(len(ok_evidence(recs)), n_ok)

    def test_gen2_exec_command_header_output(self):
        out = f"Chunk ID: 1\nWall time: 0.1 seconds\nProcess exited with code 0\nOutput:\n[main {OID_A[:7]}] x\n"
        recs = self._parse(self._base() + [
            cx_fn_call(T1, "c1", "exec_command", {"cmd": 'git commit -m x', "workdir": "/w/wt"}),
            cx_fn_out(T2, "c1", out), cx_tokens(T2)])
        evs = ok_evidence(recs)
        self.assertEqual([(e.oid_token, e.evidence_cwd) for e in evs], [(OID_A[:7], "/w/wt")])
        self.assertAlmostEqual(evs[0].call_epoch, E0 + 5, places=3)
        self.assertAlmostEqual(evs[0].result_epoch, E0 + 9, places=3)
        out_fail = out.replace("code 0", "code 1")
        recs = self._parse(self._base() + [
            cx_fn_call(T1, "c1", "exec_command", {"cmd": 'git commit -m x'}),
            cx_fn_out(T2, "c1", out_fail), cx_tokens(T2)], name="rollout-b.jsonl")
        self.assertEqual(ok_evidence(recs), [])
        # missing exit code: never credited
        recs = self._parse(self._base() + [
            cx_fn_call(T1, "c1", "exec_command", {"cmd": 'git commit -m x'}),
            cx_fn_out(T2, "c1", f"[main {OID_A[:7]}] x"), cx_tokens(T2)], name="rollout-c.jsonl")
        self.assertEqual(ok_evidence(recs), [])

    def test_gen3_exec_list_output(self):
        recs = self._parse(self._base() + [
            cx_exec_call(T1, "c1", js_exec('git add -A && git commit -m "x"', workdir="/w/wt3")),
            cx_exec_out(T2, "c1", [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x\n")]),
            cx_tokens(T2)])
        evs = ok_evidence(recs)
        self.assertEqual([(e.oid_token, e.evidence_cwd, e.evidence_kind) for e in evs],
                         [(OID_A[:7], "/w/wt3", "commit_stdout")])

    def test_gen3_status_value_shape(self):
        item = json.dumps({"i": 0, "status": "completed",
                           "value": {"chunk_id": "c", "exit_code": 0, "original_token_count": 1,
                                     "output": f"[main {OID_A[:7]}] x", "wall_time_seconds": 0.1}})
        recs = self._parse(self._base() + [
            cx_exec_call(T1, "c1", js_exec('git commit -m x')),
            cx_exec_out(T2, "c1", [GEN3_HEADER, item]), cx_tokens(T2)])
        self.assertEqual([e.evidence_cwd for e in ok_evidence(recs)], ["/w/repo"])
        bad = item.replace('"exit_code": 0', '"exit_code": 128')
        recs = self._parse(self._base() + [
            cx_exec_call(T1, "c1", js_exec('git commit -m x')),
            cx_exec_out(T2, "c1", [GEN3_HEADER, bad]), cx_tokens(T2)], name="rollout-sv2.jsonl")
        self.assertEqual(ok_evidence(recs), [])

    def test_gen3_failures_and_running(self):
        cases = {
            "nonzero": [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x", exit_code=1)],
            "script_error": ["Script error:\nboom\n", gen3_item(f"[main {OID_A[:7]}] x")],
            "other_item_failed": [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x"), gen3_item("boom", 2)],
            "running": [GEN3_HEADER, json.dumps({"chunk_id": "c", "original_token_count": 1, "session_id": 7,
                                                  "output": f"[main {OID_A[:7]}] x", "wall_time_seconds": 10})],
            "plain_only": [GEN3_HEADER + f"[main {OID_A[:7]}] x\n"],
            "git_fail": [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x\nerror: pathspec")],
        }
        for name, items in cases.items():
            with self.subTest(name=name):
                recs = self._parse(self._base() + [
                    cx_exec_call(T1, "c1", js_exec('git commit -m x')),
                    cx_exec_out(T2, "c1", items), cx_tokens(T2)], name=f"rollout-{name}.jsonl")
                self.assertEqual(ok_evidence(recs), [])
        recs = self._parse(self._base() + [
            cx_exec_call(T1, "c1", js_exec('git commit -m x')),
            cx_exec_out(T2, "c1", cases["running"]), cx_tokens(T2)], name="rollout-run2.jsonl")
        diag = {}
        for r in recs:
            for k, v in (r.evidence_diag or {}).items():
                diag[k] = diag.get(k, 0) + v
        self.assertGreaterEqual(diag.get("codex_running_no_exit", 0), 1)

    def test_gen3_read_only_cell(self):
        recs = self._parse(self._base() + [
            cx_exec_call(T1, "c1", js_exec("git log -3 --format=%H")),
            cx_exec_out(T2, "c1", [GEN3_HEADER, gen3_item(f"{OID_A}\n[main {OID_A[:7]}] x")]), cx_tokens(T2)])
        self.assertEqual(all_evidence(recs), [])

    def test_zst_equals_plain_and_stem(self):
        rows = self._base() + [
            cx_exec_call(T1, "c1", js_exec('git commit -m x')),
            cx_exec_out(T2, "c1", [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x")]), cx_tokens(T2)]
        plain = self._parse(rows, name="rollout-same.jsonl")
        comp = self._parse(rows, name="rollout-zz.jsonl", zst=True)
        self.assertEqual([r.to_dict()["buckets"] for r in plain], [r.to_dict()["buckets"] for r in comp])
        self.assertEqual(ok_evidence(plain), ok_evidence(comp))
        nometa = self._parse([cx_turn(T0), cx_tokens(T1)], name="rollout-nometa.jsonl", zst=True)
        self.assertEqual(nometa[0].session_id, "rollout-nometa")

    def test_harvest_all_globs_zst_and_dedups(self):
        rows = self._base() + [cx_tokens(T1)]
        d = self.tmp / "codex" / "sessions" / "2026" / "12" / "01"
        p = write_jsonl(d / "rollout-dup.jsonl", rows)
        (d / "rollout-dup.jsonl.zst").write_bytes(zstd_compress(p.read_bytes()))
        rows2 = [cx_meta(T0, sid="cx-2"), cx_turn(T0), cx_tokens(T1)]
        p2 = write_jsonl(d / "rollout-only-zst.jsonl", rows2)
        (d / "rollout-only-zst.jsonl.zst").write_bytes(zstd_compress(p2.read_bytes()))
        p2.unlink()
        recs, stats = H.harvest_all(cache_db=self.tmp / "c.sqlite", codex_root=self.tmp / "codex",
                                    use_default_roots=False)
        ids = sorted(r.session_id for r in recs)
        self.assertEqual(ids, ["cx-1", "cx-2"])


# =============================================================================================
# U2: joiner 6-gate EXACT resolver
# =============================================================================================
from tokenblame import joiner as J  # noqa: E402

REPO = "/w/repo"
REPO2 = "/w/other"


def ev(tok, cwd=REPO, call=E0 + 100, res=E0 + 105, status="ok", kind=None, call_id="c"):
    return CommitEvidence(oid_token=tok, is_full_oid=len(tok) == 40,
                          evidence_kind=kind or ("full_oid" if len(tok) == 40 else "commit_stdout"),
                          evidence_cwd=cwd, call_epoch=call, result_epoch=res, agent_id=None,
                          call_id=call_id, status=status, reason="" if status == "ok" else "is_error")


def mk_session(sid, evs, start=E0, end=E0 + 3600, cwd=REPO, provider="claude"):
    r = SessionRecord(session_id=sid, provider=provider, model="claude-opus-5-5", status="MEASURED",
                      bucket_fidelity="4_bucket", day="2026-12-01", timestamp=_ts(end), epoch_sec=end, cwd=cwd)
    r.session_start_epoch = start
    r.session_end_epoch = end
    r.commit_evidence = list(evs)
    return r


def mk_ctx(commits, ambiguous=(), git_dirs=None, worktrees=None, temp_prefixes=None):
    """Pure in-memory context. commits: {oid: (repo_root, committer_epoch)}."""
    cmap = {o: {"repo_root": r, "committer_epoch": float(e)} for o, (r, e) in commits.items()}
    roots = {o: {r} for o, (r, _) in commits.items()}
    repo_roots = sorted({r for r, _ in commits.values()} | {REPO, REPO2}, key=len, reverse=True)
    wt = dict(worktrees or {})

    def resolve_repo(cwd):
        if not cwd:
            return None
        for w, r in wt.items():
            if cwd == w or cwd.startswith(w + "/"):
                return r
        for r in repo_roots:
            if cwd == r or cwd.startswith(r + "/"):
                return r
        return None

    def prefix_resolve(repo, tokens):
        out = {}
        for t in tokens:
            hits = [o for o, (r, _) in commits.items() if r == repo and o.startswith(t)]
            out[t] = hits[0] if len(hits) == 1 and (repo, t) not in ambiguous else None
        return out

    gd = dict(git_dirs or {})
    kw = {}
    if temp_prefixes is not None:
        kw["temp_prefixes"] = temp_prefixes
    return J.ExactContext(commits=cmap, oid_roots=roots, resolve_repo=resolve_repo,
                          prefix_resolve=prefix_resolve,
                          git_dirs=lambda p: gd.get(p, (p + "/.git", p + "/.git")), **kw)


def exact_map(sessions):
    return {o: s.session_id for s in sessions for o in s.exact_oids}


class U2Gates(unittest.TestCase):
    def test_fixed_temp_prefixes(self):
        self.assertEqual(J.TEMP_PATH_PREFIXES, ("/tmp/", "/private/tmp/", "/var/tmp/", "/private/var/tmp/",
                                                "/var/folders/", "/private/var/folders/"))
        self.assertEqual(J.EXACT_TRANSCRIPT_TIER, "EXACT_TRANSCRIPT_OID")
        self.assertEqual(J.attribution_for_tier("EXACT_TRANSCRIPT_OID"), "VERIFIED_OUTCOME")

    def test_single_claim_credited(self):
        s = mk_session("A", [ev(OID_A[:7])])
        other = mk_session("A", [])  # second record of the same session holds no evidence
        res = J.resolve_exact_v3([s, other], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(s.exact_oids, [OID_A])
        self.assertEqual(other.exact_oids, [])
        self.assertEqual(res["exact"], {OID_A: "A"})
        self.assertEqual(res["diag"]["outcomes"]["credited"], 1)
        self.assertTrue(res["diag"]["conservation"]["ok"])

    def test_gate1_temp(self):
        cases = [
            dict(repo="/private/var/folders/x/repo", cwd="/private/var/folders/x/repo"),
            dict(repo="/w/repo", cwd="/tmp/repo-clone"),
            dict(repo="/w/repo", cwd="/w/repo", gd={"/w/repo": ("/w/repo/.git", "/var/tmp/common.git")}),
            dict(repo="/w/repo", cwd="/w/repo", gd={"/w/repo": ("/PRIVATE/TMP/wt/.git", "/w/repo/.git")}),
            dict(repo="/TMP/Repo", cwd="/TMP/Repo"),
        ]
        for c in cases:
            with self.subTest(c=c):
                s = mk_session("A", [ev(OID_A[:7], cwd=c["cwd"])], cwd=c["cwd"])
                wt = {c["cwd"]: c["repo"]} if c["cwd"] != c["repo"] else None
                res = J.resolve_exact_v3([s], mk_ctx({OID_A: (c["repo"], E0 + 103)}, git_dirs=c.get("gd"),
                                                     worktrees=wt))
                self.assertEqual(res["exact"], {})
                self.assertEqual(res["diag"]["outcomes"]["temp_repo"], 1)

    def test_gate2_contest_and_malformed(self):
        s = mk_session("A", [ev(OID_A[:7], status="contest")])
        res = J.resolve_exact_v3([s], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["exact"], {})
        self.assertEqual(res["diag"]["outcomes"]["contest_only"], 1)
        bad = mk_session("B", [])
        bad.commit_evidence = [None, {"oid_token": OID_A}, "x"]  # type: ignore[list-item]
        res = J.resolve_exact_v3([bad], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["diag"]["outcomes"]["malformed"], 3)
        self.assertTrue(res["diag"]["conservation"]["ok"])

    def test_gate3_resolution(self):
        twin = OID_A[:7] + "f" * 33
        # repo-scoped prefix collision -> abstain
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7])])],
                                 mk_ctx({OID_A: (REPO, E0 + 103), twin: (REPO, E0 + 103)}))
        self.assertEqual(res["exact"], {})
        self.assertEqual(res["diag"]["outcomes"]["oid_ambiguous"], 1)
        # git object db reports the prefix ambiguous (e.g. with a tree/blob or an undiscovered commit)
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7])])],
                                 mk_ctx({OID_A: (REPO, E0 + 103)}, ambiguous={(REPO, OID_A[:7])}))
        self.assertEqual(res["exact"], {})
        # a colliding prefix in ANOTHER repo does not block (resolution is repo-scoped)
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7])])],
                                 mk_ctx({OID_A: (REPO, E0 + 103), twin: (REPO2, E0 + 103)}))
        self.assertEqual(res["exact"], {OID_A: "A"})
        # full OID not discovered -> missing
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_B)])], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["diag"]["outcomes"]["oid_missing"], 1)
        # full OID exact
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A)])], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["exact"], {OID_A: "A"})

    def test_gate4_repo_match(self):
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7], cwd=REPO2)], cwd=REPO2)],
                                 mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["exact"], {})
        self.assertEqual(res["diag"]["outcomes"]["repo_mismatch"], 1)
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7], cwd="/nowhere")], cwd="/nowhere")],
                                 mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["diag"]["outcomes"]["no_repo"], 1)
        # linked worktree of REPO resolves to REPO
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7], cwd="/lanes/wt1")], cwd="/lanes/wt1")],
                                 mk_ctx({OID_A: (REPO, E0 + 103)}, worktrees={"/lanes/wt1": REPO}))
        self.assertEqual(res["exact"], {OID_A: "A"})
        # evidence_cwd missing -> session cwd
        res = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7], cwd=None)])], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(res["exact"], {OID_A: "A"})

    def test_gate5_windows(self):
        ctx = lambda cep: mk_ctx({OID_A: (REPO, cep)})  # noqa: E731
        s = lambda: mk_session("A", [ev(OID_A[:7], call=0.0, res=0.0)], start=E0, end=E0 + 600)  # noqa: E731
        self.assertEqual(J.resolve_exact_v3([s()], ctx(E0 - 15))["exact"], {OID_A: "A"})
        self.assertEqual(J.resolve_exact_v3([s()], ctx(E0 + 615))["exact"], {OID_A: "A"})
        r = J.resolve_exact_v3([s()], ctx(E0 - 15.5))
        self.assertEqual((r["exact"], r["diag"]["outcomes"]["outside_lifetime"]), ({}, 1))
        self.assertEqual(J.resolve_exact_v3([s()], ctx(E0 + 615.5))["exact"], {})
        # call window: inside lifetime but before the call
        s2 = mk_session("A", [ev(OID_A[:7], call=E0 + 300, res=E0 + 310)], start=E0, end=E0 + 600)
        r = J.resolve_exact_v3([s2], ctx(E0 + 200))
        self.assertEqual((r["exact"], r["diag"]["outcomes"]["outside_call_window"]), ({}, 1))
        s3 = mk_session("A", [ev(OID_A[:7], call=E0 + 300, res=E0 + 310)], start=E0, end=E0 + 600)
        self.assertEqual(J.resolve_exact_v3([s3], ctx(E0 + 325))["exact"], {OID_A: "A"})
        # unknown lifetime fails closed
        s4 = mk_session("A", [ev(OID_A[:7])], start=0.0, end=0.0)
        self.assertEqual(J.resolve_exact_v3([s4], ctx(E0 + 103))["exact"], {})

    def test_gate6_uniqueness(self):
        a = mk_session("A", [ev(OID_A[:7])])
        b = mk_session("B", [ev(OID_A)])
        for order in ([a, b], [b, a]):
            for x in order:
                x.exact_oids = []
            r = J.resolve_exact_v3(order, mk_ctx({OID_A: (REPO, E0 + 103)}))
            self.assertEqual(r["exact"], {})
            self.assertEqual(r["diag"]["outcomes"]["vetoed_conflict"], 2)
            self.assertEqual(r["diag"]["vetoed_commits"], 1)
        # a failed (contest) claim by B still vetoes A
        r = J.resolve_exact_v3([mk_session("A", [ev(OID_A[:7])]), mk_session("B", [ev(OID_A[:7], status="contest")])],
                               mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(r["exact"], {})
        # parent + subagent records share one session id: one claimant
        p1 = mk_session("P", [ev(OID_A[:7], call_id="t1")])
        p2 = mk_session("P", [ev(OID_A[:7], call_id="t1", kind="git_operation")])
        r = J.resolve_exact_v3([p1, p2], mk_ctx({OID_A: (REPO, E0 + 103)}))
        self.assertEqual(r["exact"], {OID_A: "P"})


def _git(repo, *args, ep=None):
    env = dict(os.environ)
    env.pop("GIT_DIR", None)
    if ep is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{int(ep)} +0000"
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          env=env).stdout.strip()


def _mk_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Dev")
    _git(root, "config", "user.email", "dev@example.com")
    _git(root, "config", "commit.gpgsign", "false")
    return root


def _commit(root: Path, name: str, ep: float) -> str:
    (root / name).write_text(name, encoding="utf-8")
    _git(root, "add", name)
    _git(root, "commit", "-q", "-m", name, ep=ep)
    return _git(root, "rev-parse", "HEAD")


def _cdict(root: Path, oid: str, ep: float) -> dict:
    return {"oid": oid, "short_oid": oid[:8], "day": "2026-12-01", "epoch_sec": float(ep),
            "committer_epoch": float(ep), "clock_ts": _ts(ep), "lanes": ["Projects"], "repos": ["fx"],
            "repo_root": str(root), "subject": "x"}


@unittest.skipUnless(shutil.which("git"), "git required")
class U2GitBacked(_Tmp):
    def setUp(self):
        super().setUp()
        self.repo = _mk_repo(self.tmp / "repo")
        self.c1 = _commit(self.repo, "a.txt", E0 + 100)

    def test_prefix_resolve_cat_file(self):
        got = J._git_prefix_resolve(str(self.repo), [self.c1[:7], self.c1, "deadbee", "zzzzzzz"])
        self.assertEqual(got[self.c1[:7]], self.c1)
        self.assertEqual(got[self.c1], self.c1)
        self.assertIsNone(got["deadbee"])
        self.assertIsNone(got["zzzzzzz"])
        self.assertEqual(J._git_prefix_resolve(str(self.tmp / "nope"), [self.c1[:7]]), {self.c1[:7]: None})

    def test_git_dirs(self):
        gd, cd = J._git_dirs(str(self.repo))
        self.assertTrue(gd and cd)
        self.assertEqual(os.path.realpath(gd), os.path.realpath(str(self.repo / ".git")))
        self.assertEqual(J._git_dirs(str(self.tmp / "missing")), (None, None))

    def _ir(self, sessions, prov=None, **kw):
        return J.build_observatory_ir(
            sessions=sessions, commits=[_cdict(self.repo, self.c1, E0 + 100)], episodes=[],
            repo_map={str(self.repo): ("Projects", "fx")}, harvest_stats={}, provenance_records=prov or [],
            discover_repos=False, compute_survival=False, **kw)

    def _sess(self, sid="A", evs=None):
        s = mk_session(sid, [ev(self.c1[:7], cwd=str(self.repo), call=E0 + 95, res=E0 + 101)] if evs is None else evs,
                       cwd=str(self.repo))
        return s

    def test_integration_credited_when_not_temp(self):
        s = self._sess()
        with mock.patch.object(J, "TEMP_PATH_PREFIXES", ()):
            ir = self._ir([s])
        self.assertEqual(s.causality_tier, "EXACT_TRANSCRIPT_OID")
        self.assertEqual(s.attribution, "VERIFIED_OUTCOME")
        self.assertEqual(s.exact_oids, [self.c1])
        self.assertIn(self.c1, s.linked_oids)
        t = ir["totals"]
        self.assertEqual(t["commit_stage_counts"]["EXACT"], 1)
        self.assertEqual(t["causality_breakdown"]["EXACT_TRANSCRIPT_OID"], 1)
        d = t["transcript_attribution_diagnostics"]
        self.assertEqual(d["exact_commits"], 1)
        self.assertTrue(d["conservation"]["ok"], d["conservation"])

    def test_integration_temp_repo_excluded(self):
        s = self._sess()
        ir = self._ir([s])  # the fixture repo lives under the OS temp root
        if not J._under_temp(str(self.repo), J.TEMP_PATH_PREFIXES):
            self.skipTest("TMPDIR is not under a fixed temp prefix on this host")
        self.assertEqual(s.exact_oids, [])
        self.assertNotEqual(s.causality_tier, "EXACT_TRANSCRIPT_OID")
        d = ir["totals"]["transcript_attribution_diagnostics"]
        self.assertEqual(d["outcomes"]["temp_repo"], 1)
        self.assertEqual(ir["totals"]["commit_stage_counts"]["EXACT"], 0)

    def _receipt(self, sid, ep=E0 + 100):
        return {"schema": "gwl-commit-provenance/1.0", "epoch_sec": float(ep), "commit_oid": self.c1,
                "author_epoch": int(ep), "committer_epoch": int(ep), "repo_root": str(self.repo),
                "worktree_path": str(self.repo), "provider": "claude", "session_id": sid,
                "oid_source": "stdout_oid", "ambiguous": False}

    def test_hook_rows_are_hints_only(self):
        s = self._sess(evs=[])
        with mock.patch.object(J, "TEMP_PATH_PREFIXES", ()):
            ir = self._ir([s], prov=[self._receipt("A")])
        self.assertEqual(s.exact_oids, [])
        self.assertNotIn(s.causality_tier, ("EXACT_HOOK_OID", "EXACT_TRANSCRIPT_OID"))
        t = ir["totals"]
        self.assertEqual(t["commit_stage_counts"]["EXACT"], 0)
        self.assertEqual(t["commit_stage_counts"]["LEGACY_HOOK_EXACT"], 0)
        h = t["transcript_attribution_diagnostics"]["hints"]
        self.assertEqual((h["hook_rows_total"], h["hint_only"]), (1, 1))

    def test_legacy_receipt_fallback(self):
        s = self._sess(evs=[])
        with mock.patch.object(J, "TEMP_PATH_PREFIXES", ()):
            ir = self._ir([s], prov=[self._receipt("A")], legacy_receipt_fallback=True,
                          legacy_cutover_epoch=E0 + 1000)
        self.assertEqual(s.causality_tier, "EXACT_HOOK_OID")
        t = ir["totals"]
        self.assertEqual(t["commit_stage_counts"]["LEGACY_HOOK_EXACT"], 1)
        self.assertEqual(t["commit_stage_counts"]["EXACT"], 0)
        d = t["transcript_attribution_diagnostics"]
        self.assertEqual(d["legacy"]["legacy_hook_exact"], 1)
        self.assertTrue(d["conservation"]["ok"])
        # post-cutover receipts never qualify
        s2 = self._sess(evs=[])
        with mock.patch.object(J, "TEMP_PATH_PREFIXES", ()):
            ir = self._ir([s2], prov=[self._receipt("A", ep=E0 + 2000)], legacy_receipt_fallback=True,
                          legacy_cutover_epoch=E0 + 1000)
        self.assertEqual(ir["totals"]["commit_stage_counts"]["LEGACY_HOOK_EXACT"], 0)
        # temp-repo receipts never qualify (fixed prefixes in force)
        s3 = self._sess(evs=[])
        if J._under_temp(str(self.repo), J.TEMP_PATH_PREFIXES):
            ir = self._ir([s3], prov=[self._receipt("A")], legacy_receipt_fallback=True,
                          legacy_cutover_epoch=E0 + 1000)
            self.assertEqual(ir["totals"]["commit_stage_counts"]["LEGACY_HOOK_EXACT"], 0)

    def test_legacy_requires_cutover(self):
        with self.assertRaises(ValueError):
            self._ir([self._sess(evs=[])], legacy_receipt_fallback=True)

    def test_transcript_wins_over_legacy(self):
        a = self._sess("A")
        b = self._sess("B", evs=[])
        with mock.patch.object(J, "TEMP_PATH_PREFIXES", ()):
            ir = self._ir([a, b], prov=[self._receipt("B")], legacy_receipt_fallback=True,
                          legacy_cutover_epoch=E0 + 1000)
        self.assertEqual(a.causality_tier, "EXACT_TRANSCRIPT_OID")
        self.assertNotEqual(b.causality_tier, "EXACT_HOOK_OID")
        d = ir["totals"]["transcript_attribution_diagnostics"]
        self.assertEqual(d["hints"]["legacy_vs_transcript_conflict"], 1)
        self.assertEqual(d["legacy"]["legacy_hook_exact"], 0)
        self.assertEqual(ir["totals"]["commit_stage_counts"]["EXACT"], 1)


# =============================================================================================
# U3: seeded property tests P1-P6 (DESIGN_WRITER_V3 section 3)
# =============================================================================================
SEEDS = (1, 7, 42, 330, 2026)
CEP = E0 + 3.0  # committer epoch of the claimed commit: between call (T0) and result (T1)


def _hex40(rng):
    return "".join(rng.choice("0123456789abcdef") for _ in range(40))


def claude_commit_file(dirp: Path, sid: str, out: str, git_sha=None, cmd='git commit -m "x"', name=None, **kw):
    p = dirp / (name or f"{sid}.jsonl")
    write_jsonl(p, [cl_assistant(T0, "r1", "t1", cmd, session=sid),
                    cl_result(T1, "t1", out, session=sid, git_sha=git_sha, **kw)])
    return p


def exact_after(recs, ctx):
    J.resolve_exact_v3(recs, ctx)
    return exact_map(recs)


class P1Uniqueness(unittest.TestCase):
    """P1: over random multi-session / subagent schedules and permutations, every OID has <= 1 owner,
    the result is order-independent, and the build's commit_stage_counts['EXACT'] equals the unique owners."""

    def _world(self, rng):
        repos = [REPO, REPO2]
        commits = {}
        for _ in range(rng.randint(2, 6)):
            commits[_hex40(rng)] = (rng.choice(repos), E0 + rng.randint(0, 3000))
        oids = list(commits)
        sessions = []
        for i in range(rng.randint(1, 6)):
            sid = f"S{rng.randint(0, 3)}"  # repeated ids model subagents / per-model records of one session
            evs = []
            for _ in range(rng.randint(0, 4)):
                o = rng.choice(oids)
                tok = o if rng.random() < 0.5 else o[:rng.choice((7, 8, 10, 12))]
                cwd = commits[o][0] if rng.random() < 0.85 else rng.choice(repos)
                evs.append(ev(tok, cwd=cwd, call=0.0, res=0.0, status="ok" if rng.random() < 0.8 else "contest",
                              call_id=f"c{rng.randint(0, 9)}"))
            sessions.append(mk_session(sid, evs, start=E0 - rng.randint(0, 100), end=E0 + rng.randint(1000, 4000)))
        return commits, sessions

    def test_p1(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            for _ in range(60):
                commits, sessions = self._world(rng)
                ctx = mk_ctx(commits)
                r1 = J.resolve_exact_v3(sessions, ctx)
                owners = {}
                for s in sessions:
                    for o in s.exact_oids:
                        owners.setdefault(o, set()).add(s.session_id)
                self.assertTrue(all(len(v) == 1 for v in owners.values()), (seed, owners))
                self.assertEqual(set(owners), set(r1["exact"]))
                self.assertTrue(r1["diag"]["conservation"]["ok"])
                r2 = J.resolve_exact_v3(sessions[::-1], ctx)
                self.assertEqual(r1["exact"], r2["exact"])
                shuffled = sessions[:]
                rng.shuffle(shuffled)
                self.assertEqual(J.resolve_exact_v3(shuffled, ctx)["exact"], r1["exact"])

    def test_p1_build_stage_counts(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            for _ in range(8):
                commits, sessions = self._world(rng)
                cdicts = [{"oid": o, "short_oid": o[:8], "day": "2026-12-01", "epoch_sec": e, "committer_epoch": e,
                           "clock_ts": _ts(e), "lanes": ["Projects"], "repos": [Path(r).name], "repo_root": r,
                           "subject": "x"} for o, (r, e) in commits.items()]

                def fake_prefix(repo, toks, _c=commits):
                    out = {}
                    for t in toks:
                        h = [o for o, (rr, _) in _c.items() if rr == repo and o.startswith(t)]
                        out[t] = h[0] if len(h) == 1 else None
                    return out
                with mock.patch.object(J, "_git_prefix_resolve", fake_prefix):
                    ir = J.build_observatory_ir(
                        sessions=sessions, commits=cdicts, episodes=[],
                        repo_map={REPO: ("Projects", "repo"), REPO2: ("Projects", "other")}, harvest_stats={},
                        discover_repos=False, compute_survival=False)
                uniq = {o for s in sessions for o in s.exact_oids}
                t = ir["totals"]
                self.assertEqual(t["commit_stage_counts"]["EXACT"], len(uniq))
                self.assertEqual(t["transcript_attribution_diagnostics"]["exact_commits"], len(uniq))
                self.assertTrue(t["transcript_attribution_diagnostics"]["conservation"]["ok"],
                                t["transcript_attribution_diagnostics"]["conservation"])


class P2FailureNeverCredits(_Tmp):
    """P2: a failed Claude/Codex call never credits, whatever commit evidence is injected into it."""

    def test_p2_claude(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        variants = [
            dict(is_error=True, tur="Error: exit code 1"), dict(tur="Exit code 128"), dict(tur=[]), dict(tur=7),
            dict(tur=None), dict(interrupted=True), dict(timed_out=120000), dict(stderr="fatal: bad object"),
            dict(stderr="error: pathspec 'x' did not match"), dict(stderr="nothing to commit, working tree clean"),
        ]
        for seed in SEEDS:
            rng = random.Random(seed)
            for i in range(30):
                kw = dict(rng.choice(variants))
                inj = rng.choice(("branch", "full", "gitop", "all"))
                out = ""
                if inj in ("branch", "all"):
                    out += f"[main {OID_A[:7]}] x\n"
                if inj in ("full", "all"):
                    out += OID_A + "\n"
                gsha = OID_A[:7] if inj in ("gitop", "all") and kw.get("tur", "dict") == "dict" else None
                p = claude_commit_file(self.tmp, f"p2-{seed}-{i}", out, git_sha=gsha, **kw)
                recs = H.parse_claude_jsonl(p)
                self.assertEqual(ok_evidence(recs), [])
                self.assertEqual(exact_after(recs, ctx), {}, (seed, i, kw, inj))

    def test_p2_codex(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        base = [cx_meta(T0), cx_turn(T0)]
        for seed in SEEDS:
            rng = random.Random(seed)
            for i in range(30):
                code = rng.choice((1, 2, 126, 128, -1))
                payload = rng.choice((f"[main {OID_A[:7]}] x", OID_A, f"[main {OID_A[:7]}] x\n{OID_A}"))
                kind = rng.choice(("gen1", "gen2", "gen3", "gen3_other", "gen3_script", "gen3_gitfail", "gen3_noexit"))
                if kind == "gen1":
                    rows = [cx_fn_call(T0, "c1", "shell", {"command": ["bash", "-lc", "git commit -m x"]}),
                            cx_fn_out(T1, "c1", json.dumps({"output": payload, "metadata": {"exit_code": code}}))]
                elif kind == "gen2":
                    rows = [cx_fn_call(T0, "c1", "exec_command", {"cmd": "git commit -m x"}),
                            cx_fn_out(T1, "c1", f"Process exited with code {code}\nOutput:\n{payload}")]
                else:
                    items = {"gen3": [GEN3_HEADER, gen3_item(payload, code)],
                             "gen3_other": [GEN3_HEADER, gen3_item(payload), gen3_item("x", code)],
                             "gen3_script": ["Script error:\nTypeError\n", gen3_item(payload)],
                             "gen3_gitfail": [GEN3_HEADER, gen3_item(payload + "\nfatal: unable to write")],
                             "gen3_noexit": [GEN3_HEADER + payload]}[kind]
                    rows = [cx_exec_call(T0, "c1", js_exec("git commit -m x")), cx_exec_out(T1, "c1", items)]
                p = write_jsonl(self.tmp / f"rollout-p2-{seed}-{i}.jsonl", base + rows + [cx_tokens(T1)])
                recs = H.parse_codex_rollout(p)
                self.assertEqual(ok_evidence(recs), [], (seed, i, kind))
                self.assertEqual(exact_after(recs, ctx), {}, (seed, i, kind))


class P3MalformedNeverCredits(_Tmp):
    """P3: torn / malformed / wrong-typed input never raises, adds no EXACT, and never flips a rival 0 -> 1.

    The rival check mutates only bytes of A's transcript while A's commit token survives (a cut after the
    `[branch <hex>] x` text, U+2028/U+2029 injection, wrong-typed sibling fields): A's claim is then still a
    contest claim. A cut that removes the token is an absent claim, which is the purged-transcript case, so
    for those cuts only the "never raises / adds no EXACT" half is asserted."""

    def _a_bytes(self):
        a = self.tmp / "A.jsonl"
        claude_commit_file(self.tmp, "A", f"[main {OID_A[:7]}] x\n", name="A.jsonl")
        return a.read_bytes()

    def _b(self):
        return H.parse_claude_jsonl(claude_commit_file(self.tmp, "B", f"[main {OID_A[:7]}] x\n", name="B.jsonl"))

    def _parse_bytes(self, raw: bytes, name="Am.jsonl"):
        p = self.tmp / name
        p.write_bytes(raw)
        return H.parse_claude_jsonl(p)

    def test_p3_cuts(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        raw = self._a_bytes()
        tok_end = raw.index(f"[main {OID_A[:7]}] x".encode()) + len(f"[main {OID_A[:7]}] x")
        base_alone = len(exact_after(self._parse_bytes(raw), ctx))
        self.assertEqual(base_alone, 1)
        rng = random.Random(330)
        cuts = sorted(set([rng.randint(0, len(raw)) for _ in range(150)] + list(range(tok_end - 3, tok_end + 4))))
        for k in cuts:
            a = self._parse_bytes(raw[:k])  # must never raise
            self.assertLessEqual(len(exact_after(a, ctx)), base_alone)
            if k >= tok_end:
                b = self._b()
                self.assertEqual(exact_after(a + b, ctx), {}, k)  # rival B never flips 0 -> 1

    def test_p3_mid_utf8_and_junk(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        raw = self._a_bytes() + "é漢".encode("utf-8")[:-1] + b"\x00\xff{\"type\":"
        a = self._parse_bytes(raw)
        b = self._b()
        self.assertEqual(exact_after(a + b, ctx), {})
        self.assertLessEqual(len(exact_after(self._parse_bytes(raw), ctx)), 1)

    def test_p3_separators_and_wrong_types(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        mutations = {
            "u2028_in_command": lambda rows: rows[0]["message"]["content"][0]["input"].update(
                command='git commit -m "a b c"'),
            "u2028_in_stdout": lambda rows: rows[1]["toolUseResult"].update(stdout=f"[main {OID_A[:7]}] a b"),
            "tur_list": lambda rows: rows[1].update(toolUseResult=[]),
            "tur_int": lambda rows: rows[1].update(toolUseResult=123),
            "is_error_str": lambda rows: rows[1]["message"]["content"][0].update(is_error="yes"),
            "timestamp_list": lambda rows: rows[1].update(timestamp=[]),
            "source_list": lambda rows: rows[1].update(source=[]),
            "content_int": lambda rows: rows[1]["message"]["content"][0].update(content=123),
            "gitop_str": lambda rows: rows[1]["toolUseResult"].update(gitOperation="x"),
        }
        for name, mut in mutations.items():
            with self.subTest(name=name):
                rows = [cl_assistant(T0, "r1", "t1", 'git commit -m "x"', session="A"),
                        cl_result(T1, "t1", f"[main {OID_A[:7]}] x\n", session="A")]
                mut(rows)
                a = H.parse_claude_jsonl(write_jsonl(self.tmp / f"A-{name}.jsonl", rows))
                self.assertLessEqual(len(exact_after(a, ctx)), 1)
                if any(e.oid_token.startswith(OID_A[:7]) for e in all_evidence(a)):
                    self.assertEqual(exact_after(a + self._b(), ctx), {}, name)

    def test_p3_codex_wrong_types_and_truncated_zst(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        good = [cx_meta(T0, sid="A"), cx_turn(T0),
                cx_exec_call(T0, "c1", js_exec("git commit -m x")),
                cx_exec_out(T1, "c1", [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x")]), cx_tokens(T1)]
        bad_variants = [
            lambda r: r[3]["payload"].update(output=123),
            lambda r: r[0]["payload"].update(source=[]),
            lambda r: r[0]["payload"].update(git=[]),
            lambda r: r[2]["payload"].update(input=["git commit"]),
            lambda r: r[3]["payload"].update(output=[1, None, {"text": 5}]),
            lambda r: r[3].update(payload=[]),
        ]
        for i, mut in enumerate(bad_variants):
            rows = json.loads(json.dumps(good))
            mut(rows)
            recs = H.parse_codex_rollout(write_jsonl(self.tmp / f"rollout-w{i}.jsonl", rows))
            self.assertLessEqual(len(exact_after(recs, ctx)), 1)
        raw = b"\n".join(json.dumps(r).encode() for r in good) + b"\n"
        comp = zstd_compress(raw)
        rng = random.Random(42)
        for k in sorted(set(rng.randint(0, len(comp)) for _ in range(40))):
            p = self.tmp / f"rollout-t{k}.jsonl.zst"
            p.write_bytes(comp[:k])
            recs = H.parse_codex_rollout(p)  # never raises
            self.assertLessEqual(len(exact_after(recs, ctx)), 1)


class P4ReplayIdempotence(_Tmp):
    """P4: duplicated streaming chunks, replayed transcripts, warm vs cold cache and replayed hints give
    identical exact_oids, causality tiers and EXACT counts (f(X) == f(X u X))."""

    def test_p4_duplicate_lines(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        rows = [cl_assistant(T0, "r1", "t1", 'git commit -m "x"', session="A"),
                cl_result(T1, "t1", f"[main {OID_A[:7]}] x\n{OID_A}", session="A", git_sha=OID_A[:7])]
        once = H.parse_claude_jsonl(write_jsonl(self.tmp / "once.jsonl", rows))
        rng = random.Random(4)
        for n in (2, 3, 5):
            rep = [r for r in rows for _ in range(n)]
            rng.shuffle(rep)
            many = H.parse_claude_jsonl(write_jsonl(self.tmp / f"rep{n}.jsonl", rows + rep))
            self.assertEqual(sorted(e.to_dict()["oid_token"] for e in ok_evidence(once)),
                             sorted(e.to_dict()["oid_token"] for e in ok_evidence(many)))
            self.assertEqual(exact_after(once, ctx), exact_after(many, ctx))
        crow = [cx_meta(T0, sid="X"), cx_turn(T0), cx_exec_call(T0, "c1", js_exec("git commit -m x")),
                cx_exec_out(T1, "c1", [GEN3_HEADER, gen3_item(f"[main {OID_A[:7]}] x")]), cx_tokens(T1)]
        c1 = H.parse_codex_rollout(write_jsonl(self.tmp / "rollout-c1.jsonl", crow))
        c2 = H.parse_codex_rollout(write_jsonl(self.tmp / "rollout-c2.jsonl", crow + crow[2:4] * 3))
        self.assertEqual(exact_after(c1, ctx), exact_after(c2, ctx))
        self.assertEqual(exact_after(c1, ctx), {OID_A: "X"})

    def test_p4_cold_vs_warm_cache(self):
        root = self.tmp / "claude"
        claude_commit_file(root / "proj", "A", f"[main {OID_A[:7]}] x\n")
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        cache = self.tmp / "cache.sqlite"
        cold, st1 = H.harvest_all(cache_db=cache, claude_root=root, use_default_roots=False)
        warm, st2 = H.harvest_all(cache_db=cache, claude_root=root, use_default_roots=False)
        self.assertEqual((st1["cache_misses"], st2["cache_hits"]), (1, 1))
        self.assertEqual([r.commit_evidence for r in cold], [r.commit_evidence for r in warm])
        self.assertEqual([(r.session_start_epoch, r.session_end_epoch) for r in cold],
                         [(r.session_start_epoch, r.session_end_epoch) for r in warm])
        self.assertEqual(exact_after(cold, ctx), exact_after(warm, ctx))
        self.assertEqual(exact_after(warm, ctx), {OID_A: "A"})
        # purged source: the archived records still carry the evidence
        (root / "proj" / "A.jsonl").unlink()
        purged, st3 = H.harvest_all(cache_db=cache, claude_root=root, use_default_roots=False)
        self.assertEqual(st3["retained_purged_files"], 1)
        self.assertEqual(exact_after(purged, ctx), {OID_A: "A"})

    def test_p4_replayed_hints(self):
        cdict = {"oid": OID_A, "short_oid": OID_A[:8], "day": "2026-12-01", "epoch_sec": CEP, "committer_epoch": CEP,
                 "clock_ts": _ts(CEP), "lanes": ["Projects"], "repos": ["repo"], "repo_root": REPO, "subject": "x"}
        receipt = {"commit_oid": OID_A, "session_id": "B", "repo_root": REPO, "epoch_sec": CEP,
                   "oid_source": "stdout_oid", "ambiguous": False}

        def run(n):
            s = mk_session("A", [ev(OID_A, call=E0, res=E0 + 5)])
            ir = J.build_observatory_ir(sessions=[s], commits=[cdict], episodes=[], repo_map={REPO: ("Projects", "repo")},
                                        harvest_stats={}, provenance_records=[dict(receipt) for _ in range(n)],
                                        discover_repos=False, compute_survival=False)
            return s.exact_oids, s.causality_tier, ir["totals"]["commit_stage_counts"]["EXACT"]
        r1 = run(1)
        self.assertEqual(r1, ([OID_A], "EXACT_TRANSCRIPT_OID", 1))
        for n in (0, 2, 7):
            self.assertEqual(run(n), r1)


class P5TempRepoExclusion(unittest.TestCase):
    """P5: any of R / git_dir / git_common_dir / evidence_cwd under a fixed temp root (any case, nested,
    bare-worktree layouts) gives EXACT == 0."""

    def test_p5(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            for _ in range(80):
                pref = rng.choice(J.TEMP_PATH_PREFIXES)
                pref = "".join(ch.upper() if rng.random() < 0.3 else ch for ch in pref)
                tmp_path = pref + "/".join(f"d{rng.randint(0, 99)}" for _ in range(rng.randint(1, 4)))
                where = rng.choice(("repo", "git_dir", "common_dir", "cwd"))
                repo = tmp_path if where == "repo" else REPO
                cwd = tmp_path if where == "cwd" else repo
                gd = {repo: (tmp_path + "/.git" if where == "git_dir" else repo + "/.git",
                             tmp_path + "/bare.git" if where == "common_dir" else repo + "/.git")}
                wt = {cwd: repo} if cwd != repo else None
                s = mk_session("A", [ev(OID_A[:rng.choice((7, 12, 40))], cwd=cwd)], cwd=cwd)
                res = J.resolve_exact_v3([s], mk_ctx({OID_A: (repo, E0 + 103)}, git_dirs=gd, worktrees=wt))
                self.assertEqual(res["exact"], {}, (seed, where, tmp_path))
                self.assertEqual(s.exact_oids, [])
        # sanity: the same shapes outside temp roots are credited
        s = mk_session("A", [ev(OID_A[:7])])
        self.assertEqual(J.resolve_exact_v3([s], mk_ctx({OID_A: (REPO, E0 + 103)}))["exact"], {OID_A: "A"})


class P6ReadOnlyAndLifetime(_Tmp):
    """P6: an OID seen only in non-committing tools, or with a committer epoch outside
    [session_start - 15 s, session_end + 15 s], gives EXACT == 0."""

    READ_ONLY = ("git log -5", "git show HEAD", "cat out.txt", "git rev-parse HEAD", "git log --format=%H -3",
                 "git diff HEAD~1", "git status", "grep -r abc .", "git reflog", "git branch -v",
                 "git -C /w/repo log", "cd /w/repo && git show --stat", "echo '[main abc] x'", "git commit --dry-run")

    def test_p6_read_only(self):
        ctx = mk_ctx({OID_A: (REPO, CEP)})
        for seed in SEEDS:
            rng = random.Random(seed)
            for i in range(25):
                cmd = rng.choice(self.READ_ONLY)
                out = rng.choice((f"commit {OID_A}\nAuthor: x\n", f"[main {OID_A[:7]}] x\n", f"{OID_A}\n",
                                  f"{OID_A[:7]} x\n[main {OID_A[:7]}] y\n{OID_A}"))
                recs = H.parse_claude_jsonl(claude_commit_file(self.tmp, f"p6-{seed}-{i}", out, cmd=cmd))
                self.assertEqual(all_evidence(recs), [], cmd)
                self.assertEqual(exact_after(recs, ctx), {})
                crecs = H.parse_codex_rollout(write_jsonl(self.tmp / f"rollout-p6-{seed}-{i}.jsonl", [
                    cx_meta(T0), cx_turn(T0), cx_exec_call(T0, "c1", js_exec(cmd)),
                    cx_exec_out(T1, "c1", [GEN3_HEADER, gen3_item(out)]), cx_tokens(T1)]))
                self.assertEqual(all_evidence(crecs), [], cmd)

    def test_p6_lifetime(self):
        for seed in SEEDS:
            rng = random.Random(seed)
            for _ in range(80):
                start = E0 + rng.randint(-5000, 5000)
                end = start + rng.randint(0, 20000)
                inside = rng.random() < 0.5
                if inside:
                    cep = rng.uniform(start - 15, end + 15)
                else:
                    cep = rng.choice((rng.uniform(start - 50000, start - 15.01), rng.uniform(end + 15.01, end + 50000)))
                s = mk_session("A", [ev(OID_A[:7], call=0.0, res=0.0)], start=start, end=end)
                got = J.resolve_exact_v3([s], mk_ctx({OID_A: (REPO, cep)}))["exact"]
                self.assertEqual(got, {OID_A: "A"} if inside else {}, (seed, start, end, cep))


class U2CliEntryPoint(_Tmp):
    """The fixed U4 entry point: read-only harvest + join into a scratch dir, never the default data dir."""

    def test_refuses_default_dir_and_requires_cutover(self):
        from tokenblame import cli
        with self.assertRaises(ValueError):
            cli.attribution_v3_command(cli.DEFAULT_OUT_DIR)
        with self.assertRaises(ValueError):
            cli.attribution_v3_command(cli.DEFAULT_OUT_DIR / "sub")
        with self.assertRaises(ValueError):
            cli.attribution_v3_command(self.tmp / "o", legacy_receipt_fallback=True)
        self.assertEqual(cli.parse_cutover("2026-12-13T00:00:00+08:00"), 1797091200.0)
        self.assertEqual(cli.parse_cutover("1797091200"), 1797091200.0)
        with self.assertRaises(ValueError):
            cli.parse_cutover("2026-12-13T00:00:00")
        self.assertEqual(cli.main(["attribution-v3", "--out-dir", str(self.tmp / "o2"), "--legacy-receipt-fallback"]), 2)

    def test_writes_outputs(self):
        from tokenblame import cli
        s = mk_session("A", [ev(OID_A, call=E0, res=E0 + 5)])
        cdict = {"oid": OID_A, "short_oid": OID_A[:8], "day": "2026-12-01", "epoch_sec": CEP, "committer_epoch": CEP,
                 "clock_ts": _ts(CEP), "lanes": ["Projects"], "repos": ["repo"], "repo_root": REPO, "subject": "x"}

        def offline(**kw):
            return J.build_observatory_ir(**{**kw, "commits": [cdict], "repo_map": {REPO: ("Projects", "repo")},
                                             "discover_repos": False})
        with mock.patch.object(cli, "harvest_all", return_value=([s], {"cache_hits": 0})), \
                mock.patch.object(cli, "build_observatory_ir", side_effect=offline):
            res = cli.attribution_v3_command(self.tmp / "out")
        rows = [json.loads(x) for x in Path(res["exact_path"]).read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(r["commit_oid"], r["tier"], r["session_id"]) for r in rows],
                         [(OID_A, "EXACT_TRANSCRIPT_OID", "A")])
        d = json.loads(Path(res["diagnostics_path"]).read_text(encoding="utf-8"))
        self.assertEqual(d["commit_stage_counts"]["EXACT"], 1)
        self.assertEqual(d["by_provider"]["claude"]["exact_commits"], 1)
        self.assertTrue(d["transcript_attribution_diagnostics"]["conservation"]["ok"])
        self.assertEqual(sorted(p.name for p in (self.tmp / "out").iterdir() if not p.name.startswith("harvest_cache")),
                         ["attribution_v3_diagnostics.json", "exact_v3.jsonl"])


if __name__ == "__main__":
    unittest.main()
