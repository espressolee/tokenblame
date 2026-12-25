"""3.1.1: a build where a folder cannot be opened (Windows, Python 3.13), the costs of an imported ledger, and what
a ledger file from somewhere else can do to the page, the JSON and the memory."""
from __future__ import annotations

import ast
import contextlib
import datetime as dt
import errno
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_tb1_incremental import World
import tokenblame
from tokenblame import cli, fsutil, harvesters, ledger, quota, redact, render, store


@contextlib.contextmanager
def windows_313():
    """What Windows with Python 3.13 does differently here: `os.fchmod` exists, the POSIX open flags do not, and
    `os.open` refuses a folder."""
    real = os.open

    def no_folders(path, *a, **kw):
        if not isinstance(path, int) and os.path.isdir(path):
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, *a, **kw)

    names = ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK", "O_CLOEXEC")
    saved = {n: getattr(os, n) for n in names if hasattr(os, n)}
    # A Windows before 3.13 has no `os.fchmod`, and its `os.chmod` takes no file number: there the stand-in does nothing.
    fchmod = getattr(os, "fchmod", lambda fd, mode: None)
    with mock.patch.object(os, "open", no_folders), mock.patch.object(os, "fchmod", fchmod, create=True), \
            mock.patch.multiple(fsutil, _NOFOLLOW=0, _NONBLOCK=0, _CLOEXEC=0), \
            mock.patch.multiple(harvesters, _O_NOFOLLOW=0, _O_DIRECTORY=0, _O_NONBLOCK=0, _O_CLOEXEC=0):
        for n in saved:
            delattr(os, n)
        try:
            yield
        finally:
            for n, v in saved.items():
                setattr(os, n, v)


class FoldersThatCannotBeOpened(unittest.TestCase):
    def test_the_private_folder_and_file_helpers(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td).resolve() / "a" / "b"
            with windows_313():
                fsutil.ensure_private_dir(folder)
                os.close(fsutil.open_private_file(folder / "x.jsonl"))
            self.assertTrue((folder / "x.jsonl").is_file())

    def test_build_export_and_import(self):
        w = World(self)
        w.commit(w.repos[0])
        (w.claude / "s.jsonl").write_text(w.claude_lines("s", w.repos[0]), encoding="utf-8")
        file = w.home / "ledger.jsonl"
        with windows_313(), contextlib.redirect_stdout(io.StringIO()):
            cli.build_command(None, None, w.out)
            self.assertEqual(cli.main(["export-ledger", "--out-dir", str(w.out), "--output", str(file)]), 0)
            cli.build_command(None, None, w.home / "out2", import_ledgers=[file])
        self.assertEqual(len(store.query_window_rows(w.home / "out2" / "observatory.sqlite")), 1)


class CostsOfAnImport(unittest.TestCase):
    """The parts of a session must cost what the session costs, within the rounding of the export."""

    @staticmethod
    def row(total, *parts) -> str:
        def one(model, usd, n):
            return {"model": model, "started_at": "2026-12-24T10:00:00Z", "ended_at": "2026-12-24T10:00:00Z",
                    "turn_count": n, "uncached_input": n, "cache_write": 0, "cached_read": 0, "visible_output": n,
                    "reasoning_output": 0, "api_equiv_cost_usd": usd}
        return json.dumps({"schema_version": ledger.LEDGER_SCHEMA_VERSION, "provider": "claude", "session_id": "s",
                           "host_tag": None, **one("m0", total, len(parts)),
                           "parts": [one(f"m{i}", usd, 1) for i, usd in enumerate(parts)]})

    def test_a_wrong_sum_is_refused(self):
        for total, parts in ((1.0, (0.4, 0.5)), (1.0, (0.4, 0.6002)), (0.0, (0.4,)), (None, (0.4, None)),
                             (0.4, (None, None)), (0.0, (1e308, 1e308))):
            with self.subTest(total=total, parts=parts), self.assertRaisesRegex(ValueError, "api_equiv_cost_usd"):
                ledger.parse_ledger_row(self.row(total, *parts))

    def test_rounding_and_missing_prices_are_allowed(self):
        for total, parts in ((1.0, (0.4, 0.6)), (0.0001, (0.0000501,)), (0.0, (0.00005,)), (0.4, (0.4, None)),
                             (None, (None, None)), (0.0, (0.0,)), (123456789.1235, (123456789.1234567,))):
            with self.subTest(total=total, parts=parts):
                self.assertEqual(len(ledger.parse_ledger_row(self.row(total, *parts))["parts"]), len(parts))

    def test_what_the_export_writes_always_passes(self):
        for n in (1, 2, 3, 500):
            for usd in (None, 0.0, 0.00004999, 0.12345678, 17.00005):
                recs = [ledger.SessionRecord(
                    session_id="s", provider="claude", model=f"m{i % 3}", status="MEASURED", bucket_fidelity="4_bucket",
                    day="2026-12-24", timestamp="2026-12-24T10:00:00Z", epoch_sec=1.0 + i, request_count=1,
                    imported_cost_usd=None if i % 7 == 3 else usd) for i in range(n)]
                with self.subTest(n=n, usd=usd):
                    (row,) = ledger.export_ledger_records(recs)
                    ledger.parse_ledger_row(json.dumps(row))


def line(sid: int, day: str, cost=0.01, **more) -> str:
    return json.dumps({"schema_version": ledger.LEDGER_SCHEMA_VERSION, "provider": "claude",
                       "session_id": f"sess-{sid:012x}", "host_tag": "ci", "model": "claude-opus-5-6",
                       "started_at": f"{day}T00:00:00Z", "ended_at": f"{day}T00:01:00Z", "turn_count": 1,
                       "uncached_input": 1, "cache_write": 0, "cached_read": 0, "visible_output": 1,
                       "reasoning_output": 0, "api_equiv_cost_usd": cost, **more}) + "\n"


class FilesFromSomewhereElse(unittest.TestCase):
    def setUp(self):
        self.w = World(self)
        self.file = self.w.home / "foreign.jsonl"

    def main(self, *args) -> tuple[int, str]:
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main([str(a) for a in args])
        return code, err.getvalue()

    def build(self, *lines) -> tuple[int, str]:
        self.file.write_text("".join(lines), encoding="utf-8")
        return self.main("build", "--import-ledger", self.file, "--out-dir", self.w.out)

    def test_the_two_lines_of_the_check_are_refused(self):
        code, err = self.build(line(1, "1900-01-01", 1e308), line(2, "2100-01-01", 1e308))
        self.assertEqual(code, 2, err)
        self.assertFalse((self.w.out / "observatory.html").exists())

    def test_cost_and_dates_have_bounds(self):
        soon = dt.datetime.now(dt.timezone.utc).date()
        for day, cost, word in (("2026-12-01", 1.1e9, "api_equiv_cost_usd"), ("1969-12-31", 1, "1970"),
                                ("0001-01-01", 1, "1970"), ("9999-12-31", 1, "clock"),
                                (str(soon + dt.timedelta(days=3)), 1, "clock")):
            with self.subTest(day=day, cost=cost), self.assertRaisesRegex(ValueError, word):
                ledger.parse_ledger_row(line(1, day, cost))
        for day, cost in (("2026-12-01", 1e9), ("1970-01-01", 1), (str(soon), 1)):  # 1970: a log without any time
            with self.subTest(day=day, cost=cost):
                ledger.parse_ledger_row(line(1, day, cost))

    def test_a_sum_that_is_not_finite_never_reaches_a_file(self):
        with mock.patch.object(ledger, "_MAX_COST_USD", float("inf")):
            code, err = self.build(line(1, "2026-12-01", 1e308), line(2, "2026-12-02", 1e308))
        self.assertEqual(code, 2, err)
        self.assertIn("JSON", err)
        self.assertEqual([p.name for p in self.w.out.glob("observatory*")], [])
        with self.assertRaises(ValueError):
            ledger.write_ledger_jsonl(self.w.home / "x.jsonl", [{"a": float("inf")}])
        saved = self.w.home / "q.json"
        quota.save_quota_file(saved, {"a": 1})
        with self.assertRaises(ValueError):
            quota.save_quota_file(saved, {"a": float("nan")})
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8")), {"a": 1})

    def test_a_long_span_is_cut_on_the_page_and_the_page_says_so(self):
        code, err = self.build(line(1, "1970-01-02"), line(2, "2026-12-01"))
        self.assertEqual(code, 0, err)
        html = (self.w.out / "observatory.html").read_text(encoding="utf-8")
        self.assertLessEqual(html.count('class="heat-cell"'), render.MAX_HEATMAP_DAYS)
        self.assertLess(len(html), 1_000_000)
        self.assertIn('id="heat-window"', html)
        self.assertIn('data-day="2026-12-01"', html)
        ir = json.loads((self.w.out / "observatory-ir.json").read_text(encoding="utf-8"))
        self.assertEqual(ir["totals"]["measured_buckets"]["generated_output"], 2)  # the totals keep both

    def test_a_normal_span_is_drawn_whole_without_a_note(self):
        self.assertEqual(self.build(line(1, "2024-12-20"), line(2, "2026-12-01"))[0], 0)
        html = (self.w.out / "observatory.html").read_text(encoding="utf-8")
        self.assertIn('data-day="2024-12-20"', html)
        self.assertNotIn('id="heat-window"', html)

    def test_a_file_that_is_too_large_is_refused_before_it_is_read(self):
        with self.file.open("wb") as f:
            f.truncate(ledger.MAX_LEDGER_BYTES + 1)
        with mock.patch.object(ledger, "parse_ledger_row", side_effect=AssertionError("was read")), \
                self.assertRaisesRegex(ValueError, "larger than 64 MiB.*several times"):
            ledger.load_imported_ledgers([self.file])

    def test_a_deeply_nested_line_is_refused_like_any_other(self):
        good = line(1, "2026-12-01")
        # Python 3.11 reads about 1,000 levels, 3.12 and 3.13 about 10,000: the last two get past the reader there.
        for name, bad in (("list", "[" * 15_000 + "1" + "]" * 15_000), ("dict", '{"a":' * 15_000 + "1" + "}" * 15_000),
                          *((k, line(2, "2026-12-01", **{k: "NEST"}).replace('"NEST"', "[" * 5000 + "]" * 5000))
                            for k in ("model", "schema_version", "speed_tier", "turn_count", "parts",
                                      "api_equiv_cost_usd"))):
            self.file.write_text(good + bad.strip() + "\n", encoding="utf-8")
            for command in ("build", "quota", "bloat"):
                more = ("--reset-anchor", "Sat 18:00") if command == "quota" else ()
                with self.subTest(name=name, command=command):
                    code, err = self.main(command, "--import-ledger", self.file, "--out-dir", self.w.out, *more)
                    self.assertEqual(code, 2, err[-300:])
                    self.assertIn(f"{self.file}:2: ", err)
                    self.assertNotIn("[[", err)

    def test_bytes_that_are_not_utf8_name_the_file_and_the_line(self):
        self.file.write_bytes(line(1, "2026-12-01").encode() * 2 + b'{"model": "abc\xc3')
        code, err = self.main("build", "--import-ledger", self.file, "--out-dir", self.w.out)
        self.assertEqual(code, 2)
        self.assertIn(f"{self.file}:3: not valid UTF-8", err)

    @unittest.skipIf(os.name == "nt", "symbolic links need a special right on Windows")
    def test_links(self):
        self.file.write_text(line(1, "2026-12-01"), encoding="utf-8")
        link = self.w.home / "link.jsonl"
        link.symlink_to(self.file)
        self.assertEqual(len(ledger.load_imported_ledgers([link])), 1)  # reading through a link is allowed
        code, err = self.main("export-ledger", "--out-dir", self.w.out, "--output", link)
        self.assertEqual(code, 2)
        self.assertIn("symbolic link", err)
        self.assertEqual(self.file.read_text(encoding="utf-8"), line(1, "2026-12-01"))
        code, err = self.main("export-ledger", "--out-dir", self.w.out, "--output", self.w.home)
        self.assertEqual(code, 2)
        self.assertIn("cannot write", err)

    def test_parts_lie_within_the_session(self):
        def one(start, end, n):
            return {**json.loads(line(1, "2026-12-01", float(n))), "started_at": f"2026-12-01T{start}Z",
                    "ended_at": f"2026-12-01T{end}Z", "turn_count": n, "uncached_input": n, "visible_output": n}
        for start, end, good in (("10:00:00", "11:00:00", True), ("10:30:00", "10:30:00", True),
                                 ("09:59:59", "10:30:00", False), ("10:30:00", "11:00:01", False)):
            row = {**one("10:00:00", "11:00:00", 2), "parts": [one("10:00:00", "11:00:00", 1), one(start, end, 1)]}
            with self.subTest(start=start, end=end):
                if good:
                    ledger.parse_ledger_row(json.dumps(row))
                else:
                    with self.assertRaisesRegex(ValueError, "outside"):
                        ledger.parse_ledger_row(json.dumps(row))

    def test_the_export_writes_parts_within_the_session(self):
        # Dict rows round `epoch_sec` to milliseconds; the text of the time keeps all digits.
        times = ["2026-12-01T10:00:00.000400Z", "2026-12-01T10:00:00.000100Z", "2026-12-01T18:00:00.0003+08:00"]
        for order in (times, times[::-1], times[1:] + times[:1]):
            recs = [ledger.SessionRecord(
                session_id="s", provider="claude", model=f"m{i}", status="MEASURED", bucket_fidelity="4_bucket",
                day="2026-12-01", timestamp=t, epoch_sec=quota.parse_iso_dt(t).timestamp(), request_count=1)
                for i, t in enumerate(order)]
            for rows in (recs, [r.to_dict() for r in recs]):
                (row,) = ledger.export_ledger_records(rows)
                with self.subTest(order=order, kind=type(rows[0]).__name__):
                    ledger.parse_ledger_row(json.dumps(row))


class WhatTheExportGivesAway(unittest.TestCase):
    KEYS = ("pypi-AgEIcHlwaS5vcmcCJDAwMDAwMDAw", "ASIAABCDEFGHIJKLMNOP", "whsec_0123456789abcdef")

    def test_key_shapes(self):
        for key in self.KEYS:
            with self.subTest(key=key):
                self.assertNotIn(key, ledger._sanitize_export_model(key))
                self.assertFalse(redact.is_plain_model_id(f"model-{key}"))
                with self.assertRaisesRegex(ValueError, "credential") as e:
                    ledger.sanitize_host_tag(key)
                self.assertNotIn(key, str(e.exception))
        for label in ("asia-northeast1", "asiapacific12", "pypi-publish", "pypi-agent-runner-01"):
            with self.subTest(label=label):
                self.assertEqual(ledger.sanitize_host_tag(label), label)

    def test_a_very_long_model_name_is_replaced(self):
        self.assertRegex(ledger._sanitize_export_model("m" * 129), r"^local-model-[0-9a-f]{6}$")
        longest = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
        self.assertEqual(ledger._sanitize_export_model(longest), longest)

    def test_since_does_not_repeat_what_it_refuses(self):
        for value in ("sk-secret-123", "0d", "00", "9" * 30, "99999999999d", 12345):
            with self.subTest(value=value), self.assertRaises(ValueError) as e:
                ledger.parse_since_epoch(value)
            self.assertNotIn(str(value), str(e.exception))

    def test_a_second_export_keeps_the_session_id(self):
        first = ledger._sanitize_session_id("11111111-aaaa-4bbb-8ccc-0123456789a1")
        self.assertRegex(first, r"^sess-[0-9a-f]{12}$")
        self.assertEqual(ledger._sanitize_session_id(first), first)


class TheExampleAndTheReadme(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]

    def test_a_pip_in_the_checkout_is_not_loaded(self):
        example = (self.ROOT / "docs" / "examples" / "ci-ledger.yml").read_text(encoding="utf-8")
        (found,) = re.findall(r"^ *python (.*)-m pip install (.*)$", example, re.M)
        self.assertEqual(found[1], f'"tokenblame=={tokenblame.__version__}"')
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "pip.py").write_text("print('HIJACKED')\n", encoding="utf-8")
            p = subprocess.run([sys.executable, *found[0].split(), "-m", "pip", "--version"], cwd=td,
                               capture_output=True, text=True)
        self.assertNotIn("HIJACKED", p.stdout)

    def test_every_git_call_of_the_program_takes_no_optional_locks(self):
        calls = 0
        for path in sorted((self.ROOT / "tokenblame").glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.List) and node.elts and getattr(node.elts[0], "value", None) == "git":
                    calls += 1
                    second = getattr(node.elts[1], "value", None) if len(node.elts) > 1 else None
                    self.assertEqual(second, "--no-optional-locks", f"{path.name}:{node.lineno}")
        self.assertGreater(calls, 20)

    def test_the_readme_names_what_the_page_shows(self):
        readme = (self.ROOT / "README.md").read_text(encoding="utf-8")
        for tier in ("EXACT_TRANSCRIPT_OID", "EXACT_HOOK_OID", "GIT_SHA_META", "TIME_WINDOW_HEURISTIC",
                     "EPISODE_DAY_MATCH", "RESULT_FILE"):
            shown = re.search(r">([^<]+)</span>", render._causality_badge(tier))[1]
            self.assertIn(f"`{shown}`", readme)
        self.assertNotIn("`1:1 HOOK`", readme)
        self.assertIn("`Unpriced`", readme)


if __name__ == "__main__":
    unittest.main()
