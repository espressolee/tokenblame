"""v2.4 (item 302): control-plane bucket and built-in default roots, windowed RETRY_LOOP, the read-only OpenCode
provider and alias/estimated rate-card rows, and the telemetry cards in the dashboard."""
from __future__ import annotations

import contextlib
import getpass
import hashlib
import io
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tokenblame import config  # noqa: E402
from tokenblame import cli  # noqa: E402
from tokenblame.columns import gate_dwell_share  # noqa: E402
from tokenblame.harvesters import harvest_all, parse_claude_jsonl  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.render import render_observatory_html  # noqa: E402
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_model_pricing  # noqa: E402
from tokenblame import telemetry  # noqa: E402
from tokenblame.telemetry import loop_inflation  # noqa: E402


def detect_retry_loop(*a, **kw):  # new in v2.4; looked up at call time so each change shows its own red
    return telemetry.detect_retry_loop(*a, **kw)

TB_VARS = ("TOKENBLAME_CONTROL_PLANE_PATHS", "TOKENBLAME_RESULT_ROOTS", "TOKENBLAME_WB_ROOT",
           "TOKENBLAME_REPORT_COMMAND", "TOKENBLAME_PROTECTIVE_PATHS", "TOKENBLAME_PROTECTIVE_TOKENS")


def _spellings(value: str) -> set[bytes]:
    """`value` as raw UTF-8 and as written inside a JSON string (a `\\` doubled, as in a Windows path)."""
    return {value.encode("utf-8"), json.dumps(value)[1:-1].encode("utf-8")}


@contextlib.contextmanager
def fake_home(td: str, **env: str):
    """HOME and USERPROFILE (so Path.home() and `~`, on POSIX and Windows) point at `td`; every TOKENBLAME_*
    setting is unset unless given."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("TOKENBLAME_")}
    clean.update({"HOME": td, "USERPROFILE": td, "TOKENBLAME_TZ": "UTC", **env})
    with mock.patch.dict(os.environ, clean, clear=True):
        yield Path(td)


def _session(cwd: str, out: int = 40_000, model: str = "claude-opus-5-5", sid: str = "s1") -> SessionRecord:
    s = SessionRecord(session_id=sid, provider="claude", model=model, status="MEASURED",
                      bucket_fidelity="4_bucket", day="2026-12-10", timestamp="2026-12-10T01:00:00+00:00",
                      epoch_sec=1796864400.0, cwd=cwd, request_count=4)
    s.buckets = TokenBuckets(uncached_input=1000, cached_read=5000, visible_output=out)
    return s


def _claude_line(i: int, cwd: str, tool: dict | None = None, branch: str = "main", sid: str = "s-1") -> str:
    content = [tool] if tool else [{"type": "text", "text": "ok"}]
    return json.dumps({
        "sessionId": sid, "requestId": f"req-{i}", "uuid": f"u-{i}",
        "timestamp": f"2026-12-10T{(i // 3600) % 24:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
        "cwd": cwd, "gitBranch": branch,
        "message": {"model": "claude-opus-5-5", "content": content,
                    "usage": {"input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 30_000}},
    })


def _tool_result(i: int, tid: str, is_error: bool, sid: str = "s-1") -> str:
    return json.dumps({"sessionId": sid, "timestamp": f"2026-12-10T00:00:{i % 60:02d}Z",
                       "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid,
                                                                "is_error": is_error, "content": "x"}]}})


def _bash(i: int, cmd: str) -> dict:
    return {"type": "tool_use", "id": f"t-{i}", "name": "Bash", "input": {"command": cmd}}


# ---------------------------------------------------------------- 1. control plane + env-only roots
# Owner decision 2026-12-11 (item 302 fix round 1): the three settings are environment-variable only. Directories
# that a built-in fallback once read (an agent bots directory, a results-lane pattern, a handoff board) activate
# nothing while the variable is unset.
_ONCE_DEFAULT_DIRS = ((".orca", "bots", "bot-a"), ("lanes", "results-20261211"),
                      ("projects", "research-workbench", "board", "handoff"))


def _handoff_rows(hdir: Path) -> None:
    rows = [{"id": "1", "event": "open", "at": "2026-12-10T00:00:00+00:00"},
            {"id": "1", "event": "blocked", "at": "2026-12-10T01:00:00+00:00"},
            {"id": "1", "event": "claim", "at": "2026-12-10T03:00:00+00:00"},
            {"id": "1", "event": "done", "at": "2026-12-10T04:00:00+00:00"}]
    hdir.mkdir(parents=True, exist_ok=True)
    (hdir / "line.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class TestControlPlaneAndEnvOnlyRoots(unittest.TestCase):
    def test_no_built_in_fallback_even_when_the_directories_exist(self):
        with tempfile.TemporaryDirectory() as td, fake_home(td) as home:
            for parts in _ONCE_DEFAULT_DIRS:
                home.joinpath(*parts).mkdir(parents=True)
            _handoff_rows(home.joinpath(*_ONCE_DEFAULT_DIRS[2]))
            self.assertEqual(config.control_plane_paths(), [])
            self.assertEqual(config.result_roots(), [])
            self.assertIsNone(config.wb_root())
            self.assertIsNone(cli.resolve_wb_root(None))
            self.assertIsNone(gate_dwell_share(cli.resolve_wb_root(None))["gate_dwell_share"])
        for name in ("DEFAULT_CONTROL_PLANE_PARTS", "DEFAULT_RESULT_ROOT_PARTS", "DEFAULT_WB_HANDOFF_PARTS",
                     "default_control_plane_paths", "default_result_roots", "default_wb_root"):
            self.assertFalse(hasattr(config, name), name)

    def test_each_variable_still_works_and_none_turns_it_off(self):
        with tempfile.TemporaryDirectory() as td, fake_home(
                td, TOKENBLAME_CONTROL_PLANE_PATHS="/srv/agents/*", TOKENBLAME_RESULT_ROOTS="~/work/results-*",
                TOKENBLAME_WB_ROOT=str(Path(td) / "board-root" / "board" / "handoff")) as home:
            self.assertEqual(config.control_plane_paths(), ["/srv/agents/*"])
            self.assertEqual(config.result_roots(), [str(home / "work" / "results-*")])
            # a handoff directory is read as its board root, not as `<it>/board/handoff`
            self.assertEqual(config.wb_root(), home / "board-root")
            self.assertEqual(cli.resolve_wb_root(None), home / "board-root")
            self.assertEqual(cli.resolve_wb_root(home / "x" / "board" / "handoff"), home / "x")
        with tempfile.TemporaryDirectory() as td, fake_home(
                td, TOKENBLAME_CONTROL_PLANE_PATHS="none", TOKENBLAME_RESULT_ROOTS="NONE", TOKENBLAME_WB_ROOT="none"):
            self.assertEqual(config.control_plane_paths(), [])
            self.assertEqual(config.result_roots(), [])
            self.assertIsNone(config.wb_root())

    def test_gate_dwell_is_measured_from_the_configured_board(self):
        with tempfile.TemporaryDirectory() as td, fake_home(td, TOKENBLAME_WB_ROOT=str(Path(td) / "wb")) as home:
            _handoff_rows(home / "wb" / "board" / "handoff")
            gd = gate_dwell_share(cli.resolve_wb_root(None))
            self.assertAlmostEqual(gd["gate_dwell_share"], 0.5)

    def test_wb_root_none_is_off_not_a_relative_path(self):
        # Review F6 (2026-12-11): TOKENBLAME_WB_ROOT=none resolved to Path('none'), so ./none/board/handoff in the
        # working directory was read as the board.
        with tempfile.TemporaryDirectory() as td, fake_home(td, TOKENBLAME_WB_ROOT="none"):
            _handoff_rows(Path(td) / "none" / "board" / "handoff")
            old = os.getcwd()
            os.chdir(td)
            try:
                self.assertIsNone(cli.resolve_wb_root(None))
                self.assertIsNone(gate_dwell_share(cli.resolve_wb_root(None))["gate_dwell_share"])
            finally:
                os.chdir(old)

    def test_build_reads_wb_root_from_the_environment_at_call_time(self):
        # Review F6: DEFAULT_WB_ROOT was read once at import, so a later TOKENBLAME_WB_ROOT (or `none`) was ignored.
        for value, expect in (("wb", "wb"), ("none", None)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td, fake_home(
                    td, TOKENBLAME_WB_ROOT=str(Path(td) / value) if value != "none" else value) as home:
                _handoff_rows(home / "wb" / "board" / "handoff")
                with mock.patch.object(cli, "load_wb_handoffs", return_value=[]) as spy:
                    cli.build_command(out_dir=home / "out", extra_scan_roots=[])
                self.assertEqual(spy.call_args[0][0], home / expect if expect else None)

    def test_control_plane_session_leaves_the_high_burn_queue(self):
        with tempfile.TemporaryDirectory() as td, fake_home(
                td, TOKENBLAME_CONTROL_PLANE_PATHS=str(Path(td) / "agents" / "*")) as home:
            bots = home / "agents" / "bot-a"
            bots.mkdir(parents=True)
            app = home / "projects" / "app"
            repo_map = {str(bots): ("Projects", "bot-a"), str(app): ("Projects", "app")}
            ir = build_observatory_ir(
                sessions=[_session(str(bots), sid="ctl"), _session(str(app), sid="app")], commits=[], episodes=[],
                repo_map=repo_map, harvest_stats={}, discover_repos=False)
        ab = ir["totals"]["attribution_breakdown"]
        self.assertEqual(ab["CONTROL_PLANE"]["sessions"], 1)
        self.assertEqual(ab["HIGH_BURN_NO_COMMIT"]["sessions"], 1)
        self.assertEqual([b["session_id"] for b in ir["futile_burn"]], ["app"])
        html = render_observatory_html(ir)
        self.assertIn("Control-Plane / Orchestration", html)

    def test_shareable_build_has_no_local_path_user_or_host(self):
        real_home = os.path.expanduser("~")
        canaries = {"home": real_home, "user": getpass.getuser(), "host": socket.gethostname(),
                    "host_short": socket.gethostname().split(".")[0]}
        canaries = {k: v for k, v in canaries.items() if v and len(v) >= 4}
        self.assertIn("home", canaries)
        with tempfile.TemporaryDirectory() as td, fake_home(
                td, TOKENBLAME_CONTROL_PLANE_PATHS=str(Path(td) / "agents" / "*")) as home:
            planted = f"{real_home}/projects/{canaries.get('user', 'u')}-{canaries.get('host_short', 'h')}-svc"
            bots = home / "agents" / canaries.get("user", "bot")
            bots.mkdir(parents=True)
            cdir = home / ".claude" / "projects" / "p"
            cdir.mkdir(parents=True)
            lines = [_claude_line(i, planted, _bash(i, f"git -C {planted} status"),
                                  branch=f"{canaries.get('user', 'u')}/{canaries.get('host', 'h')}") for i in range(3)]
            lines += [_claude_line(10 + i, str(bots), sid="s-2") for i in range(3)]
            (cdir / "s.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            out = home / "out"
            res = cli.build_command(out_dir=out, shareable=True, extra_scan_roots=[])
            blobs = {p: Path(res[p]).read_bytes() for p in ("shareable_html_path", "shareable_ir_path")}
            # the private build does carry the planted values (the canaries are live). In JSON a Windows home
            # `C:\Users\x` is written `C:\\Users\\x`, so look for both spellings.
            ir_bytes = Path(res["ir_path"]).read_bytes()
            self.assertTrue(any(f in ir_bytes for f in _spellings(real_home)), real_home)
        for name, data in blobs.items():
            for label, value in canaries.items():
                for form in _spellings(value):
                    self.assertNotIn(form, data, f"{label} canary leaked into {name}")


# ---------------------------------------------------------------- 2. windowed RETRY_LOOP
def _labels(seq):
    return [[x] if x else [] for x in seq]


class TestWindowedRetryLoop(unittest.TestCase):
    def test_long_healthy_session_is_not_a_retry_loop(self):
        # A two-day orchestrator: 1,500 turns, Bash x744 (git and an unlisted CLI), edits and reads in between,
        # results observed as successes with scattered single failures.
        seq, outs = [], []
        for i in range(1500):
            lbl = ("Bash:git" if i % 4 == 0 else "Bash:cmd") if i % 2 == 0 else ("Edit" if i % 6 == 1 else "Read")
            seq.append(lbl)
            outs.append({lbl: "error" if i % 97 == 0 else "success"})
        self.assertEqual(sum(1 for x in seq if x.startswith("Bash")), 750)
        r = detect_retry_loop(_labels(seq), outs)
        self.assertFalse(r["fired"], r)
        # outcomes unknown (no result data) but the session keeps editing files: still not a loop
        self.assertFalse(detect_retry_loop(_labels(seq), None)["fired"])

    def test_tight_retry_loop_fires(self):
        seq = ["Read", "Edit"] + ["Bash:pytest"] * 12 + ["Read"]
        outs = [{"Read": "success"}, {"Edit": "success"}] + [{"Bash:pytest": "error"}] * 12 + [{"Read": "success"}]
        r = detect_retry_loop(_labels(seq), outs)
        self.assertTrue(r["fired"])
        self.assertIn("Bash:pytest", r["reason"])
        # the same burst with no result data and no edit in the window
        self.assertTrue(detect_retry_loop(_labels(["Bash:pytest"] * 9), None)["fired"])

    def test_consecutive_failures_fire_only_inside_the_window(self):
        # fix round 1 (review F5.1): an Edit between failures is a red-green cycle, so a read stands between them here
        tight = []
        for _ in range(5):
            tight += [("Bash:pytest", "error"), ("Read", "success")]
        r = detect_retry_loop(_labels([t for t, _ in tight]), [{t: o} for t, o in tight])
        self.assertTrue(r["fired"])
        self.assertGreaterEqual(r["max_consecutive_failures"], 5)
        spread = []
        for _ in range(5):
            spread += [("Bash:pytest", "error")] + [("Read", "success")] * 5
        r2 = detect_retry_loop(_labels([t for t, _ in spread]), [{t: o} for t, o in spread])
        self.assertGreater(len(spread), telemetry.RETRY_WINDOW_TURNS)
        self.assertFalse(r2["fired"], r2)

    def test_same_tool_different_commands_is_exploration_not_a_loop(self):
        # Real-data regression (2026-12-11): label-only keys flagged Read x896 / read_file x324 exploration bursts.
        reads = [[("Read", f"file-{i}", f"r-{i}", "unknown")] for i in range(14)]
        self.assertFalse(detect_retry_loop(reads)["fired"])
        same = [[("Bash:pytest", "pytest -x", "same-output", "unknown")] for _ in range(9)]
        r = detect_retry_loop(same)
        self.assertTrue(r["fired"])
        self.assertEqual((r["kind"], r["label"], r["count"]), ("burst", "Bash:pytest", 9))
        # polling one command whose result keeps changing is progress, not a loop
        polls = [[("Bash:cmd", "poll", f"state-{i}", "unknown")] for i in range(12)]
        self.assertFalse(detect_retry_loop(polls)["fired"])

    def test_parsed_exploration_reads_are_not_a_loop(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "explore.jsonl"
            lines = []
            for i in range(14):
                tool = {"type": "tool_use", "id": f"t-{i}", "name": "Read", "input": {"file_path": f"/w/src/m{i}.py"}}
                lines.append(_claude_line(i, "/home/dev/projects/app", tool))
                lines.append(json.dumps({"sessionId": "s-1", "timestamp": "2026-12-10T00:00:00Z", "message": {
                    "role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t-{i}",
                                                 "content": f"module {i} body"}]}}))
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rec = parse_claude_jsonl(p)[0]
        self.assertFalse(rec.forensics["retry_window"]["fired"], rec.forensics["retry_window"])
        self.assertNotIn("m3.py", json.dumps(rec.forensics))

    def test_parsed_sessions_and_tier2_flag(self):
        with tempfile.TemporaryDirectory() as td:
            healthy, loop = Path(td) / "healthy.jsonl", Path(td) / "loop.jsonl"
            lines = []
            for i in range(800):
                cmd = "git status" if i % 2 == 0 else "orchestrate check"
                lines.append(_claude_line(i, "/home/dev/projects/app", _bash(i, cmd)))
                lines.append(_tool_result(i, f"t-{i}", is_error=(i % 50 == 0)))
            healthy.write_text("\n".join(lines) + "\n", encoding="utf-8")
            lines = []
            for i in range(12):
                lines.append(_claude_line(i, "/home/dev/projects/app", _bash(i, "pytest -x"), sid="s-2"))
                lines.append(_tool_result(i, f"t-{i}", is_error=True, sid="s-2"))
            loop.write_text("\n".join(lines) + "\n", encoding="utf-8")
            h = parse_claude_jsonl(healthy)[0]
            lp = parse_claude_jsonl(loop)[0]
        self.assertGreater(h.forensics["max_repeat"], 30)  # the old whole-session x>30 rule flagged this
        self.assertFalse(h.forensics["retry_window"]["fired"])
        self.assertFalse(str(h.forensics.get("loop_warning") or "").startswith("RETRY_LOOP("))
        self.assertTrue(lp.forensics["retry_window"]["fired"])
        rows = []
        for rec in (h, lp):
            d = rec.to_dict()
            d["attribution"] = "REPO_EXPLORATION"
            rows.append(d)
        rl = loop_inflation(rows, now_epoch=0)["retry_loop"]
        self.assertEqual(rl["flagged_sessions"], 1)
        self.assertEqual(rl["thresholds"]["window_turns"], telemetry.RETRY_WINDOW_TURNS)
        self.assertTrue(15 <= telemetry.RETRY_WINDOW_TURNS <= 20)


# ---------------------------------------------------------------- 3. OpenCode + rate card
def _make_opencode_db(path: Path, wal: bool = True) -> None:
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
    t0 = 1796864400000  # 2026-12-10T01:00:00Z in ms
    conn.execute("INSERT INTO session_v2 VALUES ('ses_1','p','', '/home/dev/projects/app','t',?,?)", (t0, t0))
    conn.execute("INSERT INTO session_message VALUES ('m0','ses_1','user',1,?,?,?)",
                 (t0, t0, json.dumps({"text": "SECRET_PROMPT_TEXT", "time": {"created": t0}})))
    for i in range(3):
        data = {"agent": "build", "finish": "tool-calls", "cost": 0,
                "model": {"id": "gemini-4-carbon", "providerID": "google-ai-plan", "variant": "default"},
                "tokens": {"input": 1000, "output": 200, "reasoning": 50, "cache": {"read": 4000, "write": 10}},
                "time": {"created": t0 + i * 1000, "completed": t0 + i * 1000 + 500}}
        conn.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                     (f"m{i + 1}", "ses_1", "assistant", i + 2, t0 + i * 1000, t0 + i * 1000, json.dumps(data)))
        part = {"type": "tool", "id": f"c{i}", "name": "shell",
                "state": {"status": "error" if i == 1 else "completed", "input": {"command": "pytest -q tests"},
                          "content": [{"type": "text", "text": "SECRET_TOOL_OUTPUT"}]}}
        conn.execute("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
                     (f"m{i + 1}", "ses_1", 0, "tool", f"c{i}", t0, t0, json.dumps(part)))
    conn.commit()
    conn.close()


def _fingerprint(path: Path) -> tuple:
    st = path.stat()
    return (st.st_mtime_ns, st.st_size, hashlib.sha256(path.read_bytes()).hexdigest(),
            sorted(p.name for p in path.parent.iterdir()))


class TestOpenCodeProvider(unittest.TestCase):
    def test_harvest_reads_tokens_tools_and_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "opencode.db"
            _make_opencode_db(db)
            recs, stats = harvest_all(Path(td) / "cache.sqlite", use_default_roots=False, opencode_db=db)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual((r.provider, r.model, r.cwd, r.request_count), ("opencode", "gemini-4-carbon",
                                                                           "/home/dev/projects/app", 3))
        self.assertEqual((r.buckets.uncached_input, r.buckets.cached_read, r.buckets.cache_write),
                         (3000, 12000, 30))
        self.assertEqual((r.buckets.visible_output, r.buckets.reasoning_output), (600, 150))
        self.assertEqual(r.forensics["tool_counts"], {"shell:pytest": 3})
        self.assertEqual(stats["opencode_sessions"], 1)
        self.assertNotIn("SECRET_", json.dumps(r.to_dict()))

    def test_database_is_opened_read_only_and_never_changes(self):
        for wal in (True, False):
            with self.subTest(wal=wal), tempfile.TemporaryDirectory() as td, fake_home(td) as home:
                db = home / ".local" / "share" / "opencode" / "opencode.db"
                _make_opencode_db(db, wal=wal)
                before = _fingerprint(db)
                real_connect = sqlite3.connect
                seen: list[str] = []

                def spy(target, *a, **kw):
                    seen.append(str(target))
                    return real_connect(target, *a, **kw)

                with mock.patch("sqlite3.connect", side_effect=spy):
                    res = cli.build_command(out_dir=home / "out", extra_scan_roots=[])
                self.assertEqual(_fingerprint(db), before)
                oc = [t for t in seen if "opencode.db" in t]
                self.assertTrue(oc)
                # fix round 1 (review F2): only a private copy is ever opened, never the store itself
                for t in oc:
                    self.assertNotIn(str(db.parent), t)
                    self.assertNotIn(str(db.parent.resolve()), t)
                html = Path(res["html_path"]).read_text(encoding="utf-8")
                self.assertIn('data-provider="opencode"', html)

    def test_antigravity_summaries_wal_db_opens_read_only_without_sibling_files(self):
        # Real-data finding (2026-12-11): a WAL-mode summaries DB with no -wal beside it failed to open under
        # mode=ro when its directory is not writable, so every Antigravity CLI session lost its cwd.
        from tokenblame.harvesters import load_antigravity_summaries

        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "agy"
            d.mkdir()
            db = d / "conversation_summaries.db"
            conn = sqlite3.connect(str(db))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, "
                         "parent_conversation_id TEXT, nesting_depth INTEGER, step_count INTEGER, agent_name TEXT)")
            conn.execute("INSERT INTO conversation_summaries VALUES ('c1', ?, '', 0, 3, '')",
                         (json.dumps(["file:///home/dev/projects/app"]),))
            conn.commit()
            conn.close()
            before = _fingerprint(db)
            os.chmod(d, 0o555)
            try:
                meta = load_antigravity_summaries(db)
            finally:
                os.chmod(d, 0o755)
            self.assertEqual(meta["c1"]["cwd"], "/home/dev/projects/app")
            self.assertEqual(_fingerprint(db), before)

    def test_dashboard_lists_five_providers_in_order(self):
        with tempfile.TemporaryDirectory() as td:
            ir = build_observatory_ir(sessions=[_session("/home/dev/x")], commits=[], episodes=[], repo_map={},
                                      harvest_stats={}, discover_repos=False)
        html = render_observatory_html(ir)
        names = re.findall(r'class="prov-btn" data-provider="([a-z_]+)"[^>]*>([^<]+)<', html)
        self.assertEqual([n for _, n in names],
                         ["All Providers", "Claude", "Codex", "OpenCode", "Gemini CLI", "Antigravity"])


class TestEstimatedRateCard(unittest.TestCase):
    def test_estimated_rows_resolve_with_their_own_source(self):
        cases = {
            "claude-fable-5-2": (8.0, 10.0, 0.20, 40.0),
            "claude-fable-5-1": (10.0, 12.5, 0.25, 50.0),
            "claude-fable-5": (10.0, 12.5, 1.0, 50.0),
            "gemini-4-neon-high": (3.0, 3.0, 0.15, 15.0),
            "gemini-4-neon-xhigh": (3.0, 3.0, 0.15, 15.0),
            "gemini-4-carbon-medium": (4.0, 4.0, 0.20, 20.0),
            "gemini-4-carbon": (4.0, 4.0, 0.20, 20.0),
            "gemini-4-hydrogen-tiered-high": (1.5, 1.5, 0.075, 7.5),
            "gemini-4-argon-medium": (4.0, 4.0, 0.20, 20.0),
        }
        for model, rates in cases.items():
            got, src = resolve_model_pricing(model)
            self.assertEqual(src, "alias_estimated", model)
            self.assertEqual(got, rates, model)
        self.assertEqual(resolve_model_pricing("gemini-4-xenon-high"), (None, "unpriced"))
        self.assertEqual(resolve_model_pricing("claude-opus-5-5")[1], "official_snapshot")

    def test_every_estimated_row_cites_a_source_and_date_or_says_estimated(self):
        from tokenblame.schema import PRICING_REFERENCES

        self.assertTrue({"claude-fable-5-2", "claude-fable-5-1", "claude-fable-5", "gemini-4-neon",
                         "gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-argon"} <= set(PRICING_REFERENCES))
        for key, ref in PRICING_REFERENCES.items():
            self.assertTrue(ref["rule"], key)
            if ref.get("source_url"):
                self.assertTrue(ref["source_url"].startswith("https://"), key)
                self.assertRegex(ref["captured"], r"^\d{4}-\d{2}-\d{2}$", key)
            else:
                self.assertIn(ref["basis"], ("estimated", "unpriced"), key)

    def test_estimated_cost_is_a_separate_subtotal_with_a_distinct_badge(self):
        sessions = [_session("/home/dev/a", model="claude-opus-5-5", sid="a"),
                    _session("/home/dev/b", model="claude-fable-5-2", sid="b"),
                    _session("/home/dev/c", model="gemini-4-neon-high", sid="c")]
        ir = build_observatory_ir(sessions=sessions, commits=[], episodes=[], repo_map={}, harvest_stats={},
                                  discover_repos=False)
        t = ir["totals"]
        sub = t["cost_subtotals"]
        est_expected = round(sessions[1].buckets.estimate_cost_usd("claude-fable-5-2")
                             + sessions[2].buckets.estimate_cost_usd("gemini-4-neon-high"), 2)
        self.assertAlmostEqual(sub["estimated_usd"], est_expected, places=2)
        self.assertAlmostEqual(sub["official_usd"],
                               round(sessions[0].buckets.estimate_cost_usd("claude-opus-5-5"), 2), places=2)
        self.assertEqual(t["pricing_coverage"]["estimated_sessions"], 2)
        self.assertEqual(t["pricing_coverage"]["alias_or_fast_sessions"], 0)
        self.assertEqual(t["pricing_coverage"]["unpriced_sessions"], 0)
        html = render_observatory_html(ir)
        self.assertIn('<span class="badge est">alias/estimated</span>', html)
        self.assertIn('id="estimated-subtotal"', html)
        self.assertIn(".badge.est{", html)


# ---------------------------------------------------------------- 4. dashboard cards, CSP, license
def _csp_and_script(html: str) -> tuple[str, str]:
    csp = re.search(r'<meta http-equiv="Content-Security-Policy" content="([^"]+)">', html).group(1)
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    return csp, script


class TestShowcaseAndLicense(unittest.TestCase):
    def _ir(self):
        recs = [_session("/home/dev/app", sid=f"s{i}") for i in range(3)]
        for r in recs:
            r.forensics = {"turns": 4, "early_turns": {"n": 2, "fresh_input": 100, "cached_read": 900},
                           "max_streak": 2, "max_repeat": 3,
                           "retry_window": {"fired": True, "reason": "burst Bash:pytest 9/16 turns, no progress",
                                            "window_turns": 16, "max_burst": 9, "max_consecutive_failures": 0}}
        return build_observatory_ir(sessions=recs, commits=[], episodes=[], repo_map={}, harvest_stats={},
                                    discover_repos=False)

    def test_telemetry_renders_as_cards_and_tables_not_pre(self):
        html = render_observatory_html(self._ir())
        self.assertNotIn("<pre", html)
        sec = re.search(r'<section class="panel" id="telemetry">(.*?)</section>', html, re.S)
        self.assertIsNotNone(sec)
        body = sec.group(1)
        self.assertIn('class="tele-grid"', body)
        self.assertIn("Tier-1 Prefix Health", body)
        self.assertIn("Tier-2 Loop Inflation", body)
        self.assertGreaterEqual(body.count('<div class="tele-card'), 2)
        self.assertGreaterEqual(body.count("<table"), 2)
        self.assertIn('class="table-scroll"', body)
        self.assertIn(".tele-grid{", html)

    def test_csp_stays_strict_and_hash_matches(self):
        html = render_observatory_html(self._ir())
        csp, script = _csp_and_script(html)
        self.assertTrue(csp.startswith("default-src 'none';"))
        digest = __import__("base64").b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
        self.assertIn(f"script-src 'sha256-{digest}'", csp)
        self.assertEqual(html.count("<script"), 1)
        self.assertNotIn(" style=\"", re.search(r'<section class="panel" id="telemetry">(.*?)</section>',
                                                 html, re.S).group(1))

    def test_cli_build_shareable_passes(self):
        with tempfile.TemporaryDirectory() as td, fake_home(td) as home:
            cdir = home / ".claude" / "projects" / "p"
            cdir.mkdir(parents=True)
            lines = [_claude_line(i, str(home / "code" / "svc"), _bash(i, "pytest -q")) for i in range(3)]
            (cdir / "s.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
            out = home / "out"
            with contextlib.redirect_stdout(io.StringIO()):
                rc = cli.main(["build", "--shareable", "--out-dir", str(out)])
            self.assertEqual(rc, 0)
            html = (out / "shareable-observatory.html").read_text(encoding="utf-8")
        csp, script = _csp_and_script(html)
        self.assertIn("default-src 'none'", csp)
        digest = __import__("base64").b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
        self.assertIn(f"'sha256-{digest}'", csp)
        self.assertNotIn("<pre", html)
        self.assertIn('id="telemetry"', html)

    def test_license_is_the_standard_apache_2_text(self):
        text = (ROOT / "LICENSE").read_bytes()
        # rc5 (owner, #339 D-D): the Apache-2.0 TERMS stay verbatim; the how-to APPENDIX with the unfilled
        # `Copyright [yyyy] [name of copyright owner]` placeholder is dropped (the holder is named in NOTICE).
        # SHA-256 of https://www.apache.org/licenses/LICENSE-2.0.txt (cfc7749b…) cut after
        # "END OF TERMS AND CONDITIONS\n":
        self.assertEqual(hashlib.sha256(text).hexdigest(),
                         "0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594")


if __name__ == "__main__":
    unittest.main()
