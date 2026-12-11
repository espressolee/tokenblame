"""P2: doctor names the missing opt-in settings and gives export lines derived from the harvest cache."""
from __future__ import annotations

import io
import os
from contextlib import redirect_stdout
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest import mock

from tokenblame import cli, optin
from tokenblame.config import path_patterns
from tokenblame.harvesters import IncrementalCache, harvest_cache_path
from tokenblame.hooks import run_doctor
from tokenblame.joiner import select_result_files
from tokenblame.schema import SessionRecord

OPT = ("TOKENBLAME_RESULT_ROOTS", "TOKENBLAME_REPORT_COMMAND", "TOKENBLAME_CONTROL_PLANE_PATHS")


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in OPT}
    env.update(extra)
    if "HOME" in extra:  # on Windows `~` and Path.home() read USERPROFILE, not HOME
        env["USERPROFILE"] = extra["HOME"]
    return env


def _cache_with(out: Path, td: Path, candidates: list[dict]) -> None:
    src = td / "transcript.jsonl"
    src.write_text("{}\n")
    rec = SessionRecord(session_id="s1", provider="claude", model="m", status="MEASURED", bucket_fidelity="4_bucket",
                        day="2026-12-09", timestamp="2026-12-09T00:00:00Z", epoch_sec=1.0, cwd=str(td),
                        result_candidates=candidates)
    cache = IncrementalCache(harvest_cache_path(out))
    cache.put(src, "claude", [rec])
    cache.conn.commit()
    cache.conn.close()


class TestOptionalSettings(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name).resolve()
        self.out = self.base / "out"
        self.out.mkdir()
        self.home = self.base / "home"
        self.home.mkdir()
        # the fixtures live in a temp dir; only test_scratch_dirs_are_never_suggested sets scratch roots
        self.real_scratch_roots = optin._scratch_roots
        patcher = mock.patch.object(optin, "_scratch_roots", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_scratch_dirs_are_never_suggested(self):
        scratch = self.base / "scratch-tmp"
        cands = [{"path": str(scratch / f"job{i}" / "out" / "REPORT.md"), "via": "write"} for i in range(4)]
        _cache_with(self.out, self.base, cands)
        with mock.patch.object(optin, "_scratch_roots", return_value=[scratch]), \
                mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rep = optin.optional_settings(self.out)
        self.assertIsNone(rep["TOKENBLAME_RESULT_ROOTS"]["export"])
        real = {str(p) for p in self.real_scratch_roots()}
        self.assertTrue({"/tmp", "/var/tmp"} <= real, real)
        import tempfile as _tf
        self.assertIn(str(Path(_tf.gettempdir()).resolve()), real)

    def test_report_claims_count_as_results_root_evidence(self):
        cands = [{"path": str(self.base / "lanes" / f"results-2026120{i}" / str(i) / "REPORT.md"), "via": "report",
                  "words": ["mytool", "send"], "opts": {"--type": "done"}} for i in range(1, 4)]
        _cache_with(self.out, self.base, cands)
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rep = optin.optional_settings(self.out)
        self.assertEqual(rep["TOKENBLAME_RESULT_ROOTS"]["export"],
                         f"export TOKENBLAME_RESULT_ROOTS={shlex.quote(str(self.base / 'lanes' / 'results-*'))}")

    def _deliverables(self) -> list[dict]:
        files = []
        for day, task in (("20261209", "282"), ("20261209", "283"), ("20261210", "7")):
            p = self.base / "lanes" / f"results-{day}" / task / "REPORT.md"
            files.append({"path": str(p), "via": "write"})
        for k in range(2):  # tool state under a hidden directory is never a results root
            files.append({"path": str(self.base / ".toolstate" / f"job{k}" / "out" / "REPORT.md"), "via": "write"})
        for _ in range(2):
            files.append({"path": str(self.base / "lanes" / "results-20261209" / "282" / "REPORT.md"), "via": "report",
                          "words": ["mytool", "send"], "opts": {"--type": "done", "--from": "x1"}})
        files.append({"path": str(self.base / "lanes" / "results-20261209" / "283" / "REPORT.md"), "via": "report",
                      "words": ["mytool", "send"], "opts": {"--type": "done", "--from": "x2"}})
        return files

    def test_unset_settings_get_export_lines_from_the_cache(self):
        cands = self._deliverables()
        _cache_with(self.out, self.base, cands)
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rep = optin.optional_settings(self.out)
        rr = rep["TOKENBLAME_RESULT_ROOTS"]
        self.assertFalse(rr["set"])
        self.assertEqual(rr["evidence_files"], 3)
        want = str(self.base / "lanes" / "results-*")
        self.assertEqual(rr["export"], f"export TOKENBLAME_RESULT_ROOTS={shlex.quote(want)}")
        self.assertEqual(rr["patterns"], [[want, 3]])
        # the suggested setting really selects those deliverables (and not the hidden-dir ones)
        with mock.patch.dict(os.environ, {"TOKENBLAME_RESULT_ROOTS": want}):
            picked = select_result_files([c for c in cands if c["via"] == "write"], roots=path_patterns(
                "TOKENBLAME_RESULT_ROOTS"))
        self.assertEqual(len(picked), 3)
        rc = rep["TOKENBLAME_REPORT_COMMAND"]
        self.assertEqual(rc["export"], "export TOKENBLAME_REPORT_COMMAND='mytool send --type done'")
        self.assertEqual(rc["evidence_files"], 3)
        cp = rep["TOKENBLAME_CONTROL_PLANE_PATHS"]
        self.assertIsNone(cp["export"])
        self.assertIn("export TOKENBLAME_CONTROL_PLANE_PATHS=", cp["example"])
        for v in rep.values():
            self.assertTrue(v["enables"])

    def test_nested_reports_map_to_the_dated_ancestor(self):
        cands = [{"path": str(self.home / "lanes" / "results-20261208" / "188" / "sub" / "REPORT.md"), "via": "write"},
                 {"path": str(self.home / "lanes" / "results-20261209" / "282" / "REPORT.md"), "via": "write"},
                 {"path": str(self.home / "lanes" / "results-20261209" / "283" / "a" / "b" / "AUTOPSY.md"), "via": "write"}]
        _cache_with(self.out, self.base, cands)
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rr = optin.optional_settings(self.out)["TOKENBLAME_RESULT_ROOTS"]
        self.assertEqual(rr["export"], "export TOKENBLAME_RESULT_ROOTS='~/lanes/results-*'")
        self.assertEqual(rr["evidence_files"], 3)

    def test_a_top_level_home_dir_is_too_broad(self):
        cands = [{"path": str(self.home / "projects" / f"app{i}" / "REPORT.md"), "via": "write"} for i in range(4)]
        _cache_with(self.out, self.base, cands)
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rr = optin.optional_settings(self.out)["TOKENBLAME_RESULT_ROOTS"]
        self.assertIsNone(rr["export"])

    def test_a_dated_ancestor_far_above_the_file_is_not_the_holder(self):
        # ~/projects/trial-20261024/home/a/ws/repo/docs/REPORT.md: the dated dir is 6 levels up, far too broad
        deep = self.home / "projects" / "trial-20261024" / "home" / "a" / "ws"
        cands = [{"path": str(deep / f"repo{i}" / "docs" / "REPORT.md"), "via": "write"} for i in range(3)]
        _cache_with(self.out, self.base, cands)
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rr = optin.optional_settings(self.out)["TOKENBLAME_RESULT_ROOTS"]
        self.assertNotIn("trial-*", rr["export"] or "")

    def test_home_paths_are_shown_with_tilde(self):
        p = self.home / "work" / "results-20261209" / "1" / "REPORT.md"
        q = self.home / "work" / "results-20261211" / "2" / "REPORT.md"
        _cache_with(self.out, self.base, [{"path": str(p), "via": "write"}, {"path": str(q), "via": "write"}])
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rep = optin.optional_settings(self.out)
        self.assertEqual(rep["TOKENBLAME_RESULT_ROOTS"]["export"], "export TOKENBLAME_RESULT_ROOTS='~/work/results-*'")

    def test_no_evidence_gives_no_guess(self):
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rep = optin.optional_settings(self.out)
        for name in OPT:
            self.assertIsNone(rep[name]["export"], name)
            self.assertIn(f"export {name}=", rep[name]["example"])

    def test_set_settings_are_reported_as_set(self):
        env = _clean_env(HOME=str(self.home), TOKENBLAME_RESULT_ROOTS="/r/x", TOKENBLAME_REPORT_COMMAND="t send",
                         TOKENBLAME_CONTROL_PLANE_PATHS="/c")
        with mock.patch.dict(os.environ, env, clear=True):
            rep = optin.optional_settings(self.out)
        for name in OPT:
            self.assertTrue(rep[name]["set"], name)
            self.assertIsNone(rep[name]["export"])
        self.assertEqual(rep["TOKENBLAME_RESULT_ROOTS"]["value"], "/r/x")

    def test_doctor_json_and_text(self):
        _cache_with(self.out, self.base, self._deliverables())
        with mock.patch.dict(os.environ, _clean_env(HOME=str(self.home)), clear=True):
            rep = run_doctor(home_dir=self.home, out_dir=self.out)
            self.assertIn("TOKENBLAME_RESULT_ROOTS", rep["optional_settings"])
            with redirect_stdout(io.StringIO()) as buf:
                cli.main(["doctor", "--home-dir", str(self.home), "--out-dir", str(self.out)])
        text = buf.getvalue()
        self.assertIn("Optional settings", text)
        self.assertIn("export TOKENBLAME_RESULT_ROOTS=", text)
        self.assertIn("export TOKENBLAME_REPORT_COMMAND='mytool send --type done'", text)
        self.assertIn("TOKENBLAME_CONTROL_PLANE_PATHS: not set", text)


if __name__ == "__main__":
    unittest.main()
