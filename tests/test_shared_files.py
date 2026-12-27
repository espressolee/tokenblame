"""Nothing goes into a file for others that the user was not told about: the shareable page, its JSON and the ledger."""
from __future__ import annotations

import ast
import base64
import contextlib
import datetime as dt
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _p in (str(ROOT), str(ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import planted_home  # noqa: E402
from made_up_home import setUpModule  # noqa: E402,F401
from planted_home import T0, World, forms, iso, jsonl, ms, search, table, tb  # noqa: E402
import tokenblame  # noqa: E402
from tokenblame import cli, harvesters, joiner, ledger, log_format, quota, redact  # noqa: E402

POSIX = "folder rights and the made-up home are those of macOS and Linux"
# Fields of the private report that stay on this computer. A new field belongs here or into the lists of redact.py.
STAYS_HOME = frozenset("""
    epoch_sec committer_epoch clock_ts diff_bytes git_trailer_model survival_snapshot repo_roots result_candidates
    claude_background files_scanned antigravity_copy_conflict_ids codex_sqlite_error old_caches_unread""".split())


def _decided(value, name="", path=""):
    """Every field of a report that neither redact.py nor STAYS_HOME knows, with its place."""
    if isinstance(value, list):
        for v in value:
            yield from _decided(v, name, path)
    elif isinstance(value, dict) and name not in ("forensics", "d3_burden"):  # rebuilt from six fields; names from a file
        for key, v in value.items():
            if name in redact._MAPS:
                yield from _decided(v, "", f"{path}.*")
            elif key in redact._BOXES or key in redact._MAPS or key in redact._FIELDS:
                yield from _decided(v, key, f"{path}.{key}")
            elif key not in STAYS_HOME:
                yield f"{path}.{key}"


def _with_new_fields(value, name=""):
    """The report with a new text, number, list and object in every object of it."""
    if isinstance(value, list):
        return [_with_new_fields(v, name) for v in value]
    if not isinstance(value, dict):
        return value
    more = {k: _with_new_fields(v, k) for k, v in value.items()}
    return more if name in (*redact._MAPS, "tool_counts") else {**more,
            "zq_text": "ZQNEW", "zq_number": 987654321, "zq_list": ["ZQNEW"], "zq_object": {"ZQNEW": {"model": "ZQNEW"}}}


@unittest.skipIf(os.name == "nt", POSIX)
class PlantedWords(unittest.TestCase):
    """Ten agents, episodes, hand-offs, a quota file, an imported ledger: a word in every text field, one build."""

    @classmethod
    def setUpClass(cls):
        folder = Path(tempfile.mkdtemp(prefix="tb-planted-")).resolve()
        cls.addClassCleanup(shutil.rmtree, folder, ignore_errors=True)
        cls.w = w = World(folder / "home").all_agents()
        args, env = w.settings()
        data = w.home / "tb-data"
        cls.shared = {}

        def run(*argv):
            r = tb(w.home, *argv, **env)
            if r.returncode:
                raise AssertionError(r.stderr.decode("utf-8", "replace")[-2000:])
            return r.stdout
        for view in ("public", "workbench"):
            run("build", "--shareable", "--view", view, "--full-feed", *args)
            for name in ("shareable-ir.json", "shareable-observatory.html"):
                cls.shared[f"{view}: {name}"] = (data / name).read_bytes()
        cls.private = json.loads((data / "observatory-ir.json").read_text(encoding="utf-8"))
        cls.private_bytes = b"".join((data / n).read_bytes() for n in ("observatory-ir.json", "observatory.html"))
        cls.shared["ledger of the store"] = run("export-ledger", "--no-refresh")
        cls.shared["ledger"] = run("export-ledger", "--with-commits")
        cls.rows = list(w.P.rows.values())

    def test_no_planted_word_in_a_file_for_others(self):
        for name, data in self.shared.items():
            # What an imported ledger says about itself was given away by its owner.
            rows = [r for r in self.rows if "store" not in name or r[1:3] not in (
                ["imported ledger", "provider"], ["imported ledger", "host tag"])]
            found = [(m, agent, field, form) for m, agent, field, form, _ in search(data, rows)
                     if "ledger" not in name or not form.startswith("program's ledger session hash")]
            with self.subTest(name):
                self.assertEqual(found, [])

    def test_the_search_finds_what_is_there(self):
        self.assertGreater(len(self.rows), 250)
        seen = [r for r in self.rows if r[0].encode() in self.private_bytes]
        self.assertGreater(len(seen), 80)  # the words did reach the private report
        agents = {s["provider"] for f in self.private["feed"] for s in f["session_list"]}
        self.assertGreaterEqual(agents, {"claude", "codex", "opencode", "kilo", "gemini_cli", "antigravity", "copilot",
                                         "qwen", "goose", "cline"})
        value, rows = "/home/zoe/x/ZQMARK900", [["ZQMARK900", "by hand", "by hand", "/home/zoe/x/ZQMARK900"]]
        for name, data in self.shared.items():
            self.assertFalse(search(data, rows), name)
        half = len(data) // 2
        for form, (needle, _) in forms("ZQMARK900", value).items():
            self.assertTrue(search(data[:half] + needle + data[half:], rows), form)
        self.assertTrue(all(search(base64.b64encode(b"x" * n + b"ZQMARK900yz"), rows) for n in range(6)))

    def test_every_field_of_the_report_is_decided(self):
        self.assertEqual(sorted(set(_decided(self.private))), [], "add it to redact.py with its type, or to STAYS_HOME")
        self.assertEqual(list(_decided({"totals": {"new_field": 1}})), [".totals.new_field"])

    def test_a_new_field_stays_home(self):
        out = json.dumps(redact.build_shareable_ir(_with_new_fields(self.private), salt="s"))
        self.assertEqual(json.loads(out), redact.build_shareable_ir(self.private, salt="s"))
        self.assertNotIn("ZQNEW", out)

    def test_a_commit_has_its_day_and_no_time(self):
        times = set()
        for repo in (self.w.repo_a, self.w.repo_b):
            log = planted_home.git(repo, "log", "--format=%ct", home=self.w.home)
            times.update(dt.datetime.fromtimestamp(int(t), dt.timezone.utc) for t in log.split())
        self.assertEqual(len(times), 4)
        zone = dt.timezone(dt.timedelta(hours=5, minutes=45))
        for name, data in self.shared.items():
            for t in times:
                for text in (str(int(t.timestamp())), t.strftime("T%H:%M:%S"), t.astimezone(zone).strftime("T%H:%M:%S")):
                    self.assertFalse(text.encode() in data, f"{name}: {text}")
        commits = [c for f in json.loads(self.shared["workbench: shareable-ir.json"])["feed"] for c in f["commit_list"]]
        private = [c for f in self.private["feed"] for c in f["commit_list"]]
        self.assertEqual([c["day"] for c in commits], [c["day"] for c in private])  # the order of the list says the rest
        linked = {o for f in json.loads(self.shared["workbench: shareable-ir.json"])["feed"] for s in f["session_list"]
                  for o in s["linked_oids"]}
        self.assertTrue(linked & {c["short_oid"] for c in commits})

    def test_the_numbers_are_those_of_the_private_report(self):
        shown = json.loads(self.shared["workbench: shareable-ir.json"])
        for key in ("measured_buckets", "api_equiv_cost_usd", "commits", "episodes", "handoffs", "durability"):
            self.assertEqual(shown["totals"][key], self.private["totals"][key], key)
        self.assertEqual(shown["heatmap"], self.private["heatmap"])


class ListedFields(unittest.TestCase):
    def shown(self, **ir):
        return redact.build_shareable_ir(ir, salt="s")

    def test_a_text_that_somebody_typed_becomes_other(self):
        ep = {"episode_id": "e", "day": "2026-12-01", "created_at": "2026-12-01T10:00:00Z", "line": "x", "kind": "episode",
              "oracle": "acme says yes", "oracle_scope": "test", "d3_burden": {"d3_blocked_hours": 2, "d3_acme": 1}}
        out = self.shown(burden_episodes=[ep, {**ep, "oracle": "none", "day": "acme", "created_at": "acme", "kind": "acme"}],
                         quota={"rate_origin": {"saved_rate_source": "acme", "calibration_window": "acme"}, "plan": "acme"})
        one, two = out["burden_episodes"]
        self.assertEqual((one["oracle"], one["oracle_scope"], one["d3_burden"]), ("other", "test", {"d3_blocked_hours": 2}))
        self.assertEqual((two["oracle"], two["day"], two["created_at"], two["kind"]), ("none", "unknown", None, "other"))
        self.assertNotIn("acme", json.dumps(out))

    def test_a_number_in_place_of_a_word_stays_home(self):
        for number in (7310045501, 7310045501.5, True):
            with self.subTest(number):
                ep = {"episode_id": "e", "oracle": number, "oracle_scope": number, "kind": number}
                out = self.shown(burden_episodes=[ep], quota={"rate_origin": {"saved_rate_source": number}},
                                 repo_leaderboard=[{"repo_name": number, "sessions": 7}])
                self.assertEqual({out["burden_episodes"][0][k] for k in ("oracle", "oracle_scope", "kind")}, {"other"})
                self.assertEqual(out["quota"]["rate_origin"]["saved_rate_source"], "other")
                self.assertEqual(out["repo_leaderboard"], [{"repo_name": "repo-01", "sessions": 7}])
        counts = {"durability": {"line_survival_30d_by_repo_type": {"software": {"repos": 3}}},
                  "author_filter": {"repos_by_source": {"env": 2, "unconfigured": 1}}}
        self.assertEqual(self.shown(totals=counts)["totals"], counts)

    def test_a_version_that_can_be_an_address_or_an_id_stays_home(self):
        def version(text):
            return self.shown(totals={"format_warnings": [{"agent": "claude", "version": text, "field": "usage", "problem": log_format.MISSING}]
                                      })["totals"]["format_warnings"][0]["version"]
        for text in ("10.213.197.241", "73100455021984650217", "731004550", "1.73100455"):
            self.assertIsNone(version(text), text)
        for text in ("2.1.181", "0.142.3", "1.15", "7"):
            self.assertEqual(version(text), text)

    def test_own_sentences_stay_and_others_do_not(self):
        some = {"env_patterns": 0, "auto_identities": 1, "bot_patterns": 0, "unverified_baseline": 12, "enumeration_failed": 3}
        warnings = [joiner.author_filter_summary(found, **some)["warning"]
                    for found in ({"git_config_auto": 5, "unconfigured": 21}, {"unconfigured": 345})]
        with mock.patch.dict(os.environ, TOKENBLAME_AUTHOR_ALLOW="none"):
            warnings.append(joiner.author_filter_summary({}, **some)["warning"])
        source = Path(joiner.__file__).read_text(encoding="utf-8")
        silent = re.search(r'f"(UNVERIFIED: Git does not answer in )\{silent\}(.*?)"\n\s+"(.*?)"', source)
        warnings += [quota.ESTIMATE_NOTE, quota.STALE_RATE, silent[1] + "7" + silent[2] + silent[3]]
        for text in warnings:
            self.assertEqual(self.shown(totals={"author_filter": {"warning": text}})["totals"]["author_filter"]["warning"], text)
            self.assertIsNone(self.shown(totals={"author_filter": {"warning": text + " Acme"}})["totals"]["author_filter"]["warning"])
        reason = "7 consecutive {} failures within 16 turns"
        for tool, public in (("Bash:pytest", "Bash:pytest"), ("acme_deploy", "custom"), ("mcp__acme", "mcp")):
            row = self.shown(loop_inflation={"retry_loop": {"top": [{"label": tool, "reason": reason.format(tool)}]}})
            self.assertEqual(row["loop_inflation"]["retry_loop"]["top"], [{"label": public, "reason": reason.format(public)}])

    def test_every_field_name_that_a_reader_can_warn_about_is_listed(self):
        def names(shape):
            for key, kind in shape.items():
                if key != "*":
                    yield key
                for inner in (kind if isinstance(kind, list) else [kind]):
                    if isinstance(inner, dict):
                        yield from names(inner)
        shapes = [v for k, v in vars(harvesters).items() if re.fullmatch(
            r"_(CLAUDE|CODEX|GEMINI|ANTIGRAVITY|OPENCODE|COPILOT|QWEN|GOOSE|CLINE)_[A-Z_]+", k) and isinstance(v, dict)]
        self.assertGreater(len(shapes), 15)
        used = {part for shape in shapes for name in names(shape) for part in name.split(".")}
        for f in ("_CLAUDE_FIELDS", "_CODEX_TOTALS", "_COPILOT_REQ_FIELDS", "_COPILOT_OPT_FIELDS", "_GOOSE_COUNTS", "_GOOSE_TOTALS",
                  "_CLINE_SDK_FIELDS", "_CLINE_CLASSIC_FIELDS"):
            used.update(getattr(harvesters, f))
        self.assertLessEqual(used - {"session.start", "claude"}, redact._LOG_FIELDS)
        warn = {"agent": "cline", "version": "1.2", "records": 1, "sessions_not_measured": 1}
        out = self.shown(totals={"format_warnings": [
            {**warn, "field": "modelInfo.providerId", "problem": log_format.SPLIT_UNKNOWN},
            {**warn, "field": "cache.read", "problem": log_format.MISSING},
            {**warn, "field": "acme", "problem": log_format.UNREADABLE},
            {**warn, "field": "message", "problem": log_format.UNKNOWN_TYPE, "version": "1.acme"}]})["totals"]["format_warnings"]
        self.assertEqual([(w["field"], w["version"]) for w in out],
                         [("modelInfo.providerId", "1.2"), ("cache.read", "1.2"), (log_format.HIDDEN, "1.2"), (log_format.HIDDEN, None)])


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


@unittest.skipIf(os.name == "nt", POSIX)
class FoldersAndCopies(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="tb-rights-")).resolve()
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        jsonl(self.home / ".claude/projects/p/s.jsonl", [self.request("s1", iso(T0))])

    @staticmethod
    def request(sid, when, model="claude-opus-5-5"):
        return {"type": "assistant", "sessionId": sid, "cwd": "/w", "timestamp": when, "requestId": f"r{sid}", "message": {
            "id": f"m{sid}", "role": "assistant", "model": model, "content": [], "usage": {"input_tokens": 5, "output_tokens": 7}}}

    def run_tb(self, *argv):
        r = tb(self.home, *argv)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        return r.stdout.decode(), r.stderr.decode()

    def test_a_folder_that_was_there_keeps_its_rights(self):
        for mode in (0o755, 0o775, 0o750):
            for argv in (("export-ledger", "--output", "{}/l.jsonl"), ("build", "--out-dir", "{}")):
                folder = self.home / f"shared-{mode:o}-{argv[0]}"
                folder.mkdir()
                folder.chmod(mode)
                self.run_tb(*(a.format(folder) for a in argv))
                with self.subTest(argv[0], mode=oct(mode)):
                    self.assertEqual(oct(_mode(folder)), oct(mode))
                files = [p for p in folder.iterdir() if p.is_file()]
                self.assertTrue(files)
                self.assertEqual({_mode(p) for p in files}, {0o600})

    def test_a_folder_that_the_program_makes_is_private(self):
        old = os.umask(0)
        self.addCleanup(os.umask, old)
        self.run_tb("export-ledger", "--output", str(self.home / "a/b/l.jsonl"))
        self.run_tb("build", "--out-dir", str(self.home / "c/d"))
        for name in ("a", "a/b", "c", "c/d", "tb-data"):
            self.assertEqual(oct(_mode(self.home / name)), oct(0o700), name)

    def test_the_copy_of_a_database_is_private_and_a_left_one_goes(self):
        db = self.home / "agent.db"
        table(db, "t", [{"a": 1}])
        db.chmod(0o644)
        temp = self.home / "tmpdir"
        code = ("import os, sys, tempfile; from pathlib import Path; from tokenblame import harvesters\n"
                "os.umask(0)\n"
                "with harvesters._sqlite_snapshot(Path(sys.argv[1])): os._exit(9)")  # as when the computer goes off
        env = planted_home.env_for(self.home)
        self.assertEqual(subprocess.run([sys.executable, "-B", "-c", code, str(db)], env=env).returncode, 9)
        (left,) = temp.glob("tokenblame-sqlite-*")
        with self.subTest("rights of the copy"):
            self.assertEqual({p.name: oct(_mode(p)) for p in left.iterdir()}, {"agent.db": oct(0o600)})
        other, link = temp / "somebody-else", temp / "tokenblame-sqlite-link"
        other.mkdir()
        (other / "keep").write_text("x", encoding="utf-8")
        link.symlink_to(other)
        young = temp / "tokenblame-sqlite-young"
        young.mkdir()
        self.run_tb("build")
        self.assertTrue(left.exists())  # another build may be at work with it
        hour_ago = planted_home.NOW.timestamp() - 3700
        for p in (left, other):
            os.utime(p, (hour_ago, hour_ago))
        self.run_tb("build")
        self.assertEqual((left.exists(), young.exists(), link.is_symlink(), (other / "keep").exists()), (False, True, True, True))

    def test_a_time_that_cannot_be_read_stops_no_export_and_its_text_stays_home(self):
        jsonl(self.home / ".claude/projects/p/bad.jsonl", [self.request("s2", "ZQ next tuesday")])
        self.run_tb("build", "--shareable")
        for name in ("shareable-ir.json", "shareable-observatory.html"):
            with self.subTest(name):
                self.assertFalse("ZQ next" in (self.home / "tb-data" / name).read_text(encoding="utf-8"))
        for more, rows in ((), 2), (("--with-commits",), 2), (("--no-refresh",), 1), (("--since", "2020-01-01"), 1):
            # a report has no row without a day, and what has no date is not after any
            with self.subTest("export-ledger", more=more):
                out, err = self.run_tb("export-ledger", *more)
                self.assertEqual([json.loads(line)["visible_output"] for line in out.splitlines()], [7] * rows)
                self.assertNotIn("ZQ", out + err)
                self.assertEqual("WARNING 1 of 2 sessions hold a record without a readable time" in err, rows == 2)

    def test_tokens_without_a_time_are_missing_nowhere_without_a_word(self):
        for name, when in (("bad", "next tuesday"), ("worse", "next friday")):
            jsonl(self.home / f".claude/projects/p/{name}.jsonl", [self.request(name, when)])
        total = 3 * 12
        said = r"WARNING records without a readable time: 2\b.* 24 tokens"
        self.assertRegex(self.run_tb("build")[0], said)
        self.assertRegex(self.run_tb()[0], said)
        for more, kept in ((), total), (("--with-commits",), total), (("--no-refresh",), 12), (("--since", "2020-01-01"), 12), (
                ("--no-refresh", "--since", "2020-01-01"), 12):
            with self.subTest("export-ledger", more=more):
                out, err = self.run_tb("export-ledger", *more)
                self.assertEqual(sum(r["uncached_input"] + r["visible_output"] for r in map(json.loads, out.splitlines())), kept)
                self.assertRegex(err, said if kept < total else r"WARNING 2 of 3 sessions .*1970-01-01 \(24 tokens\)")
                self.assertEqual(err.count("WARNING"), 1)
        window = ("quota", "--reset-anchor", iso(T0 - dt.timedelta(days=1)), "--usd-per-pct", "1")
        for argv in ("summary",), ("summary", "--days", "9", "--json"), ("bloat",), ("bloat", "--no-refresh", "--json"), window:
            with self.subTest(argv):
                self.assertRegex(self.run_tb(*argv)[1], said)
        for name in ("bad.jsonl", "worse.jsonl"):  # and without such a record there is no warning
            jsonl(self.home / ".claude/projects/p" / name, [self.request(name, iso(T0))])
        self.assertNotIn("readable time", self.run_tb("build", "--full")[0])
        for more in ((), ("--no-refresh",), ("--since", "2020-01-01")):
            self.assertEqual(self.run_tb("export-ledger", *more)[1], "")
        self.assertEqual([self.run_tb(*argv)[1] for argv in (("summary",), ("bloat",), window)], [""] * 3)

    def test_only_a_time_that_cannot_be_read_counts_as_unreadable(self):
        for name, when in (("bad", "next tuesday"), ("first", "1970-01-01T12:00:00Z"), ("before", "1961-04-12T06:07:00Z")):
            jsonl(self.home / f".claude/projects/p/{name}.jsonl", [self.request(name, when)])
        for folder in ("tb-data", "with#mark", "with?mark"):
            data = str(self.home / folder)
            with self.subTest(folder):
                said = r"WARNING records without a readable time: 1\b.* 12 tokens"
                self.assertRegex(self.run_tb("build", "--out-dir", data)[0], said)
                for argv in ("export-ledger", "--no-refresh"), ("export-ledger", "--since", "2020-01-01"), ("bloat", "--no-refresh"):
                    err = self.run_tb(*argv, "--out-dir", data)[1]
                    self.assertRegex(err, said)
                    self.assertEqual(len(err.splitlines()), 1, err)
                self.assertRegex(self.run_tb("export-ledger", "--out-dir", data)[1],
                                 r"WARNING 1 of 4 sessions .*\(records: 1\).*1970-01-01 \(12 tokens\)")

    def test_a_check_that_fails_stops_no_command(self):
        jsonl(self.home / ".claude/projects/p/bad.jsonl", [self.request("bad", "next tuesday")])
        self.run_tb("build")
        store, report = (self.home / "tb-data" / n for n in ("observatory.sqlite", "observatory-ir.json"))
        export, quota_line = ("export-ledger", "--no-refresh"), ("quota", "--reset-anchor", iso(T0 - dt.timedelta(days=1)), "--usd-per-pct", "1")
        rows = self.run_tb(*export)[0]
        failed = "WARNING could not check"
        with contextlib.closing(sqlite3.connect(store)) as conn, conn:
            conn.execute("UPDATE meta_kv SET value = '{damaged' WHERE key = 'totals_json'")
        out, err = self.run_tb(*export)
        self.assertEqual((out, err.count(failed), "without a readable time: 1 left out" in err), (rows, 1, True), err)
        for damage in ("[]", '{"format_warnings": [7]}', "[" * 100_000):
            with contextlib.closing(sqlite3.connect(store)) as conn, conn:
                conn.execute("UPDATE meta_kv SET value = ? WHERE key = 'totals_json'", (damage,))
            out, err = self.run_tb(*export)
            self.assertEqual((out, err.count(failed + " for changed log formats\n"), err.count(failed)), (rows, 1, 1), damage[:30])
        side = Path(f"{store}-shm")
        os.utime(report, (store.stat().st_mtime + 60,) * 2)  # so the rows come from the report
        side.unlink(missing_ok=True)
        side.symlink_to(self.home / "elsewhere")
        for name in ("a linked side file", "no store"):
            for argv in (export, ("bloat", "--no-refresh"), (*quota_line, "--no-refresh")):
                with self.subTest(name, argv=argv[0]):
                    out, err = self.run_tb(*argv)
                    self.assertEqual((err.count(failed), len(err.splitlines())), (1, 1), err)
                    self.assertTrue(out == rows if argv is export else out)
            side.unlink(missing_ok=True)
            store.unlink(missing_ok=True)
        self.assertFalse((self.home / "elsewhere").exists())

    def test_the_look_at_old_files_reads_in_pieces_and_stops_nothing(self):
        data = planted_home.mkdir(self.home / "tb-data")
        page, ir = data / "shareable-observatory.html", data / "shareable-ir.json"
        page.write_text("<head><title>TokenBlame v3.1.2 </title>" + "x" * 9_000_000, encoding="utf-8")
        ir.write_text(" " * ((1 << 20) - 5) + '"epoch_sec": 1' + " " * 9_000_000, encoding="utf-8")  # across two pieces
        real, most = Path.open, []

        def opened(path, *args, **kwargs):
            f = real(path, *args, **kwargs)
            read = f.read
            stand_in = mock.MagicMock(wraps=f)
            stand_in.__enter__.return_value, stand_in.__exit__.side_effect = stand_in, lambda *_: f.close()
            stand_in.read.side_effect = lambda n=-1: (most.append(n), read(n))[1]
            return stand_in

        with mock.patch.object(Path, "read_text", side_effect=MemoryError), mock.patch.object(Path, "open", opened):
            self.assertEqual(cli._old_shared_files(data), [str(page), str(ir)])
        self.assertTrue(most and all(0 < n <= 1 << 20 for n in most), most)
        err = io.StringIO()
        with mock.patch.object(cli, "_old_shared_files", side_effect=MemoryError), contextlib.redirect_stderr(err), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.open_command(data, data, data, dry_run=True, shareable=True)
        self.assertEqual(err.getvalue().count("WARNING could not check"), 1)

    def test_an_old_file_without_a_dated_row_is_named_by_the_page_beside_it(self):
        self.run_tb("build", "--shareable")
        page, data = (self.home / "tb-data" / n for n in ("shareable-observatory.html", "shareable-ir.json"))
        data.write_text('{"models": [{"model": "gpt-5.5-acme"}]}', encoding="utf-8")
        page.write_text("<title>TokenBlame v3.1.2 ", encoding="utf-8")
        self.assertEqual(json.loads(self.run_tb("build", "--json")[0])["old_shared_files"], [str(page), str(data)])

    def test_no_number_from_an_optional_file_reaches_a_file_for_others(self):
        n = [7310045500 + i for i in range(9)]
        episodes = planted_home.mkdir(self.home / "wl/records/episodes")
        for i, over in enumerate(({"task": n[0]}, {"handoff_item": n[1]}, {"ledger": {"oracle": n[2]}}, {"ledger": {"model": n[3]}})):
            (episodes / f"{i}.json").write_text(json.dumps({"episode_id": f"e{i}", "created_at": iso(T0), "line": "x", **over}), encoding="utf-8")
        jsonl(self.home / "wb/board/handoff/l.jsonl", [{"id": n[4], "ts": iso(T0), "title": "t", "status": n[5]}])
        (self.home / "quota.json").write_text(json.dumps({
            "reset_anchor": iso(T0 - dt.timedelta(days=1)), "used_pct": 40, "usd_per_1pct": 1.5, "filters": {}, "plan": n[6],
            "account": n[7], "anchor_source": {"usd_per_pct": n[8]}}), encoding="utf-8")
        r = tb(self.home, "build", "--shareable", "--view", "workbench", "--full-feed", "--quota-file", str(self.home / "quota.json"),
               TOKENBLAME_WL_ROOT=str(self.home / "wl"), TOKENBLAME_WB_ROOT=str(self.home / "wb"))
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        private = (self.home / "tb-data/observatory-ir.json").read_text(encoding="utf-8")
        self.assertTrue(all(str(n[i]) in private for i in (2, 5, 8)))  # the numbers did reach the report
        for name in ("shareable-ir.json", "shareable-observatory.html"):
            text = (self.home / "tb-data" / name).read_text(encoding="utf-8")
            self.assertEqual([i for i, number in enumerate(n) if str(number) in text], [], name)

    def test_files_that_an_older_version_made_for_others_are_named_and_stay(self):
        self.assertNotIn("older version", self.run_tb("build", "--shareable")[0])
        page, data = (self.home / "tb-data" / n for n in ("shareable-observatory.html", "shareable-ir.json"))
        new = f"<title>TokenBlame v{tokenblame.__version__} "
        self.assertIn(new, page.read_text(encoding="utf-8"))
        self.assertNotIn("older version", self.run_tb("build")[0])
        page.write_text(page.read_text(encoding="utf-8").replace(new, "<title>TokenBlame v3.1.2 "), encoding="utf-8")
        data.write_text(json.dumps({"feed": [{"session_list": [{"model": "acme", "epoch_sec": 1.0}]}]}), encoding="utf-8")
        before = page.read_bytes(), data.read_bytes()
        for argv in ((), ("build",), ("open", "--shareable", "--dry-run")):
            with self.subTest(argv):
                said = [line for line in "".join(self.run_tb(*argv)).splitlines() if "older version" in line]
                self.assertEqual([str(p) in "".join(said) for p in (page, data)], [True, True])
        self.assertEqual(len(json.loads(self.run_tb("build", "--json")[0])["old_shared_files"]), 2)
        self.assertEqual((page.read_bytes(), data.read_bytes()), before)
        self.assertNotIn("older version", self.run_tb("build", "--shareable")[0])  # made again

    def test_an_export_names_what_it_could_not_read(self):
        row = self.request("s2", iso(T0))
        jsonl(self.home / ".claude/projects/p/bad.jsonl", [{**row, "message": {**row["message"], "usage": {"input_tokens": 5}}}])
        for more in ((), ("--with-commits",), ("--json",)):
            out, err = self.run_tb("export-ledger", *more)
            self.assertIn("WARNING", err, more)
            self.assertIn("output_tokens", err, more)
            self.assertNotIn("WARNING", out, more)


@unittest.skipIf(os.name == "nt", POSIX)
class TerminalAndUnknownLogs(unittest.TestCase):
    CONTROL = "[\0-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e]"
    NEW = {"schema": "v9", "kind": "turn", "u": {"in": 900, "out": 77}}  # a row as no agent writes it today

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="tb-other-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def test_no_command_prints_a_control_character(self):
        w = World(self.folder / "home", "\x1b[31mRED\x07\x9b31m\u202e").all_agents()
        args, env = w.settings()
        h, bad = w.home, w.home / "bad.jsonl"
        jsonl(bad, [{**json.loads((h / "remote.jsonl").read_text(encoding="utf-8")), "started_at": "\x1b]0;x\x07"}])
        sess, ago = "sess_" + "a" * 20, [iso(planted_home.NOW - dt.timedelta(hours=n)) for n in (3, 2)]
        jsonl(h / ".claude/projects/items/w1.jsonl", [  # `items` prints a title only beside a session that worked on it
            {"type": "user", "sessionId": "w1", "timestamp": ago[0], "message": {"role": "user", "content": (
                f"You are working inside Orca. You are a dispatched worker.\nYour Orca session ID is: {sess}\n\n"
                f"orca send --from {sess} --to x --task-id task_abc --dispatch-id ctx_abc\n")}},
            {"type": "assistant", "sessionId": "w1", "timestamp": ago[1], "requestId": "r", "message": {
                "id": "m", "role": "assistant", "model": "claude-opus-5", "content": [], "usage": {"input_tokens": 50, "output_tokens": 70}}}])
        (h / "items.json").write_text(json.dumps({"items": [
            {"number": 5, "title": "\r" + w.P("item", "title"), "status": "open",
             "links": [{"kind": "dispatch", "ref": "ctx_abc", "latest": "ctx_abc"}]}]}), encoding="utf-8")
        commands = [["build", *args], [], ["build"], ["build", "--json"], ["build", "--import-ledger", str(bad)], ["summary"],
                    ["summary", "--json"], ["items", "--items-json", str(h / "items.json")], ["bloat", "--no-refresh"], ["doctor"],
                    ["doctor", "--json"], ["observations"], ["quota", "--quota-file", str(h / "quota.json"), "--no-refresh"],
                    ["prescribe"], ["roi", "--include-heuristics"], ["open", "--dry-run"], ["export-ledger"],
                    ["export-ledger", "--no-refresh"], ["attribution-v3", "--out-dir", str(h / "v3")],
                    *(["precheck-burn", "--format", form, "--defer-ack", "--no-refresh", "--days", "9", "--min-output", "10"]
                      for form in ("json", "ko"))]
        seen = set()  # the commands that had a planted text on the screen
        for argv in commands:
            r = tb(h, *argv, **env)
            text = (r.stdout + r.stderr).decode("utf-8")
            name = " ".join(argv[:3])
            with self.subTest(name, code=r.returncode):
                self.assertFalse(re.findall(self.CONTROL, text))
                self.assertNotIn("Traceback", text)
                self.assertNotIn("usage: ", text)  # the command did run
            if "ZQMARK" in text:
                seen.add(name)
        self.assertGreaterEqual(seen, {"", "summary", f"items --items-json {h / 'items.json'}", "bloat --no-refresh",
                                       f"quota --quota-file {h / 'quota.json'}", "precheck-burn --format json", "precheck-burn --format ko"})

    def logs(self, h, rows, message):
        """One log of each agent with these `rows`; in a store of sessions one message with the content `message`."""
        jsonl(h / ".claude/projects/p/s.jsonl", rows["claude"])
        jsonl(h / ".codex/sessions/2026/12/24/rollout-2026-12-24T06-07-13-aa.jsonl", rows["codex"])
        jsonl(h / ".gemini/antigravity/brain/c1/.system_generated/logs/transcript.jsonl", rows["antigravity"])
        jsonl(h / ".copilot/session-state/c1/events.jsonl", rows["copilot"])
        jsonl(h / ".qwen/projects/p/chats/q.jsonl", rows["qwen"])
        for path, doc in ((".gemini/tmp/p/chats/session-1.json", rows["gemini_cli"]),
                          (".cline/data/tasks/k1/ui_messages.json", rows["cline"]),
                          (".cline/data/sessions/k2/k2.json", {"session_id": "k2"}),
                          (".cline/data/sessions/k2/k2.messages.json", {"messages": [message]})):
            planted_home.mkdir((h / path).parent)
            (h / path).write_text(json.dumps(doc), encoding="utf-8")
        for name, (sess, msg, part) in {"opencode": ("session_v2", "session_message", "session_part"),
                                        "kilo": ("session", "message", "part")}.items():
            db, at = h / f".local/share/{name}/{name}.db", ms(T0)
            table(db, sess, [{"id": "s", "directory": str(h / "work"), "parent_id": None, "version": "1", "time_created": at,
                              "project_id": "p"}])
            table(db, msg, [{"id": "m", "session_id": "s", "type": message.get("role", "turn"), "seq": 1, "time_created": at,
                             "data": json.dumps(message)}])
            table(db, part, [{"id": "p", "message_id": "m", "session_id": "s", "type": "text", "ordinal": 1, "time_created": at,
                              "data": json.dumps({"type": "text"})}])

    def test_a_log_in_which_nothing_is_recognised_is_named(self):
        h, lines = self.folder / "new", ("claude", "codex", "antigravity", "copilot", "qwen")
        self.logs(h, {**dict.fromkeys(lines, [self.NEW] * 3), "gemini_cli": {"v9": [self.NEW]}, "cline": [self.NEW]}, self.NEW)
        jsonl(h / ".codex/sessions/2026/12/24/rollout-2026-12-24T06-07-14-bb.jsonl", [self.NEW])
        for _ in range(2):  # also when the empty result comes from the cache
            r = tb(h, "build", "--json")
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            found = {w["agent"]: w["records"] for w in json.loads(r.stdout)["totals"].get("format_warnings", [])
                     if w["problem"] == log_format.NOTHING_KNOWN}
            self.assertEqual(found, {**dict.fromkeys((*lines, "gemini_cli", "opencode", "kilo"), 1), "codex": 2, "cline": 2})
        self.assertIn("codex (version unknown): 2 log files with no record of a kind that this version knows",
                      tb(h, "build").stdout.decode("utf-8"))

    def test_a_session_that_was_just_opened_is_ordinary(self):
        h, at = self.folder / "quiet", iso(T0)
        self.logs(h, {
            "claude": [{"type": "user", "sessionId": "s", "timestamp": at, "message": {"role": "user", "content": "hi"}}],
            "codex": [{"timestamp": at, "type": "session_meta", "payload": {"id": "a", "cwd": str(h / "work")}}],
            "antigravity": [{"step_index": 0, "type": "USER_INPUT", "created_at": at, "content": "x"}],
            "copilot": [{"type": "session.start", "timestamp": at, "data": {"sessionId": "c1"}}],
            "qwen": [{"uuid": "a", "sessionId": "q", "timestamp": at, "type": "user", "message": {"parts": []}}],
            "gemini_cli": {"sessionId": "a", "startTime": at, "messages": []},
            "cline": [{"ts": ms(T0), "type": "say", "say": "text", "text": "x"}],
        }, {"role": "user"})
        for _ in range(2):
            r = tb(h, "build", "--json")
            self.assertEqual(r.returncode, 0, r.stderr.decode())
            self.assertFalse(json.loads(r.stdout)["totals"].get("format_warnings"))


class ModelNames(unittest.TestCase):
    PUBLIC = ("claude-opus-5-5", "claude-opus-4@20250514", "gpt-5.5", "o3", "o4-mini", "gemini-2.5-pro", "qwen3:8b", "us.anthropic.claude-opus-4-5-v1:0",
              "codex-unknown", "local-model-0a1b2c")
    PRIVATE = ("zoe@studio", "root@10.1.2.3", "10.1.2.3:8000", "llama.local:8080", "llama:11434", "/Users/zoe/m.gguf", "acme-gpt-5",
               "https://acme.example/v1", "ft:acme-base:acme::x1", "ft:/acme/m:acme::x1", "qwen@acme")

    def test_public_names_stay_and_others_become_an_alias(self):
        for name in (*self.PUBLIC, *redact.MODEL_RATE_CARD_PER_1M):
            self.assertEqual(redact.public_model_name(name, "s"), name)
        for name in self.PRIVATE:
            alias = redact.public_model_name(name, "s")
            self.assertRegex(alias, r"^local-model-[0-9a-f]{6}$", name)
            self.assertEqual(redact.public_model_name(alias, "other"), alias)
            self.assertNotEqual(redact.public_model_name(name, "other"), alias)

    def test_a_long_number_or_an_address_in_a_model_name_becomes_an_alias(self):
        for name in ("gpt-5-975318", "claude-u864297", "claude-20251399", "qwen:8473-chat", "gpt@10-79-83-91", "gpt@4711"):
            self.assertRegex(redact.public_model_name(name, "s"), r"^local-model-[0-9a-f]{6}$", name)
        for name in ("claude-sonnet-4-5@20250929", "claude-3-5-sonnet-20241022", "gpt-4-0613", "gpt-5-2025-08-07", "qwen3:30b-a3b",
                     "gemini-2.0-flash-001", "deepseek-r1:671b", "mistral-large-2411", "us.anthropic.claude-sonnet-4-5-20250929-v1:0"):
            self.assertEqual(redact.public_model_name(name, "s"), name)

    def test_a_fine_tuned_model_keeps_its_family(self):
        one, two = (redact.public_model_name(f"ft:gpt-5.5:acme-corp:{x}:abc", "s") for x in ("billing", "support"))
        self.assertRegex(one, r"^fine-tuned-gpt-5\.5-[0-9a-f]{6}$")
        self.assertNotEqual(one, two)
        self.assertEqual(redact.public_model_name(one, "other"), one)

    @staticmethod
    def row(model, timestamp="2026-12-01T10:00:00Z", **salt):
        record = harvesters.SessionRecord(session_id="s1", provider="opencode", model=model, status="MEASURED", bucket_fidelity="4_bucket",
                                          day="2026-12-01", timestamp=timestamp, request_count=1,
                                          buckets=harvesters.TokenBuckets(uncached_input=5, visible_output=7))
        (out,) = ledger.export_ledger_records([record], **salt)
        return out

    def test_no_private_name_in_a_ledger(self):
        for name in self.PRIVATE:
            with self.subTest(name):
                out = self.row(name)
                self.assertRegex(out["model"], r"^local-model-[0-9a-f]{6}$")
                self.assertNotIn("acme", json.dumps(out))

    def test_a_time_kept_by_an_older_version_stops_no_export(self):
        for text in ("ZQ next tuesday", "0001-01-01T00:00:00+14:00", "1961-04-12T06:07:00Z"):
            with self.subTest(text):
                out = self.row("gpt-5.5", timestamp=text)
                self.assertEqual((out["started_at"], out["ended_at"]), ("1970-01-01T00:00:00+00:00",) * 2)
                ledger.parse_ledger_row(json.dumps(out))  # and the file can be read again

    def test_the_alias_in_a_ledger_needs_a_secret(self):
        with tempfile.TemporaryDirectory() as td:
            one, again = ledger.export_salt(Path(td)), ledger.export_salt(Path(td))
            self.assertEqual(one, again)
            self.assertRegex(one, r"^[0-9a-f]{32}$")
            if os.name != "nt":
                self.assertEqual(_mode(Path(td) / "export_salt"), 0o600)
            (Path(td) / "export_salt").write_bytes(b"\xff not a salt")
            self.assertRegex(ledger.export_salt(Path(td)), r"^[0-9a-f]{32}$")
        self.assertNotEqual(self.row("acme-gpt-5", salt="a")["model"], self.row("acme-gpt-5", salt="b")["model"])

    def test_an_old_and_a_new_export_of_a_session_count_once(self):
        new, other = self.row("acme-gpt-5", salt="a"), self.row("acme-gpt-5", salt="b")
        old = {**new, "model": "acme-gpt-5"}
        with tempfile.TemporaryDirectory() as td:
            paths = []
            for i, row in enumerate((old, new, other)):
                paths.append(Path(td) / f"{i}.jsonl")
                paths[-1].write_text(json.dumps(row) + "\n", encoding="utf-8")
            merged, meta = ledger.merge_sessions_with_ledgers([], paths)
            self.assertEqual((len(merged), meta["deduplicated_rows"]), (1, 2))
            paths[0].write_text(json.dumps({**old, "model": "gpt-5.5"}) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "disagree on model"):
                ledger.merge_sessions_with_ledgers([], paths)


@unittest.skipIf(os.name == "nt", POSIX)
class NewAgentsOn313(unittest.TestCase):
    """Where 3.1.3 and the five new agent readers meet: unreadable times, equal left-out counts, and no leaks."""

    AGENTS = ("copilot", "kilo", "qwen", "goose", "cline")
    PRIVATE_MODELS = {
        "copilot": "gpt-5-975318",
        "kilo": "gpt@4711",
        "qwen": "qwen:8473-chat",
        "goose": "claude-u864297",
        "cline": "claude-20251399",
    }

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="tb-new313-")).resolve()
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    @staticmethod
    def _seed_agent(home: Path, agent: str, *, cwd: str = "/w", model: str = "gpt-5.5", with_bad_times: bool = False) -> None:
        ok_iso, ok_ms, ok_sec = iso(T0), ms(T0), int(T0.timestamp())
        if agent == "copilot":
            cases = [("ok", ok_iso, ok_iso, 100, 20)]
            if with_bad_times:
                cases += [("garbled", ok_iso, "ZQ next tuesday", 100, 15), ("undated", "", "", 50, 10)]
            for sid, start_ts, use_ts, inp, outp in cases:
                jsonl(home / ".copilot/session-state" / sid / "events.jsonl", [
                    {"type": "session.start", "timestamp": start_ts, "data": {"sessionId": sid, "context": {"cwd": cwd}}},
                    {"type": "session.usage_record", "timestamp": use_ts, "data": {"usage": {
                        "model": model, "inputTokens": inp, "outputTokens": outp,
                        "cacheReadTokens": 0, "cacheWriteTokens": 0, "reasoningTokens": 0}}}])
        elif agent == "kilo":
            db = home / ".local/share/kilo/kilo.db"
            sess, msgs, parts = [], [], []
            sess.append({"id": "ok", "directory": cwd, "parent_id": None, "version": "7.1", "time_created": ok_ms, "project_id": "p"})
            msgs.append({"id": "m1", "session_id": "ok", "time_created": ok_ms, "data": json.dumps({
                "role": "assistant", "modelID": model, "time": {"created": ok_ms, "completed": ok_ms}})})
            parts.append({"id": "p1", "message_id": "m1", "session_id": "ok", "time_created": ok_ms, "data": json.dumps({
                "type": "step-finish", "model": {"modelID": model}, "time": {"end": ok_ms},
                "tokens": {"input": 100, "output": 20, "reasoning": 0, "cache": {"read": 0, "write": 0}}})})
            if with_bad_times:
                sess.append({"id": "garbled", "directory": cwd, "parent_id": None, "version": "7.1", "time_created": ok_ms, "project_id": "p"})
                msgs.append({"id": "m2", "session_id": "garbled", "time_created": ok_ms, "data": json.dumps({
                    "role": "assistant", "modelID": model, "time": {"created": "ZQ next tuesday", "completed": ok_ms}})})
                sess.append({"id": "undated", "directory": cwd, "parent_id": None, "version": "7.1", "time_created": None, "project_id": "p"})
                msgs.append({"id": "m3", "session_id": "undated", "time_created": None, "data": json.dumps({
                    "role": "assistant", "modelID": model, "time": {}})})
                parts.append({"id": "p3", "message_id": "m3", "session_id": "undated", "time_created": None, "data": json.dumps({
                    "type": "step-finish", "model": {"modelID": model}, "time": {},
                    "tokens": {"input": 50, "output": 10, "reasoning": 0, "cache": {"read": 0, "write": 0}}})})
            for tbl_name, rows in (("session", sess), ("message", msgs), ("part", parts)):
                table(db, tbl_name, rows)
        elif agent == "qwen":
            cases = [("ok", ok_iso, 100, 20)]
            if with_bad_times:
                cases += [("garbled", "ZQ next tuesday", 100, 15), ("undated", "", 50, 10)]
            for sid, ts_val, inp, outp in cases:
                jsonl(home / ".qwen/projects/p/chats" / f"{sid}.jsonl", [{
                    "type": "assistant", "sessionId": sid, "uuid": f"u-{sid}", "model": model, "cwd": cwd, "timestamp": ts_val,
                    "usageMetadata": {"promptTokenCount": inp, "candidatesTokenCount": outp,
                                      "cachedContentTokenCount": 0, "thoughtsTokenCount": 0, "totalTokenCount": inp + outp}}])
        elif agent == "goose":
            db = home / "goose-root/data/sessions/sessions.db"
            sess = [{"id": "ok", "working_dir": cwd, "session_type": "user", "parent_session_id": None,
                     "created_at": T0.strftime("%Y-%m-%d %H:%M:%S"), "provider_name": "anthropic",
                     "model_config_json": None, "accumulated_input_tokens": None}]
            led = [{"session_id": "ok", "created_timestamp": ok_sec, "model": model, "cost_source": "provider_reported",
                    "total_tokens": 120, "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 0, "cache_write_tokens": 0}]
            if with_bad_times:
                sess += [{"id": "garbled", "working_dir": cwd, "session_type": "user", "parent_session_id": None,
                          "created_at": T0.strftime("%Y-%m-%d %H:%M:%S"), "provider_name": "anthropic",
                          "model_config_json": None, "accumulated_input_tokens": None},
                         {"id": "undated", "working_dir": cwd, "session_type": "user", "parent_session_id": None,
                          "created_at": "", "provider_name": "anthropic", "model_config_json": None, "accumulated_input_tokens": None}]
                led += [{"session_id": "garbled", "created_timestamp": "ZQ next tuesday", "model": model, "cost_source": "provider_reported",
                         "total_tokens": 115, "input_tokens": 100, "output_tokens": 15, "cache_read_tokens": 0, "cache_write_tokens": 0},
                        {"session_id": "undated", "created_timestamp": None, "model": model, "cost_source": "provider_reported",
                         "total_tokens": 60, "input_tokens": 50, "output_tokens": 10, "cache_read_tokens": 0, "cache_write_tokens": 0}]
            table(db, "sessions", sess)
            table(db, "usage_ledger", led)
        elif agent == "cline":
            cases = [("ok", ok_ms, 100, 20)]
            if with_bad_times:
                cases += [("garbled", "ZQ next tuesday", 100, 15), ("undated", None, 50, 10)]
            for sid, ts_val, inp, outp in cases:
                d = planted_home.mkdir(home / ".cline/data/sessions" / sid)
                if sid == "ok":
                    (d / f"{sid}.json").write_text(json.dumps({"session_id": sid, "started_at": ok_iso, "cwd": cwd}), encoding="utf-8")
                (d / f"{sid}.messages.json").write_text(json.dumps({"version": 1, "origin": {"mode": "cli"}, "messages": [{
                    "id": f"m-{sid}", "role": "assistant", "ts": ts_val, "modelInfo": {"id": model, "provider": "anthropic"},
                    "metrics": {"inputTokens": inp, "outputTokens": outp, "cacheReadTokens": 0, "cacheWriteTokens": 0}}]}), encoding="utf-8")

    def test_unreadable_time_stops_no_command_and_left_out_counts_match_for_new_agents(self):
        undated_pat = r"WARNING records without a readable time: 1\b.* 60 tokens"
        odd_pat = r"WARNING .*\b1 unreadable record left out\b"
        for agent in self.AGENTS:
            with self.subTest(agent=agent):
                home = self.folder / f"time-{agent}"
                self._seed_agent(home, agent, with_bad_times=True)
                b_out, b_err = self._run(home, "build", "--shareable")
                self.assertRegex(b_out, undated_pat)
                self.assertRegex(b_out, odd_pat)
                for name in ("shareable-ir.json", "shareable-observatory.html"):
                    self.assertNotIn("ZQ", (home / "tb-data" / name).read_text(encoding="utf-8"))
                for argv in (("summary",), ("summary", "--days", "9", "--json"), ("bloat", "--no-refresh")):
                    s_out, s_err = self._run(home, *argv)
                    self.assertRegex(s_err, undated_pat)
                    self.assertNotIn("ZQ", s_out + s_err)
                for more, kept in (((), 180), (("--with-commits",), 180), (("--no-refresh",), 120), (("--since", "2020-01-01"), 120)):
                    l_out, l_err = self._run(home, "export-ledger", *more)
                    self.assertEqual(sum(r["uncached_input"] + r["visible_output"] for r in map(json.loads, l_out.splitlines())), kept)
                    self.assertNotIn("ZQ", l_out + l_err)
                    if more != ("--since", "2020-01-01"):
                        self.assertRegex(l_err, odd_pat)
                    self.assertRegex(l_err, undated_pat if kept == 120 else r"WARNING 1 of 2 sessions .*\(records: 1\).*1970-01-01 \(60 tokens\)")

    def test_no_private_model_folder_or_commit_time_of_new_agents_in_shared_outputs(self):
        home = planted_home.mkdir(self.folder / "leaks")
        commit_times = []
        for idx, agent in enumerate(self.AGENTS):
            repo_dir = planted_home.mkdir(home / "projects" / f"zqxrepo-{agent}")
            planted_home.git(repo_dir, "init", "-q", home=home)
            planted_home.git(repo_dir, "config", "user.name", "zoe", home=home)
            planted_home.git(repo_dir, "config", "user.email", "zoe@mail.example", home=home)
            (repo_dir / "main.py").write_text(f"x = {idx}\n", encoding="utf-8")
            planted_home.git(repo_dir, "add", "-A", home=home)
            when = T0.replace(minute=12, second=21 + idx)
            planted_home.git(repo_dir, "commit", "-q", "-m", f"work {idx}", when=when, home=home)
            commit_times.append(when)
            work_dir = planted_home.mkdir(repo_dir / f"zqxwork-{agent}")
            self._seed_agent(home, agent, cwd=str(work_dir), model=self.PRIVATE_MODELS[agent])
        outputs: dict[str, str] = {}
        for view in ("public", "workbench"):
            self._run(home, "build", "--shareable", "--view", view, "--full-feed")
            for name in ("shareable-ir.json", "shareable-observatory.html"):
                outputs[f"{view}:{name}"] = (home / "tb-data" / name).read_text(encoding="utf-8")
        outputs["ledger"] = self._run(home, "export-ledger", "--with-commits")[0]
        outputs["ledger-store"] = self._run(home, "export-ledger", "--no-refresh")[0]
        private_text = (home / "tb-data/observatory-ir.json").read_text(encoding="utf-8")
        private_ir = json.loads(private_text)
        self.assertEqual({m["provider"] for m in private_ir["models"]}, set(self.AGENTS))
        for agent, pmod in self.PRIVATE_MODELS.items():
            self.assertIn(pmod, private_text)
            self.assertIn(f"zqxrepo-{agent}", private_text)
        wb_ir = json.loads(outputs["workbench:shareable-ir.json"])
        self.assertEqual({m["provider"] for m in wb_ir["models"]}, set(self.AGENTS))
        linked = {o for f in wb_ir["feed"] for s in f["session_list"] for o in s["linked_oids"]}
        self.assertEqual(len(linked), len(self.AGENTS))
        zone = dt.timezone(dt.timedelta(hours=5, minutes=45))
        forbidden = [*self.PRIVATE_MODELS.values(), "975318", "gpt@4711", "8473-chat", "u864297", "20251399", "zqxrepo", "zqxwork"]
        for when in commit_times:
            forbidden += [str(int(when.timestamp())), when.strftime("T%H:%M:%S"), when.astimezone(zone).strftime("T%H:%M:%S")]
        for label, text in outputs.items():
            for needle in forbidden:
                self.assertNotIn(needle, text, f"{label}: {needle}")

    def _run(self, home: Path, *argv: str) -> tuple[str, str]:
        r = tb(home, *argv)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace"))
        return r.stdout.decode("utf-8"), r.stderr.decode("utf-8")


if __name__ == "__main__":
    unittest.main()
