"""Exercise the public CLI, isolated store and Git rewrite path offline."""
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tokenblame import cli, joiner
from tokenblame.schema import SessionRecord


class IntegratedCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def invoke(self, *args, data=None, code=0):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(data))), \
                patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            try:
                result = cli.main(list(args))
            except SystemExit as exc:
                self.fail(err.getvalue() or str(exc))
        self.assertEqual(result, code, err.getvalue())
        return out.getvalue()

    def test_guard(self):
        self.assertEqual(self.invoke("guard", data={}), "")
        warnings = self.invoke("guard", "--json", data={"cache_read": 250001}, code=1)
        self.assertEqual(json.loads(warnings)[0]["signal"], "CONTEXT_ROTATE")

    def test_route(self):
        data = {"codex": {"rate_limits": {"used_percent": 20, "resets_at": time.time()+1800}}}
        report = self.invoke("route", "--task", "impl", "--json", data=data)
        self.assertEqual(json.loads(report)["remaining_pct"], 80)
        self.assertIn("no usable", self.invoke("route", "--task", "impl", data={}, code=2))

    def test_prescribe(self):
        args = ["prescribe", "--input", "-"]
        self.assertEqual(json.loads(self.invoke(*args, "--json", data=[]))["status"], "UNMEASURED")
        self.assertIn("UNMEASURED", self.invoke(*args, data={"sessions": []}))
        self.invoke(*args, data={"sessions": "invalid"}, code=2)

    def test_roi_store_matches_json(self):
        session = dict(causality_tier="EXACT_HOOK_OID", linked_oids=["a"], model="gpt-5.4",
                       status="MEASURED", bucket_fidelity="4_bucket", api_equiv_cost_usd=2)
        data = dict(sessions=[session], commits=[dict(oid="a", surviving_lines=50)])
        expected = json.loads(self.invoke("roi", "--input", "-", "--json", data=data))
        self.assertEqual(expected["overall"]["effective_cost_per_100_surviving_loc_usd"], 4)
        self.assertIn("Tier / stratum", self.invoke("roi", "--input", "-", data=data))
        db = self.root / "store.sqlite"
        self.invoke("prescribe", "--store", str(db), code=2)
        self.assertFalse(db.exists())
        conn = sqlite3.connect(db)
        with conn:
            conn.executescript("CREATE TABLE sessions_fact(session_json TEXT);"
                               "CREATE TABLE commits_fact(oid TEXT, surviving_lines INTEGER);"
                               "INSERT INTO commits_fact VALUES ('a',50);")
            conn.execute("INSERT INTO sessions_fact VALUES (?)", (json.dumps(session),))
        conn.close()
        before = db.read_bytes()
        self.assertEqual(expected, json.loads(self.invoke("roi", "--store", str(db), "--json")))
        self.assertIn("UNMEASURED", self.invoke("prescribe", "--store", str(db)))
        self.assertEqual(before, db.read_bytes())

    def test_patch_credit_excludes_metadata_links(self):
        data = {"sessions": [dict(linked_oids=["a", "b"], patch_id_oids=["a"],
                                  causality_tier="PATCH_ID_HOOK", api_equiv_cost_usd=4)],
                "commits": [dict(oid="a", surviving_lines=5), dict(oid="b", surviving_lines=800)]}
        report = json.loads(self.invoke("roi", "--input", "-", "--json", data=data))
        self.assertEqual(report["overall"]["net_surviving_lines"], 5)
        self.assertEqual(report["tier"], "HOOK_OR_PATCH")

    def test_shareable_patch_oid(self):
        oid = "a"*40
        ir = {"feed": [{"session_list": [dict(patch_id_oids=[oid], linked_oids=[oid])]}]}
        row = cli.build_shareable_ir(ir)["feed"][0]["session_list"][0]
        self.assertEqual(row["patch_id_oids"], row["linked_oids"])
        self.assertNotIn(oid, json.dumps(row))

    def test_all_guard_uninstall(self):
        args = ["init", "--home-dir", str(self.root), "--all", "--guard", "--json"]
        self.invoke(*args, "--dry-run")
        self.assertFalse(list(self.root.iterdir()))
        result = json.loads(self.invoke(*args))
        self.assertEqual(len(result["results"]), 4)
        for row in result["results"]:
            self.assertNotIn("diff", row)
            self.assertIn("guard --current", Path(row["settings_path"]).read_text())
        self.invoke(*args, "--uninstall")
        self.assertFalse([p for p in self.root.rglob("*") if p.is_file()])

    def git(self, *args):
        return subprocess.check_output(["git", "--no-optional-locks", "-c", "core.fsmonitor=false",
                                        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=self.root, text=True).strip()

    def session(self, cwd):
        return SessionRecord("s", "claude", "model", "MEASURED", "4_bucket",
                             "2026-01-01", "2026-01-01T00:00:00Z", cwd=str(cwd))

    def test_cross_cwd_requires_strong_votes_and_no_repo(self):
        self.git("init", "-q")
        hub = self.root.parent / (self.root.name + "-hub")
        for cwd, votes, tagged in ((hub, 5, True), (hub, 1, False), (self.root, 5, False)):
            s = self.session(cwd)
            s.tool_path_counts = {str(self.root / "code.py"): votes}
            with patch.object(joiner, "TEMP_PATH_PREFIXES", ()):
                joiner.build_observatory_ir([s], [], [], {}, {}, discover_repos=False)
            self.assertEqual(s.to_dict().get("attribution_basis"), "CROSS_CWD_TOOL_PATH" if tagged else None)

    def test_record_hook_rebase(self):
        self.git("init", "-q", "-b", "main")
        self.git("commit", "--allow-empty", "-qm", "initial")
        self.git("checkout", "-qb", "work")
        (self.root / "feature").write_text("change\n")
        self.git("add", "feature")
        stdout = self.git("commit", "-m", "feature")
        spool = self.root / "receipts.jsonl"
        self.invoke("record-hook", "--spool-file", str(spool),
                    data=dict(session_id="s", cwd=str(self.root), tool_input={"command": "git commit -m feature"},
                              tool_response={"stdout": stdout, "exit_code": 0}))
        receipt = json.loads(spool.read_text())
        self.assertTrue(receipt.get("patch_id"))
        self.git("checkout", "-q", "main")
        self.git("commit", "--allow-empty", "-qm", "upstream")
        self.git("checkout", "-q", "work")
        self.git("rebase", "-q", "main")
        oid = self.git("rev-parse", "HEAD")
        self.assertNotEqual(oid, receipt["commit_oid"])
        commit = dict(oid=oid, day="2026-01-01", repo_root=str(self.root), repos=["work"], lanes=["Projects"])
        for rows, matched in (([receipt], True), ([receipt, dict(receipt, session_id="other")], False),
                              ([dict(receipt, ambiguous=True)], False), ([dict(receipt, provider="codex")], False)):
            s = self.session(self.root)
            ir = joiner.build_observatory_ir([s], [commit], [], {str(self.root): ("Projects", "work")},
                                             {}, provenance_records=rows, discover_repos=False)
            stages = ir["totals"]["commit_stage_counts"]
            self.assertEqual(stages["EXACT"] + stages["LEGACY_HOOK_EXACT"], 0)
            self.assertEqual(stages.get("PATCH_ID_HOOK", 0), int(matched))
            self.assertFalse(s.exact_oids or s.provenance_oids)
            if matched:
                self.assertEqual((s.causality_tier, s.attribution), ("PATCH_ID_HOOK", "PATCH_ID_OUTCOME"))
                self.assertEqual(s.linked_oids, [oid])
            else:
                self.assertNotEqual(s.causality_tier, "PATCH_ID_HOOK")
