"""The repairs before 3.1.0: moved logs, old caches, private statistics, time zones, closed folders. Everything is
made up. Where a log is still there, an incremental build must say the same as a first build in an empty store."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import unittest
from unittest import mock

from test_tb1_incremental import World
from tokenblame import cli, harvesters, joiner, redact
from tokenblame.harvesters import harvest_all, harvest_cache_path

DAY = 86400


class Case(unittest.TestCase):
    def setUp(self):
        self.w = World(self)

    def tokens(self, out: Path | None = None, full: bool = False) -> dict:
        built = self.w.build(out or self.w.out, full=full)
        b = built["totals"]["measured_buckets"]
        return {k: b[k] for k in ("uncached_input", "cache_write", "cached_read", "generated_output")}

    def fresh(self) -> Path:
        self.w.n += 1
        out = self.w.home / f"fresh{self.w.n}"
        out.mkdir()
        return out

    def same_as_fresh(self) -> dict:
        """Incremental, `--full` and a first build in an empty store agree."""
        got = self.tokens()
        fresh = self.fresh()
        self.assertEqual(got, self.tokens(fresh))
        a, b = self.w.outputs(self.w.out), self.w.outputs(fresh)
        self.assertEqual(a["sessions_fact"], b["sessions_fact"])
        self.assertEqual(got, self.tokens(full=True))
        return got

    def claude(self, name: str, n: int = 1, folder: str = "p") -> Path:
        f = self.w.claude.parent / folder / f"{name}.jsonl"
        f.parent.mkdir(exist_ok=True)
        for _ in range(n):
            self.w.now += 60
            with f.open("a") as h:
                h.write(self.w.claude_lines("sid-" + name, self.w.repos[0]))
        return f


class MovedLogs(Case):
    def test_moved_claude_log_counts_once(self):
        f = self.claude("a", 3)
        before = self.tokens()
        new = self.w.claude.parent / "other" / f.name
        new.parent.mkdir()
        f.rename(new)
        self.assertEqual(self.same_as_fresh(), before)

    def test_moved_twice_renamed_grown_and_then_deleted(self):
        f = self.claude("a", 3)
        self.tokens()
        g = f.with_name("b.jsonl")
        f.rename(g)
        self.w.append(g, self.w.claude_lines("sid-a", self.w.repos[0]))
        grown = self.same_as_fresh()
        h = self.w.claude.parent / "third" / "c.jsonl"
        h.parent.mkdir()
        g.rename(h)
        self.assertEqual(self.same_as_fresh(), grown)
        h.unlink()
        self.assertEqual(self.tokens(), grown)  # truly deleted: stays counted, once
        self.assertEqual(self.tokens(full=True), grown)

    def test_moved_codex_log_counts_once(self):
        f = self.w.codex / "rollout-a.jsonl"
        f.write_text(self.w.codex_lines("cx", self.w.repos[0], True))
        self.tokens()
        new = self.w.codex.parent / "2027" / f.name
        new.parent.mkdir()
        f.rename(new)
        self.same_as_fresh()

    def test_moved_gemini_log_counts_once(self):
        f = self.w.home / ".gemini" / "tmp" / "h1" / "chats" / "session-1.json"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"sessionId": "g1", "startTime": "2026-09-01T10:00:00Z", "messages": [
            {"type": "gemini", "id": "m1", "timestamp": "2026-09-01T10:00:00Z", "model": "gemini-3-pro",
             "tokens": {"input": 50, "output": 20, "cached": 10, "thoughts": 5, "tool": 0, "total": 75}}]}))
        self.assertGreater(self.tokens()["generated_output"], 0)
        new = self.w.home / ".gemini" / "tmp" / "h2" / "chats" / f.name
        new.parent.mkdir(parents=True)
        f.rename(new)
        self.same_as_fresh()

    @unittest.skipIf(harvesters._zstd_backend() is None, "no zstd reader here")
    def test_decompressed_codex_log_counts_once(self):
        f = self.w.codex / "rollout-a.jsonl"
        text = self.w.codex_lines("cx", self.w.repos[0], True)
        packed = f.with_name(f.name + ".zst")
        packed.write_bytes(b"made up")
        with mock.patch.object(harvesters, "_iter_chunks", lambda p, d: iter([text.encode()])):
            before = self.tokens()
        self.assertGreater(before["generated_output"], 0)
        packed.unlink()
        f.write_text(text)
        self.assertEqual(self.same_as_fresh(), before)

    def test_live_file_with_only_the_first_part_loses_nothing(self):
        f = self.claude("a", 4)
        before = self.tokens()
        new = f.with_name("b.jsonl")
        new.write_text("".join(f.read_text().splitlines(keepends=True)[:4]))
        f.unlink()
        self.assertEqual(self.tokens(), before)
        self.assertEqual(self.tokens(full=True), before)

    def test_live_file_with_a_later_part_adds_up(self):
        f = self.claude("a", 2)
        first = self.tokens()
        f.unlink()
        self.w.now += 3600  # the same day
        self.claude("a", 2, folder="other")  # the same name and session, but only new requests
        later = self.tokens(self.fresh())
        self.assertEqual(self.tokens(), {k: first[k] + later[k] for k in first})

    def test_overlapping_parts_take_each_day_from_the_fuller_copy(self):
        f = self.claude("a", 2)
        self.w.now += DAY
        self.claude("a", 2)
        self.w.now += DAY
        self.claude("a", 1)
        whole = f.read_text()
        want = self.tokens(self.fresh())
        lines = whole.splitlines(keepends=True)
        f.write_text("".join(lines[:8]))  # days 1 and 2
        self.tokens()
        g = self.w.claude.parent / "other" / f.name
        g.parent.mkdir()
        g.write_text("".join(lines[4:]))  # days 2 and 3
        f.unlink()
        self.assertEqual(self.tokens(), want)
        self.assertEqual(self.tokens(full=True), want)

    def test_other_logs_of_the_same_session_stay(self):
        f = self.claude("a", 3)
        side = self.w.claude / "agent-1.jsonl"
        self.w.now -= 120  # the time of the first request of the main log
        side.write_text(self.w.claude_lines("sid-a", self.w.repos[0]).replace('"sessionId"', '"isSidechain": true, "sessionId"'))
        both = self.tokens()
        side_text = side.read_text()
        side.unlink()
        self.assertEqual(self.tokens(), both)
        side.write_text(side_text)
        f.unlink()
        self.assertEqual(self.tokens(), both)
        side.unlink()
        self.assertEqual(self.tokens(), both)

    def test_a_store_that_already_holds_the_double_heals(self):
        f = self.claude("a", 3)
        before = self.tokens()
        db = harvest_cache_path(self.w.out)
        with contextlib.closing(sqlite3.connect(db)) as c:
            c.execute("INSERT INTO file_cache SELECT ?, root_kind, mtime_ns, size, records_json, 0 FROM file_cache "
                      "WHERE path = ?", (str(f.with_name("gone.jsonl")), str(f)))
            c.commit()
        self.assertEqual(self.same_as_fresh(), before)
        _recs, stats = harvest_all(db)
        self.assertEqual(stats["retained_purged_files"], 0)


OLD = ("session_id", "provider", "model", "speed_tier", "status", "bucket_fidelity", "day", "timestamp", "epoch_sec",
       "cwd", "is_sidechain", "request_count", "uncached_input", "cache_write", "cached_read", "visible_output",
       "reasoning_output", "transcript_oids", "forensics")  # what 2.2.5 kept of a record


class OldCaches(Case):
    def old_cache(self, version: str, present: dict[str, int]) -> Path:
        """An old cache with the rows of the present store; `present` maps a file name to its `source_present`."""
        db = harvest_cache_path(self.w.out, version)
        with contextlib.closing(sqlite3.connect(harvest_cache_path(self.w.out))) as c:
            rows = c.execute("SELECT * FROM file_cache").fetchall()
        with contextlib.closing(sqlite3.connect(db)) as c:
            c.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            c.execute("INSERT INTO meta VALUES ('schema_version', '2'), ('parser_rev', ?)", (version,))
            c.execute("CREATE TABLE file_cache (path TEXT PRIMARY KEY, root_kind TEXT NOT NULL DEFAULT '', mtime_ns "
                      "INTEGER NOT NULL, size INTEGER NOT NULL, records_json TEXT NOT NULL, source_present INTEGER "
                      "NOT NULL DEFAULT 1)")
            for path, kind, mtime, size, recs, _p in rows:
                if Path(path).name in present:
                    old = [{k: r[k] for k in OLD} for r in json.loads(recs)]
                    c.execute("INSERT INTO file_cache VALUES (?, ?, ?, ?, ?, ?)",
                              (path, kind, mtime, size, json.dumps(old), present[Path(path).name]))
            c.commit()
        return db

    def upgrade_from(self, *versions: str, present: dict[str, int]) -> list[Path]:
        dbs = [self.old_cache(v, present) for v in versions]
        harvest_cache_path(self.w.out).unlink()
        return dbs

    def test_deleted_logs_come_along_once_and_the_old_files_stay_untouched(self):
        a, b, c = self.claude("a", 2), self.claude("b", 2), self.claude("c", 2)
        before = self.tokens()
        dbs = self.upgrade_from("v2.2", "v2.6", present={a.name: 1, b.name: 0, c.name: 1})
        b.unlink()
        c.unlink()  # deleted after the last run of the old version
        kept = [(p.read_bytes(), p.stat().st_mtime_ns) for p in dbs]
        for full in (False, False, True):
            self.assertEqual(self.tokens(full=full), before)
        self.assertEqual([(p.read_bytes(), p.stat().st_mtime_ns) for p in dbs], kept)
        self.assertEqual(sorted(p.name for p in self.w.out.glob("harvest_cache.v2*")), sorted(p.name for p in dbs))

    def test_a_log_moved_across_the_upgrade_counts_once(self):
        a = self.claude("a", 3)
        self.tokens()
        self.upgrade_from("v2.2", present={a.name: 1})
        new = self.w.claude.parent / "other" / a.name
        new.parent.mkdir()
        a.rename(new)
        self.w.append(new, self.w.claude_lines("sid-a", self.w.repos[0]))
        self.same_as_fresh()

    def test_an_old_cache_is_opened_only_once(self):
        a = self.claude("a")
        self.tokens()
        self.upgrade_from("v2.6", present={a.name: 0})
        a.unlink()
        self.tokens()
        with mock.patch.object(harvesters, "_sqlite_snapshot", side_effect=AssertionError("opened again")):
            self.tokens()

    def test_an_unreadable_old_cache_is_named_in_one_line(self):
        self.claude("a")
        before = self.tokens()
        old = harvest_cache_path(self.w.out, "v2.6")
        old.write_bytes(b"not a database" * 100)
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            self.assertEqual(cli.main(["build", "--out-dir", str(self.w.out)]), 0)
        self.assertEqual(len([ln for ln in said.getvalue().splitlines() if old.name in ln]), 1, said.getvalue())
        self.assertEqual(self.tokens(), before)

    def test_reports_on_a_store_of_an_old_version_say_run_build_first(self):
        with contextlib.closing(sqlite3.connect(self.w.out / "observatory.sqlite")) as c:
            c.execute("CREATE TABLE sessions_fact (idx INTEGER PRIMARY KEY, session_id TEXT)")
            c.execute("CREATE TABLE commits_fact (oid TEXT PRIMARY KEY)")
            c.commit()
        for cmd in ("prescribe", "roi"):
            for flags in ([], ["--json"]):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main([cmd, *flags, "--out-dir", str(self.w.out)])
                self.assertEqual(code, 0)
                self.assertIn("tokenblame build", err.getvalue())
                self.assertNotIn("invalid input", err.getvalue())
                if flags:
                    self.assertIsInstance(json.loads(out.getvalue()), dict)


class SharedStatistics(unittest.TestCase):
    def test_only_listed_numbers_leave(self):
        ir = {"harvest_stats": {"cache_hits": 3, "codex_sqlite_error": "/home/someone/x", "a_new_field": 7,
                                "antigravity_copy_conflict_ids": ["raw-id"], "old_caches_unread": ["x"],
                                "retained_purged_files": "text instead of a number",
                                "antigravity_sessions_refused": {"link": 2, "/home/someone": 1},
                                "codex_sqlite_diagnostics": {"overlap_threads": 1, "sqlite_to_rollout_ratio": 1.5,
                                                             "sqlite_only_max": None, "new": 3}},
              "totals": {"codex_sqlite_diagnostics": {"overlap_threads": 1, "new": "/home/someone"}}}
        out = redact.build_shareable_ir(ir, salt="s")
        self.assertEqual(out["harvest_stats"], {
            "cache_hits": 3, "antigravity_sessions_refused": {"link": 2},
            "codex_sqlite_diagnostics": {"overlap_threads": 1, "sqlite_to_rollout_ratio": 1.5, "sqlite_only_max": None}})
        self.assertEqual(out["totals"]["codex_sqlite_diagnostics"], {"overlap_threads": 1})

    def test_every_reason_of_the_code_is_a_listed_word(self):
        src = Path(harvesters.__file__).read_text(encoding="utf-8")
        used = set(re.findall(r'ConfinementError\("(\w+)"', src)) | set(re.findall(r'refused\["(\w+)"\]', src))
        self.assertTrue(used)
        self.assertLessEqual(used, redact.REFUSED_REASONS)


class TimeZones(Case):
    def zone(self, name: str):
        return mock.patch.dict(os.environ, TOKENBLAME_TZ=name)

    def test_days_follow_a_changed_zone(self):
        self.w.now = 1_790_000_000.0 // DAY * DAY + 23.5 * 3600  # 23:30 UTC: two requests, one each side of midnight
        self.claude("a", 1)
        self.w.now += 3600
        self.claude("a", 1)
        self.w.codex.joinpath("rollout-c.jsonl").write_text(self.w.codex_lines("cx", self.w.repos[0], True))
        self.tokens()
        for name in ("Asia/Tokyo", "America/Los_Angeles", "UTC"):
            with self.zone(name):
                self.same_as_fresh()

    def test_a_deleted_log_gets_the_day_of_the_new_zone(self):
        self.w.now = 1_790_000_000.0 // DAY * DAY + 23 * 3600
        f = self.claude("a", 1)
        with self.zone("Asia/Tokyo"):
            self.tokens()
            want = self.w.outputs(self.w.out)["sessions_fact"][0]
        self.tokens(full=True)
        f.unlink()
        self.tokens()
        self.assertNotEqual(self.w.outputs(self.w.out)["sessions_fact"][0], want)
        with self.zone("Asia/Tokyo"):
            self.tokens()
            self.assertEqual(self.w.outputs(self.w.out)["sessions_fact"][0], want)

    def test_moved_and_another_zone_counts_once(self):
        self.w.now = 1_790_000_000.0 // DAY * DAY + 23.5 * 3600
        f = self.claude("a", 1)
        self.w.now += 3600
        self.claude("a", 1)
        self.tokens()
        f.rename(f.with_name("b.jsonl"))
        with self.zone("Asia/Tokyo"):
            self.same_as_fresh()

    def test_one_archived_day_against_two_live_days(self):
        for part in (4, 2):  # the moved file is whole, or holds only the first request
            with self.subTest(lines=part):
                self.w.now = 1_790_000_000.0 // DAY * DAY + 14 * 3600  # 23:00 in Tokyo
                f = self.claude(f"n{part}", 1)
                self.w.now += 2 * 3600
                self.claude(f"n{part}", 1)
                want = self.tokens()
                other = self.w.claude.parent / "other" / f.name
                other.parent.mkdir(exist_ok=True)
                other.write_text("".join(f.read_text().splitlines(keepends=True)[:part]))
                f.unlink()
                with self.zone("Asia/Tokyo"):
                    self.assertEqual(self.tokens(), want)

    def test_a_folder_that_comes_back_in_another_zone_is_read_again(self):
        self.w.now = 1_790_000_000.0 // DAY * DAY + 23 * 3600
        f = self.claude("a", 2)
        self.tokens()
        away = self.w.home / "away"
        f.parent.rename(away)  # the file itself keeps its times
        self.tokens()
        away.rename(f.parent)
        with self.zone("Asia/Tokyo"):
            self.same_as_fresh()

    def test_overlapping_parts_keep_two_days_that_become_one(self):
        base = 1_790_000_000.0 // DAY * DAY
        for hour in (23, 25, 60):  # in Tokyo the first two are one day
            self.w.now = base + hour * 3600
            f = self.claude("a", 1)
        lines = f.read_text().splitlines(keepends=True)
        self.w.now = base + 90 * 3600
        with self.zone("Asia/Tokyo"):
            want = self.tokens(self.fresh())
        f.write_text("".join(lines[:4]))  # the first and second request, two lines each
        self.tokens()
        f.unlink()
        other = self.w.claude.parent / "other" / f.name
        other.parent.mkdir()
        other.write_text("".join(lines[2:]))  # the second and third
        with self.zone("Asia/Tokyo"):
            self.assertEqual(self.tokens(), want)

    def test_the_same_zone_reads_nothing_again(self):
        self.claude("a")
        self.tokens()
        _recs, stats = harvest_all(harvest_cache_path(self.w.out))
        self.assertEqual((stats["cache_hits"], stats["cache_misses"]), (1, 0))


class ClosedFolder(Case):
    def test_sessions_in_and_below_a_folder_that_may_not_be_read_are_counted(self):
        closed = self.w.home / "projects" / "a-closed"  # sorted before the repositories, which must still be found
        (closed / "deep").mkdir(parents=True)
        for name, cwd in (("below", closed / "deep"), ("in", closed)):
            f = self.claude(name)
            f.write_text(f.read_text().replace(str(self.w.repos[0]), str(cwd)))
        self.claude("open")
        closed.chmod(0)
        self.addCleanup(closed.chmod, 0o700)
        if os.access(closed / "deep", os.F_OK):
            self.skipTest("this user may read every folder")
        self.same_as_fresh()
        rows = self.w.outputs(self.w.out)["sessions_fact"]
        self.assertEqual(sorted(r[0] for r in rows), ["sid-below", "sid-in", "sid-open"])
        found = joiner.discover_local_git_repos({}, scan_roots=[self.w.home / "projects"])
        self.assertEqual(sorted(name for _lane, name in found.values()), ["alpha", "beta"])


class Readme(unittest.TestCase):
    TEXT = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")

    def test_links_work_on_the_pypi_page(self):
        links = re.findall(r'\]\(([^)\s]+)', self.TEXT) + re.findall(r'(?:src|href|srcset)="([^"]+)"', self.TEXT)
        self.assertTrue(links)
        self.assertEqual([u for u in links if not u.startswith(("https://", "#"))], [])
        root = Path(__file__).resolve().parents[1]
        for u in links:
            m = re.match(r"https://(?:github\.com/espressolee/tokenblame/blob|raw\.githubusercontent\.com/espressolee/"
                         r"tokenblame)/main/([^#?]+)", u)
            if m:
                self.assertTrue((root / m[1]).exists(), u)

    def test_the_known_gap_stands_in_the_readme(self):
        for part in ("4.5 %", "2.7 %", "400 sessions", "not in the logs"):
            self.assertIn(part, self.TEXT)

    def test_the_repeat_rule_is_the_one_of_the_code(self):
        from tokenblame import telemetry
        line = next(ln for ln in self.TEXT.splitlines() if "RETRY_LOOP" in ln)
        for n in (telemetry.RETRY_WINDOW_TURNS, telemetry.RETRY_CONSEC_FAIL_MIN, telemetry.RETRY_BURST_MIN_TURNS):
            self.assertRegex(line, rf"\b{n}\b")
        self.assertNotRegex(line, r"\b(19|30)\b")

    def test_the_quota_file_of_the_mac_is_named(self):
        self.assertIn('--quota-file ~/"Library/Application Support/tokenblame/quota_calibration.json"', self.TEXT)
        self.assertNotIn("--quota-file ~/.local", self.TEXT)


if __name__ == "__main__":
    unittest.main()
