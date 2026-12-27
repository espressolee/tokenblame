"""TB-2: private text stays in the store, alias models, vendor numbers, changed log formats. Everything is made up."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import unittest
from unittest import mock

from test_tb1_incremental import World, _clock, _iso
from tokenblame import cli, harvesters, joiner

MARK = "zqxprivatemarkerzqx"


class PrivateCommandText(unittest.TestCase):
    def big_transcripts(self, w: World) -> None:
        cmd = f"{MARK}cmd --token={MARK}arg '{MARK} quoted' > /tmp/{MARK}/file && cd /srv/{MARK}/repo"
        repo = str(w.repos[0])
        rows, codex = [], [{"type": "session_meta", "payload": {"id": "cx", "cwd": repo}},
                           {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": repo}}]
        for i in range(260):
            base = {"sessionId": "big", "cwd": repo, "gitBranch": "main", "timestamp": _iso(w.now + i)}
            rows.append({**base, "requestId": f"r{i}", "uuid": f"u{i}", "message": {
                "model": "claude-opus-5-5", "usage": {"input_tokens": 9, "output_tokens": 7},
                "content": [{"type": "thinking", "thinking": MARK + "t" * 600},
                            {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": {"command": cmd}}]}})
            rows.append({**base, "toolUseResult": {"stdout": MARK}, "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "content": MARK + "o" * 300, "is_error": i % 2 == 0}]}})
            total = {"input_tokens": 9 * (i + 1), "output_tokens": 7 * (i + 1), "cached_input_tokens": 0,
                     "total_tokens": 16 * (i + 1)}
            codex += [{"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                       "call_id": f"c{i}", "arguments": json.dumps({"cmd": cmd, "workdir": repo})}},
                      {"type": "response_item", "payload": {"type": "function_call_output", "call_id": f"c{i}",
                       "output": MARK + "o" * 700 + "\nProcess exited with code 1"}},
                      {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": total}}}]
        (w.claude / "big.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (w.codex / "rollout-big.jsonl").write_text(
            "".join(json.dumps({"timestamp": _iso(w.now + n), **r}) + "\n" for n, r in enumerate(codex)))
        for f in w.files():
            self.assertGreater(f.stat().st_size, 256 * 1024)
            os.utime(f, None)  # written just now: the parser state is kept

    def test_shared_outputs_hold_no_command_text_and_the_store_is_owner_only(self):
        w = World(self)
        self.big_transcripts(w)
        old = os.umask(0)  # nothing may depend on a strict umask
        self.addCleanup(os.umask, old)
        os.chmod(w.out, 0o755)
        said = io.StringIO()
        readers = []
        harvest = harvesters._harvest

        def with_unknown_fields(*args):  # a statistic that somebody adds later without thinking of the shared files
            records, stats = harvest(*args)
            stats.update(added_later=f"/home/{MARK}/x", added_later_number=987654321, codex_sqlite_error=MARK,
                         antigravity_copy_conflict_ids=[MARK])
            stats["codex_sqlite_diagnostics"] = {"overlap_threads": 1, "added_later": MARK}
            stats["antigravity_sessions_refused"][MARK] = 1
            return records, stats
        with mock.patch.object(harvesters, "CURSOR_MIN_BYTES", 256 * 1024), contextlib.redirect_stdout(said), \
                mock.patch.object(harvesters, "_harvest", with_unknown_fields):
            for _ in range(2):
                self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
                for name in ("observatory.sqlite", harvesters.harvest_cache_path(w.out).name):
                    c = sqlite3.connect(w.out / name)  # an open reader keeps the side files
                    self.addCleanup(c.close)
                    c.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    readers.append(c)
            shared = {n: (w.out / n).read_text(encoding="utf-8")
                      for n in ("shareable-ir.json", "shareable-observatory.html")}
            shared["build output"] = said.getvalue()
            for name, argv in (("export-ledger", ["export-ledger", "--no-refresh", "--output", str(w.home / "l.jsonl")]),
                               ("observations", ["observations", "--shareable"])):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main([*argv, "--out-dir", str(w.out)]), 0, name)
                shared[name] = out.getvalue()
            shared["ledger file"] = (w.home / "l.jsonl").read_text(encoding="utf-8")
        self.assertIn('"claude-opus-5-5"', shared["ledger file"])  # the sessions are really in there
        for name, text in shared.items():
            self.assertNotIn(MARK, text, name)
            self.assertNotIn("added_later", text, name)
            self.assertNotIn("987654321", text, name)
        # The check is not empty: the parser state in the store does hold the text.
        blobs = readers[-1].execute("SELECT * FROM file_cursor").fetchall()
        self.assertEqual(len(blobs), 2)
        self.assertTrue(all(any(isinstance(v, bytes) and MARK.encode() in v for v in b) for b in blobs))
        self.assertEqual(stat.S_IMODE(w.out.stat().st_mode), 0o755)  # the folder was there before
        modes = {p.name: oct(stat.S_IMODE(p.stat().st_mode)) for p in w.out.iterdir() if p.is_file()}
        self.assertTrue(any(n.endswith(("-wal", "-shm")) for n in modes), modes)
        self.assertEqual(set(modes.values()), {"0o600"}, modes)


def _pb(*fields) -> bytes:
    """A made-up protobuf message from (field number, int | bytes | str) pairs."""
    def varint(n: int) -> bytes:
        out = b""
        while n > 127:
            out, n = out + bytes([n & 127 | 128]), n >> 7
        return out + bytes([n])
    out = b""
    for num, v in fields:
        if isinstance(v, int):
            out += varint(num << 3) + varint(v)
        else:
            raw = v.encode() if isinstance(v, str) else v
            out += varint(num << 3 | 2) + varint(len(raw)) + raw
    return out


class AntigravityModelNames(unittest.TestCase):
    """The log names a worker profile or no model; the session's own database has a display name per request."""

    def session(self, w: World, conv: str, steps: list[dict], names: dict[int, str], numbers: list[int],
                usage_shift: int = 0, root: Path | None = None, requests: tuple | list = ()) -> None:
        root = root or w.home / ".gemini" / "antigravity"
        logs = root / "brain" / conv / ".system_generated" / "logs"
        logs.mkdir(parents=True)
        rows = []
        for i, st in enumerate(steps):
            rows.append({"step_index": i, "type": "PLANNER_RESPONSE", "created_at": _iso(w.now + i),
                         "input_tokens": 100 + i, "cache_read_tokens": 50, "output_tokens": 10, **st})
        (logs / "transcript.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        (root / "conversations").mkdir(exist_ok=True)
        db = sqlite3.connect(root / "conversations" / f"{conv}.db")
        db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, metadata BLOB)")
        db.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
        for r, num in zip(rows, numbers):
            usage = _pb((1, num), (2, r["input_tokens"] + usage_shift), (3, 10), (5, 50))
            db.execute("INSERT INTO steps VALUES (?, ?)", (r["step_index"], _pb((1, "x"), (9, usage))))
        for i, (num, in_t, name, vendor_id) in enumerate([(n, 1, s, "x") for n, s in names.items()] + list(requests)):
            usage = _pb((1, num), (2, in_t), (3, 10), (5, 50))
            db.execute("INSERT INTO gen_metadata VALUES (?, ?)",
                       (i, _pb((1, _pb((4, usage), (19, vendor_id), (21, name))))))
        db.commit()
        db.close()

    def rows(self, w: World) -> dict[str, dict]:
        w.build(w.out)
        ir = json.loads((w.out / "observatory-ir.json").read_text())
        return {s["model"]: s for d in ir["feed"] for s in d["session_list"] if s["provider"] == "antigravity"}

    def test_the_session_database_names_the_model_of_each_request(self):
        w = World(self)
        self.session(w, "c1", [{"model": "some-worker-profile"}, {"model": "gemini-4-neon-high"},
                               {"type": "CHECKPOINT"}, {"model": "MODEL_PLACEHOLDER_M1"}],
                     {7: "Gemini 4 Hydrogen (Orchestrator)", 8: "Gemini 4 Neon (High)", 9: "Claude Opus 5.5 (Low)"},
                     [7, 8, 8, 9])
        got = self.rows(w)
        self.assertEqual({m: s["request_count"] for m, s in got.items()},
                         {"gemini-4-hydrogen": 1, "gemini-4-neon-high": 2, "claude-opus-5-5-low": 1})
        self.assertEqual({m: s.get("model_basis") for m, s in got.items()},
                         {"gemini-4-hydrogen": {"session_database": 1}, "gemini-4-neon-high": {"session_database": 1},
                          "claude-opus-5-5-low": {"session_database": 1}})
        self.assertTrue(all(s["api_equiv_cost_usd"] > 0 for s in got.values()))
        self.assertEqual({m: s.get("model_basis") for m, s in self.rows(w).items()},  # now from the cache
                         {m: s["model_basis"] for m, s in got.items()})

    def test_a_compaction_stays_open_when_its_number_had_two_public_names(self):
        w = World(self)
        self.session(w, "c1", [{"type": "CHECKPOINT"}], {}, [7],
                     requests=[(7, 1, "Gemini 4 Hydrogen (High)", "x"), (7, 2, "Gemini 4 Neon (High)", "x")])
        self.assertEqual({m: s["model_basis"] for m, s in self.rows(w).items()},
                         {"antigravity-ide": {"no_public_model_name": 1}})

    def test_a_number_that_was_given_to_another_model_is_matched_by_request(self):
        w = World(self)
        self.session(w, "c1", [{"model": "worker"}, {"model": "worker"}, {"type": "CHECKPOINT"}], {}, [7, 7, 7],
                     requests=[(7, 100, "Gemini 4 Hydrogen (Orchestrator)", "worker"),
                               (7, 101, "Gemini Helium (Orchestrator)", "worker")])
        self.assertEqual({m: s["model_basis"] for m, s in self.rows(w).items()},
                         {"gemini-4-hydrogen": {"session_database": 1}, "worker": {"no_public_model_name": 1},
                          "antigravity-ide": {"no_public_model_name": 1}})  # the compaction could be either

    def test_a_display_name_without_version_needs_the_same_id_beside_it(self):
        w = World(self)
        self.session(w, "c1", [{}, {}], {}, [7, 8],
                     requests=[(7, 100, "Gemini Neon (XHigh)", "gemini-4-neon"),
                               (8, 101, "Gemini Neon (High)", "gemini-4-carbon")])
        self.assertEqual({m: s["model_basis"] for m, s in self.rows(w).items()},
                         {"gemini-4-neon-xhigh": {"session_database": 1},
                          "antigravity-ide": {"no_public_model_name": 1}})

    def test_no_public_name_stays_unpriced_with_tokens_and_reason(self):
        w = World(self)
        self.session(w, "c1", [{"model": "some-worker-profile"}], {7: "Orchestrator (Carbon)"}, [7])
        self.session(w, "c2", [{"model": "other-profile"}], {7: "Gemini 4 Neon (High)"}, [7], usage_shift=1)
        self.session(w, "c3", [{}], {7: "Gemini 4 Neon (High)", 7 + 1: "Gemini 4 Carbon (High)"}, [99])
        got = self.rows(w)
        self.assertEqual({m: s.get("model_basis") for m, s in got.items()},
                         {"some-worker-profile": {"no_public_model_name": 1}, "other-profile": {"not_recorded": 1},
                          "antigravity-ide": {"not_recorded": 1}})
        for s in got.values():
            self.assertIsNone(s["api_equiv_cost_usd"])
            self.assertEqual(s["buckets"]["generated_output"], 10)

    def test_a_logged_public_name_is_kept_and_the_database_is_not_opened(self):
        w = World(self)
        self.session(w, "c1", [{"model": "gemini-4-neon-high"}], {7: "Gemini 4 Carbon (High)"}, [7])
        with mock.patch.object(harvesters, "SessionModels", side_effect=AssertionError("opened")):
            got = self.rows(w)
        self.assertEqual(list(got), ["gemini-4-neon-high"])
        self.assertNotIn("model_basis", got["gemini-4-neon-high"])

    def test_a_damaged_or_missing_database_changes_nothing_else(self):
        w = World(self)
        self.session(w, "c1", [{"model": "some-worker-profile"}], {7: "Gemini 4 Neon (High)"}, [7])
        db = w.home / ".gemini" / "antigravity" / "conversations" / "c1.db"
        for damage in (lambda: db.write_bytes(b"not a database" * 99), db.unlink):
            damage()
            shutil.rmtree(w.out)
            self.assertEqual(self.rows(w)["some-worker-profile"]["model_basis"], {"not_recorded": 1})

    def test_a_copy_that_could_not_look_names_up_is_no_conflict(self):
        w = World(self)
        self.session(w, "c1", [{"model": "some-worker-profile"}, {"type": "CHECKPOINT"}], {7: "Gemini 4 Neon (High)"}, [7, 7])
        per_agent = w.home / "agents"
        shutil.copytree(w.home / ".gemini" / "antigravity" / "brain", per_agent / "a1" / "brain")
        recs, stats = harvesters.harvest_all(w.home / "c.sqlite", agy_sessions_root=per_agent)
        self.assertEqual([(r.model, r.request_count) for r in recs if r.provider == "antigravity"],
                         [("gemini-4-neon-high", 2)])
        self.assertEqual((stats["antigravity_copy_conflicts"], stats["antigravity_copies_identical_collapsed"]), (0, 1))

    def test_the_per_agent_store_is_looked_up_without_following_links(self):
        w = World(self)
        steps, names = [{"model": "some-worker-profile"}, {"type": "CHECKPOINT"}], {7: "Gemini 4 Neon (High)"}
        agents = w.home / "agents"
        self.session(w, "c1", steps, names, [7, 7], root=agents / "a1")
        self.session(w, "c2", steps, names, [7, 7], root=agents / "a2")
        db = agents / "a2" / "conversations" / "c2.db"
        elsewhere = w.home / "elsewhere.db"
        elsewhere.write_bytes(db.read_bytes())
        db.unlink()
        db.symlink_to(elsewhere)
        recs, _ = harvesters.harvest_all(w.home / "c.sqlite", agy_sessions_root=agents)
        got = {(r.session_id, r.model): r.model_basis for r in recs if r.provider == "antigravity"}
        self.assertEqual(got, {("c1", "gemini-4-neon-high"): {"session_database": 2},
                               ("c2", "some-worker-profile"): {"not_recorded": 1},
                               ("c2", "antigravity-ide"): {"not_recorded": 1}})

    def test_the_copy_that_has_names_wins_over_an_earlier_one_without(self):
        w = World(self)
        steps, names = [{"model": "some-worker-profile"}], {7: "Gemini 4 Neon (High)"}
        self.session(w, "c1", steps, names, [7])
        (w.home / ".gemini" / "antigravity" / "conversations" / "c1.db").unlink()
        self.session(w, "c1", steps, names, [7], root=w.home / ".gemini" / "antigravity-cli")
        recs, stats = harvesters.harvest_all(w.home / "c.sqlite")
        self.assertEqual([r.model for r in recs if r.provider == "antigravity"], ["gemini-4-neon-high"])
        self.assertEqual(stats["antigravity_copy_conflicts"], 0)

    def test_a_user_price_for_the_shown_name_works(self):
        w = World(self)
        self.session(w, "c1", [{"model": "some-worker-profile"}], {7: "Orchestrator (Carbon)"}, [7])
        prices = w.home / "p.json"
        prices.write_text(json.dumps({"models": {"some-worker-profile": {
            "input": 1, "cache_write": 1, "cache_read": 1, "output": 1}}}))
        with mock.patch.object(joiner, "dt", _clock(w.now)):
            cli.build_command(None, None, w.out, None, None, pricing_file=prices)
        ir = json.loads((w.out / "observatory-ir.json").read_text())
        (row,) = [s for d in ir["feed"] for s in d["session_list"] if s["provider"] == "antigravity"]
        self.assertEqual((row["pricing_source"], row["api_equiv_cost_usd"]), ("user_pricing_file", 0.0002))


AGENTS = ("claude", "codex", "antigravity", "opencode", "gemini_cli")
# per agent: (input field, cache field, output field) as written today
FIELDS = {"claude": ("input_tokens", "cache_read_input_tokens", "output_tokens"),
          "codex": ("input_tokens", "cached_input_tokens", "output_tokens"),
          "antigravity": ("input_tokens", "cache_read_tokens", "output_tokens"),
          "opencode": ("input", "cache", "output"), "gemini_cli": ("input", "cached", "output")}


class ChangedLogFormats(unittest.TestCase):
    """Two sessions per agent: `good` in today's format, `odd` with one change. 100 in, 40 cached, 7 out per request."""

    def usage(self, agent: str) -> dict:
        i, c, o = FIELDS[agent]
        full = {i: 100, c: 40, o: 7}
        if agent == "claude":
            full["cache_creation_input_tokens"] = 0
        elif agent == "codex":
            full.update(reasoning_output_tokens=0, total_tokens=107)
        elif agent == "opencode":
            full.update(reasoning=0, cache={"read": 40, "write": 0})
        elif agent == "gemini_cli":
            full.update(thoughts=0, tool=0, total=107)
        return full

    def write(self, w: World, agent: str, sid: str, usage: dict, extra: list[dict] = ()) -> None:
        """`extra`: records of an unknown type added to the transcript."""
        ts, repo = _iso(w.now), str(w.repos[0])
        if agent == "claude":
            rows = [{"type": "assistant", "sessionId": sid, "version": "9.9.1", "cwd": repo, "timestamp": ts,
                     "requestId": sid + "r", "message": {"model": "claude-opus-5-5", "usage": usage, "content": []}}]
            path = w.claude / f"{sid}.jsonl"
            rows += [{"sessionId": sid, "version": "9.9.1", "timestamp": ts, **e} for e in extra]
        elif agent == "codex":
            rows = [{"type": "session_meta", "payload": {"id": sid, "cwd": repo, "cli_version": "9.9.1"}},
                    {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": repo}},
                    {"type": "event_msg", "payload": {"type": "token_count", "info": {
                        "total_token_usage": usage, "last_token_usage": usage}}}]
            rows = [{"timestamp": ts, **r} for r in rows + [{"type": e["type"], "payload": e} for e in extra]]
            path = w.codex / f"rollout-{sid}.jsonl"
        elif agent == "antigravity":
            rows = [{"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": ts, "model": "gemini-4-neon-high", **usage}]
            rows += [{"step_index": 1 + n, "created_at": ts, **e} for n, e in enumerate(extra)]
            path = w.home / ".gemini" / "antigravity" / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        elif agent == "gemini_cli":
            msgs = [{"type": "gemini", "timestamp": ts, "model": "gemini-2.5-pro", "tokens": usage}]
            path = w.home / ".gemini" / "tmp" / "p" / "chats" / f"{sid}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"sessionId": sid, "startTime": ts,
                                        "messages": msgs + [{"timestamp": ts, **e} for e in extra]}))
            return
        else:
            path = w.home / ".local" / "share" / "opencode" / "opencode.db"
            path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(path)
            db.executescript("CREATE TABLE IF NOT EXISTS session_v2 (id, directory, parent_id, version);"
                             "CREATE TABLE IF NOT EXISTS session_part (message_id, type, data, ordinal);"
                             "CREATE TABLE IF NOT EXISTS session_message (id, session_id, type, time_created, seq, data)")
            db.execute("INSERT INTO session_v2 VALUES (?, ?, NULL, '9.9.1')", (sid, repo))
            ms = int(w.now * 1000)
            rows = [("assistant", {"modelID": "gemini-2.5-pro", "tokens": usage, "time": {"created": ms, "completed": ms}})]
            for n, (kind, data) in enumerate(rows + [(e["type"], e) for e in extra]):
                db.execute("INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                           (f"{sid}{n}", sid, kind, ms, n, json.dumps(data)))
            db.commit()
            db.close()
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))

    def outcome(self, agent: str, usage: dict, extra: list[dict] = (), good: bool = True) -> tuple[dict, list[dict], str]:
        w = World(self)
        if good:
            self.write(w, agent, "good", self.usage(agent))
        self.write(w, agent, "odd", usage, extra)
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
        ir = json.loads((w.out / "observatory-ir.json").read_text())
        warnings = ir["totals"].get("format_warnings") or []
        for f in warnings:  # visible in the terminal and on the page, private and shareable
            for text in (said.getvalue(), (w.out / "observatory.html").read_text(),
                         (w.out / "shareable-observatory.html").read_text()):
                self.assertIn(f["agent"], text)
                self.assertIn("log format", text)
        return ir["totals"], warnings, said.getvalue()

    def assert_only_the_good_session_counts(self, agent: str, totals: dict) -> None:
        b = totals["measured_buckets"]
        self.assertEqual((b["fresh_input"], b["cached_read"], b["generated_output"]),
                         (100 if agent in ("claude", "antigravity", "opencode") else 60, 40, 7), agent)

    def check(self, agent: str, usage: dict, field: str, problem: str) -> None:
        totals, warnings, said = self.outcome(agent, usage)
        self.assert_only_the_good_session_counts(agent, totals)
        self.assertEqual([(f["agent"], f["version"], f["field"], f["problem"], f["records"], f["sessions_not_measured"])
                          for f in warnings],
                         [(agent, "9.9.1" if agent in ("claude", "codex", "opencode") else None, field, problem, 1, 1)])
        self.assertIn(field, said)

    def test_todays_format_gives_no_warning(self):
        for agent in AGENTS:
            with self.subTest(agent):
                totals, warnings, _ = self.outcome(agent, self.usage(agent))
                self.assertEqual(warnings, [])
                self.assertNotIn("format_warnings", totals)
                self.assertEqual(totals["measured_buckets"]["generated_output"], 14)

    def test_a_renamed_token_field(self):
        for agent in AGENTS:
            for pos, field in enumerate(FIELDS[agent]):
                with self.subTest(f"{agent} {field}"):
                    usage = self.usage(agent)
                    usage[field + "_v2"] = usage.pop(field)
                    self.check(agent, usage, field, "missing")

    def test_a_token_field_that_is_gone(self):
        for agent in AGENTS:
            for field in FIELDS[agent]:
                with self.subTest(f"{agent} {field}"):
                    usage = self.usage(agent)
                    del usage[field]
                    self.check(agent, usage, field, "missing")

    def test_numbers_as_text(self):
        for agent in AGENTS:
            for value in ("100", "1,234", "12k"):
                with self.subTest(f"{agent} {value}"):
                    field = FIELDS[agent][0]
                    self.check(agent, {**self.usage(agent), field: value}, field, "not a number")

    def test_an_unknown_record_type_with_token_counts(self):
        named = {"type": "usage_v2", "tokenUsage": {"inputTokens": 5, "outputTokens": 6}}
        below = {"type": "usage_v2", "tokens": {"input": 5, "cache": {"read": 6}}}
        for agent, new in [(a, n) for a in AGENTS for n in (named, below) if a != "gemini_cli" or n is named]:
            with self.subTest(f"{agent} {sorted(new)}"):
                totals, warnings, _ = self.outcome(agent, self.usage(agent), [new], good=False)
                self.assertEqual(totals["measured_buckets"]["generated_output"], 7)  # what was readable is kept
                self.assertEqual([(f["agent"], f["field"], f["problem"], f["records"], f["sessions_not_measured"])
                                  for f in warnings], [(agent, "usage_v2", "unknown record type", 1, 0)])

    def test_only_unknown_records_leave_a_session_that_is_not_measured(self):
        new = {"type": "usage_v2", "tokenUsage": {"inputTokens": 5, "outputTokens": 6}}
        for agent in ("claude", "codex"):
            with self.subTest(agent):
                w = World(self)
                self.write(w, agent, "odd", self.usage(agent), [new])
                (path,) = w.files()
                path.write_text("".join(ln + "\n" for ln in path.read_text().splitlines()
                                        if '"assistant"' not in ln and '"token_count"' not in ln))
                w.build(w.out)
                totals = json.loads((w.out / "observatory-ir.json").read_text())["totals"]
                (f,) = totals["format_warnings"]
                self.assertEqual((f["field"], f["sessions_not_measured"]), ("usage_v2", 1))

    def test_the_whole_usage_object_gone_is_seen(self):
        w = World(self)
        self.write(w, "claude", "odd", self.usage("claude"))
        (path,) = w.files()
        path.write_text(path.read_text().replace('"usage"', '"token_usage"'))
        w.build(w.out)
        (f,) = json.loads((w.out / "observatory-ir.json").read_text())["totals"]["format_warnings"]
        self.assertEqual((f["field"], f["problem"], f["sessions_not_measured"]), ("usage", "missing", 1))

    def test_a_type_name_from_the_log_is_not_shared(self):
        new = {"type": f"{MARK} /srv/x", "tokenUsage": {"inputTokens": 5}}
        w = World(self)
        self.write(w, "claude", "odd", self.usage("claude"), [new, {**new, "type": MARK}])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["build", "--out-dir", str(w.out), "--shareable"]), 0)
        for name in ("shareable-ir.json", "shareable-observatory.html"):
            self.assertNotIn(MARK, (w.out / name).read_text())
        self.assertNotIn("/srv/x", (w.out / "observatory.html").read_text())

    def test_warnings_stay_while_nothing_changes_and_full_says_the_same(self):
        w = World(self)
        for agent in AGENTS:
            usage = self.usage(agent)
            usage[FIELDS[agent][2] + "_v2"] = usage.pop(FIELDS[agent][2])
            self.write(w, agent, "odd", usage)
        w.build(w.out)
        first = json.loads((w.out / "observatory-ir.json").read_text())["totals"]["format_warnings"]
        self.assertEqual(sorted(f["agent"] for f in first), sorted(AGENTS))
        got = w.check(self, "unchanged")
        self.assertEqual(json.loads(got["observatory-ir.json"].replace("{,,", "{"))["totals"]["format_warnings"], first)


if __name__ == "__main__":
    unittest.main()
