"""v2.4 fix round 1 (item 302): each test reproduces one claim of the cross-family review (2026-12-11) and was
red before its fix. F1 shareable model ids, F2 SQLite read-only snapshot, F3 per-session OpenCode counters,
F4/F5 RETRY_LOOP misses and false flags, F7 Claude effort suffixes. (F6 is in test_v24.py.)"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tokenblame import telemetry  # noqa: E402
from tokenblame.harvesters import parse_claude_jsonl, parse_codex_rollout, parse_opencode_db  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.redact import build_shareable_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_model_pricing  # noqa: E402

T0 = 1796864400000  # 2026-12-10T01:00:00Z in ms


def _oc_db(path: Path, sessions: dict[str, list[str]], model_id: str = "gemini-4-carbon", wal: bool = True) -> None:
    """OpenCode store: one assistant message per status in `sessions[sid]`, each with one `shell` pytest call."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, directory TEXT, "
                 "title TEXT, time_created INTEGER, time_updated INTEGER)")
    conn.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, seq INTEGER, "
                 "time_created INTEGER, time_updated INTEGER, data TEXT)")
    conn.execute("CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT, "
                 "call_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
    for sid, statuses in sessions.items():
        _oc_add_session(conn, sid, statuses, model_id)
    conn.commit()
    conn.close()


def _oc_add_session(conn: sqlite3.Connection, sid: str, statuses: list[str], model_id: str = "gemini-4-carbon"):
    conn.execute("INSERT INTO session_v2 VALUES (?,'p','', '/home/dev/projects/app','t',?,?)", (sid, T0, T0))
    for i, st in enumerate(statuses):
        mid = f"{sid}-m{i}"
        data = {"model": {"id": model_id, "providerID": "local"},
                "tokens": {"input": 100, "output": 20, "reasoning": 0, "cache": {"read": 400, "write": 0}},
                "time": {"created": T0 + i * 1000}}
        conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                     (mid, sid, "assistant", i + 1, T0 + i * 1000, T0 + i * 1000, json.dumps(data)))
        part = {"type": "tool", "id": f"{mid}-c", "name": "shell",
                "state": {"status": st, "input": {"command": "pytest -q tests"},
                          "output": f"run {i}"}}
        conn.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
                     (mid, sid, 0, "tool", f"{mid}-c", T0, T0, json.dumps(part)))


def _listing(d: Path) -> list[str]:
    return sorted(p.name for p in d.iterdir())


def _wal_only_session_db(td: str) -> Path:
    """A WAL store whose session `ses_wal` exists only in `opencode.db-wal`, with no `-shm` beside it (the state a
    writer leaves when it exits without cleanup, or a copied DB + WAL pair)."""
    src = Path(td) / "src" / "opencode.db"
    _oc_db(src, {"ses_base": ["completed"]})
    w = sqlite3.connect(str(src))
    w.execute("PRAGMA wal_autocheckpoint=0")
    _oc_add_session(w, "ses_wal", ["completed", "completed"])
    w.commit()
    db_bytes, wal_bytes = src.read_bytes(), src.with_name(src.name + "-wal").read_bytes()
    w.close()
    dst = Path(td) / "store" / "opencode.db"
    dst.parent.mkdir()
    dst.write_bytes(db_bytes)
    dst.with_name(dst.name + "-wal").write_bytes(wal_bytes)
    return dst


# ---------------------------------------------------------------- F2: never create or modify a file next to the DB
class TestSqliteSnapshotRead(unittest.TestCase):
    def test_wal_without_shm_creates_no_sibling_and_reads_the_wal(self):
        # F2.1: under plain mode=ro, SQLite created `opencode.db-shm` next to the store.
        with tempfile.TemporaryDirectory() as td:
            db = _wal_only_session_db(td)
            before = _listing(db.parent)
            self.assertEqual(before, ["opencode.db", "opencode.db-wal"])
            recs = parse_opencode_db(db)
            self.assertEqual(_listing(db.parent), before)
        self.assertIn("ses_wal", {r.session_id for r in recs})

    def test_wal_without_shm_in_a_read_only_directory_still_reads(self):
        # F2.1: with the directory read-only the open failed and parse_opencode_db returned [].
        with tempfile.TemporaryDirectory() as td:
            db = _wal_only_session_db(td)
            os.chmod(db.parent, 0o555)
            try:
                recs = parse_opencode_db(db)
            finally:
                os.chmod(db.parent, 0o755)
        self.assertEqual({r.session_id for r in recs}, {"ses_base", "ses_wal"})

    def test_a_wal_that_appears_after_the_check_is_not_ignored(self):
        # F2.2: the old opener chose immutable=1 when `-wal` did not exist at check time; a WAL that appeared before
        # connect was then ignored. Emulated by making the first `-wal` existence check answer "absent".
        with tempfile.TemporaryDirectory() as td:
            db = _wal_only_session_db(td)
            real_exists = Path.exists
            first = {"done": False}

            def racy_exists(self_path, *a, **kw):
                if str(self_path).endswith("-wal") and not first["done"]:
                    first["done"] = True
                    return False
                return real_exists(self_path, *a, **kw)

            with mock.patch.object(Path, "exists", racy_exists):
                recs = parse_opencode_db(db)
            self.assertTrue(first["done"])
        self.assertIn("ses_wal", {r.session_id for r in recs})


# ---------------------------------------------------------------- F3: OpenCode counters are per session
class TestOpenCodeCountersPerSession(unittest.TestCase):
    def test_one_sessions_errors_do_not_stamp_another(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            _oc_db(db, {"ses_a": ["error"] * 5, "ses_b": ["completed"] * 5})
            recs = {r.session_id: r for r in parse_opencode_db(db)}
        a, b = recs["ses_a"].forensics, recs["ses_b"].forensics
        self.assertEqual(a.get("tool_errors"), {"shell:pytest": 5})
        self.assertNotIn("tool_errors", b)
        self.assertNotEqual(b.get("loop_kind"), "failure", b.get("loop_warning"))
        self.assertEqual(b["loop_outcomes"]["observed_error"], 0)


# ---------------------------------------------------------------- F1: shareable model ids carry no path
class TestShareableModelIds(unittest.TestCase):
    def test_a_path_or_url_model_id_is_scrubbed(self):
        leaky = ("/Users/alice/models/qwen3-coder.gguf", "http://build-host-7/v1/model", "~/models/alice-q4.gguf")
        sessions = []
        for i, m in enumerate(leaky + ("claude-opus-5-5",)):
            s = SessionRecord(session_id=f"s{i}", provider="opencode", model=m, status="MEASURED",
                              bucket_fidelity="4_bucket", day="2026-12-10", timestamp="2026-12-10T01:00:00+00:00",
                              epoch_sec=1796864400.0, cwd="/home/dev/projects/app", request_count=4)
            s.buckets = TokenBuckets(uncached_input=1000, cached_read=5000, visible_output=40_000)
            s.forensics = {"turns": 4, "max_streak": 1, "max_repeat": 1, "tool_counts": {}, "top_spikes": [],
                           "loop_warning": None,
                           "retry_window": {"fired": True, "kind": "burst", "label": "Bash:pytest", "count": 9,
                                            "reason": "burst"}}
            sessions.append(s)
        ir = build_observatory_ir(sessions=sessions, commits=[], episodes=[], repo_map={}, harvest_stats={},
                                  discover_repos=False)
        self.assertIn("/Users/alice/models/qwen3-coder.gguf", json.dumps(ir))  # the private IR keeps the id
        sh = build_shareable_ir(ir)
        blobs = {"ir": json.dumps(sh), "html": render_observatory_html(sh)}
        for name, text in blobs.items():
            for needle in ("/Users/", "alice", "build-host-7", "~/models", "http://"):
                self.assertNotIn(needle, text, f"{needle} leaked into the shareable {name}")
        self.assertIn("claude-opus-5-5", blobs["ir"])  # a plain model id is kept
        self.assertEqual(len({m["model"] for m in sh["models"]}), 4)  # distinct ids stay distinct


# ---------------------------------------------------------------- F7: Claude effort suffixes
class TestClaudeEffortSuffixes(unittest.TestCase):
    def test_every_effort_suffix_maps_to_the_base_id(self):
        base = resolve_model_pricing("claude-fable-5-2")
        self.assertEqual(base[1], "alias_estimated")
        for sfx in ("max", "minimal", "default", "low", "xhigh"):
            with self.subTest(sfx=sfx):
                self.assertEqual(resolve_model_pricing(f"claude-fable-5-2-{sfx}"), base)
        # `-fast` in either order with an effort suffix is fast mode on the base id
        fast = resolve_model_pricing("claude-fable-5-2-fast")
        self.assertEqual(fast[0], tuple(2.0 * x for x in base[0]))
        for sfx in ("fast-high", "high-fast", "max-fast", "fast-max"):
            with self.subTest(sfx=sfx):
                self.assertEqual(resolve_model_pricing(f"claude-fable-5-2-{sfx}"), fast)


# ---------------------------------------------------------------- F4: tight loops must fire
def _call(lbl, cmd, res, oc="unknown"):
    return [(lbl, cmd, res, oc)]


class TestRetryLoopMisses(unittest.TestCase):
    def test_one_early_edit_does_not_hide_a_stuck_burst(self):
        # F4.1: an Edit at turn 0 counted as progress for every window that still contained it.
        stuck = [_call("Bash:pytest", "pytest -x", "same_err")] * 15
        r = telemetry.detect_retry_loop([_call("Edit", "f1", "ok", "success")] + stuck)
        self.assertTrue(r["fired"], r)
        self.assertEqual((r["kind"], r["label"]), ("burst", "Bash:pytest"))
        # one edit every 15 turns, then 14 identical stuck turns, repeated
        seq = ([_call("Edit", "f1", "ok", "success")] + [_call("Bash:pytest", "pytest -x", "same_err")] * 14) * 3
        self.assertTrue(telemetry.detect_retry_loop(seq)["fired"])

    def test_codex_failures_that_differ_only_by_timing_fire(self):
        # F4.2: Codex outputs carry `Wall time` and pytest durations, so each result hashed differently.
        rows = [{"type": "session_meta", "timestamp": "2026-12-10T01:00:00Z",
                 "payload": {"id": "codex-loop", "cwd": "/home/dev/projects/app"}},
                {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": "/home/dev/projects/app"}}]
        for i in range(12):
            text = (f"Wall time: 0.{10 + i:02d} seconds\nOutput:\nFAILED tests/test_a.py::test_x - assert 1 == 2\n"
                    f"1 failed in 0.{10 + i}s at 2026-12-10T01:00:{i:02d}Z")
            rows += [
                {"type": "response_item", "payload": {"type": "function_call", "name": "shell_command",
                                                      "call_id": f"c{i}",
                                                      "arguments": json.dumps({"command": "pytest -q"})}},
                {"type": "response_item", "payload": {"type": "function_call_output", "call_id": f"c{i}",
                                                      "output": [{"type": "input_text", "text": text}]}},
                {"type": "event_msg", "timestamp": f"2026-12-10T01:00:{i:02d}Z",
                 "payload": {"type": "token_count", "info": {
                     "total_token_usage": {"input_tokens": 100 * (i + 1), "output_tokens": 50 * (i + 1)},
                     "last_token_usage": {"input_tokens": 100, "output_tokens": 50}}}},
            ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "rollout.jsonl"
            p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            rec = parse_codex_rollout(p)[0]
        rw = rec.forensics["retry_window"]
        self.assertTrue(rw["fired"], rw)
        self.assertTrue(str(rec.forensics.get("loop_warning") or "").startswith("RETRY_LOOP("))
        # what a different result looks like is still progress: a changing count of failures
        polls = [_call("Bash:pytest", "pytest -q", f"{n} failed") for n in range(12, 0, -1)]
        self.assertFalse(telemetry.detect_retry_loop(polls)["fired"])


# ---------------------------------------------------------------- F5: healthy sessions must not fire
def _claude(i: int, tool: dict, sid: str = "s-1") -> str:
    return json.dumps({
        "sessionId": sid, "requestId": f"req-{i}", "uuid": f"u-{i}", "timestamp": f"2026-12-10T01:{i // 60:02d}:{i % 60:02d}Z",
        "cwd": "/home/dev/projects/app", "message": {
            "model": "claude-opus-5-5", "content": [tool],
            "usage": {"input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 300}}})


def _result(tid: str, content: str, is_error=None) -> str:
    blk = {"type": "tool_result", "tool_use_id": tid, "content": content}
    if is_error is not None:
        blk["is_error"] = is_error
    return json.dumps({"sessionId": "s-1", "timestamp": "2026-12-10T01:00:00Z",
                       "message": {"role": "user", "content": [blk]}})


class TestRetryLoopFalseFlags(unittest.TestCase):
    def test_tdd_red_green_cycles_are_not_a_loop(self):
        # F5.1: five failing runs, each after an edit, fired "5 consecutive Bash:pytest failures".
        for same_cmd in (False, True):
            with self.subTest(same_cmd=same_cmd):
                turns = []
                for i in range(5):
                    cmd = "pytest" if same_cmd else f"pytest test_{i}.py"
                    turns += [_call("Edit", f"f{i}", "ok", "success"), _call("Bash:pytest", cmd, f"red {i}", "error")]
                turns += [_call("Edit", "f9", "ok", "success"), _call("Bash:pytest", "pytest", "green", "success")]
                r = telemetry.detect_retry_loop(turns)
                self.assertFalse(r["fired"], r)

    def test_claude_read_only_review_is_not_a_loop(self):
        # F5.2: Claude omits `is_error` on successful non-Bash results, which counted as "unknown", so re-reading
        # one spec slice 8 times among other reads fired "burst Read (same command) in 8/16 turns".
        lines = []
        for i in range(16):
            if i % 2 == 0:
                inp = {"file_path": "/repo/SPEC.md", "offset": 1, "limit": 50}
                body = "spec slice"
            else:
                inp = {"file_path": f"/repo/src/mod_{i}.py"}
                body = f"module {i}"
            lines.append(_claude(i, {"type": "tool_use", "id": f"t{i}", "name": "Read", "input": inp}))
            lines.append(_result(f"t{i}", body))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "review.jsonl"
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rec = parse_claude_jsonl(p)[0]
        self.assertFalse(rec.forensics["retry_window"]["fired"], rec.forensics["retry_window"])
        # observed successes now reach the whole-session classifier: ITERATION_LOOP (a productive-repeat badge) is
        # allowed, a retry or failure label is not
        lw = str(rec.forensics.get("loop_warning") or "")
        self.assertFalse(lw.startswith(("RETRY_LOOP(", "FAILURE_LOOP(")), lw)

    def test_claude_scattered_errors_between_successes_are_not_consecutive(self):
        # F5.2: a success without `is_error` did not reset the failure run of that tool.
        lines = []
        for i in range(10):
            fail = i % 2 == 0
            lines.append(_claude(i, {"type": "tool_use", "id": f"t{i}", "name": "Read",
                                     "input": {"file_path": f"/repo/{'gone' if fail else 'ok'}_{i}.md"}}))
            lines.append(_result(f"t{i}", "File does not exist." if fail else "text", is_error=True if fail else None))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "scatter.jsonl"
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rec = parse_claude_jsonl(p)[0]
        rw = rec.forensics["retry_window"]
        self.assertFalse(rw["fired"], rw)
        self.assertEqual(rw["max_consecutive_failures"], 1)

    def test_a_real_loop_still_fires_after_the_fixes(self):
        # Guard for the fixes above: the same failing command with no edit between still fires.
        lines = []
        for i in range(9):
            lines.append(_claude(i, {"type": "tool_use", "id": f"t{i}", "name": "Bash",
                                     "input": {"command": "pytest -x"}}))
            lines.append(_result(f"t{i}", "1 failed", is_error=True))
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "loop.jsonl"
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rec = parse_claude_jsonl(p)[0]
        self.assertTrue(rec.forensics["retry_window"]["fired"])


if __name__ == "__main__":
    unittest.main()
