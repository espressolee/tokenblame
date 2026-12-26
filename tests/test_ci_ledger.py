"""The way of a CI job: count in the job, `export-ledger` as the last step, `build --import-ledger` at home.

Everything is made up. A job has its own empty HOME, a fresh checkout and its agent logs. "Direct" is a run of the
same program in a third HOME that holds the logs of all jobs. The programs run as separate processes; another
installed `tokenblame` is checked with TOKENBLAME_CHECK_PROGRAM, and TOKENBLAME_CHECK_DIR moves the made-up homes
(below the temporary folder of the system no commit counts as proven by the log)."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

from tokenblame import ledger

ROOT = Path(__file__).resolve().parents[1]
RUN = [sys.executable, "-B", "-c", "import sys; from tokenblame.cli import main; sys.exit(main())"]
MAIN, ADVISOR, SMALL, CODEX = "claude-opus-5-6", "claude-fable-5-2", "claude-haiku-4-5", "gpt-6-sol"
JOBS = {"one": "11111111-aaaa-4bbb-8ccc-0123456789a1", "two": "22222222-aaaa-4bbb-8ccc-0123456789a2"}
# In the logs, the checkout or the job's Git settings; never allowed in the exported file.
MARKERS = ("marker-repo", "marker-org", "marker_folder", "marker-branch", "MARKER PROMPT", "MARKER ANSWER",
           "MARKER SUBJECT", "marker_file", "marker_command", "marker.person")
TOKENS = ("uncached_input", "cache_write", "cached_read", "visible_output", "reasoning_output")


class CiLedger(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        td = tempfile.TemporaryDirectory(dir=os.environ.get("TOKENBLAME_CHECK_DIR") or None)
        self.addCleanup(td.cleanup)
        self.top = Path(td.name).resolve()
        self.program = [p] if (p := os.environ.get("TOKENBLAME_CHECK_PROGRAM")) else RUN
        self.now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=1)
        self.n = 0
        seed = self.top / "seed"
        self.git(self.top, "init", "-q", "-b", "main", str(seed))
        (seed / "marker_file.py").write_text("a = 1\n", encoding="utf-8")
        self.git(seed, "add", ".")
        self.git(seed, "commit", "-q", "-m", "start", at=self.now - dt.timedelta(days=3))
        self.origin = self.top / "marker-repo.git"
        self.git(self.top, "clone", "-q", "--bare", str(seed), str(self.origin))

    def env(self, home: Path) -> dict:
        keep = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP") if k in os.environ}
        return {**keep, "HOME": str(home), "USERPROFILE": str(home), "XDG_DATA_HOME": str(home / ".local" / "share"),
                "TOKENBLAME_TZ": "UTC", **({} if self.program != RUN else {"PYTHONPATH": str(ROOT)})}

    def git(self, cwd: Path, *args: str, at: dt.datetime | None = None) -> str:
        env = {**self.env(self.top), "GIT_CONFIG_NOSYSTEM": "1"}
        env.update({f"GIT_{who}_{k}": v for who in ("AUTHOR", "COMMITTER") for k, v in (
            ("NAME", "marker.person"), ("EMAIL", "marker.person@example.org"),
            ("DATE", f"{int((at or self.now).timestamp())} +0000"))})
        return subprocess.run(["git", "-C", str(cwd), "-c", "commit.gpgsign=false", *args], env=env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def run_program(self, home: Path, *args: str, want: int = 0) -> str:
        home.mkdir(parents=True, exist_ok=True)
        p = subprocess.run([*self.program, *args], env=self.env(home), cwd=home, capture_output=True, text=True)
        self.assertEqual(p.returncode, want, p.stderr[-2000:])
        return p.stdout

    # -------------------------------------------------------------- the job
    def job(self, name: str) -> Path:
        """A HOME after an agent has worked in it: two models and an advisor of a third in the main session, a
        sub-agent, a Codex session, and one pushed commit."""
        home, sid = self.top / f"runner-{name}", JOBS[name]
        repo = home / "work" / "marker_folder" / "marker-repo"
        repo.parent.mkdir(parents=True)
        self.git(self.top, "clone", "-q", str(self.origin), str(repo))
        self.git(repo, "config", "user.name", "marker.person")
        self.git(repo, "config", "user.email", "marker.person@example.org")
        with (repo / "marker_file.py").open("a", encoding="utf-8") as f:
            f.write(f"b_{name} = 2\n")
        k = 1 if name == "one" else 3  # the jobs differ in every number
        logs = home / ".claude" / "projects" / "-marker_folder-marker-repo"
        (logs / sid / "subagents").mkdir(parents=True)
        lines = [self.say(sid, repo, "MARKER PROMPT: tidy the module"),
                 self.call(sid, repo, MAIN, (1001 * k, 20_003 * k, 300_007 * k, 4001 * k), advisor=(5003 * k, 0, 0, 707 * k)),
                 self.call(sid, repo, SMALL, (9001 * k, 0, 1003 * k, 60_001 * k))]
        self.now += dt.timedelta(minutes=1)
        self.git(repo, "commit", "-q", "-am", f"MARKER SUBJECT {name}")
        self.git(repo, "push", "-q", "origin", "main")
        lines.append(self.call(sid, repo, MAIN, (11 * k, 13 * k, 17 * k, 19 * k),
                               commit=f"[main {self.git(repo, 'rev-parse', 'HEAD')[:7]}] MARKER SUBJECT {name}\n"
                                      " 1 file changed, 1 insertion(+)"))
        (logs / f"{sid}.jsonl").write_text("".join(lines), encoding="utf-8")
        (logs / sid / "subagents" / "agent-a1b2c3d4e5f60718.jsonl").write_text(
            self.call(sid, repo, SMALL, (501 * k, 0, 0, 601 * k), side=True), encoding="utf-8")
        self.codex(home, sid.replace("a", "c"), repo, k)
        self.now += dt.timedelta(minutes=5)
        return home

    def stamp(self) -> str:
        self.now += dt.timedelta(seconds=5)
        return self.now.isoformat().replace("+00:00", "Z")

    def base(self, sid: str, repo: Path, side: bool = False) -> dict:
        self.n += 1
        return {"sessionId": sid, "cwd": str(repo), "gitBranch": "marker-branch", "version": "2.1.0",
                "timestamp": self.stamp(), "uuid": f"u{self.n}", "isSidechain": side}

    def say(self, sid: str, repo: Path, text: str) -> str:
        return json.dumps({"type": "user", **self.base(sid, repo), "message": {"role": "user", "content": text}}) + "\n"

    def call(self, sid: str, repo: Path, model: str, n: tuple, advisor: tuple = (), commit: str = "",
             side: bool = False) -> str:
        names = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
        usage = {**dict(zip(names, n)), "cache_creation": {"ephemeral_1h_input_tokens": n[1],
                                                            "ephemeral_5m_input_tokens": 0}}
        if advisor:
            usage["iterations"] = [{"type": "message", **dict(zip(names, n))},
                                   {"type": "advisor_message", "model": ADVISOR, **dict(zip(names, advisor))}]
        base = self.base(sid, repo, side)
        tid = f"t{self.n}"
        content = [{"type": "tool_use", "id": tid, "name": "Bash", "input": {
            "command": "git commit -am 'MARKER SUBJECT'" if commit else "marker_command marker_file.py"}}]
        text = commit or "MARKER ANSWER"
        rows = [{"type": "assistant", **base, "requestId": f"r{self.n}", "message": {
                    "id": f"m{self.n}", "model": model, "usage": usage, "content": content}},
                {"type": "user", **self.base(sid, repo, side),
                 "toolUseResult": {"stdout": text, "stderr": "", "interrupted": False},
                 "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}}]
        return "".join(json.dumps(r) + "\n" for r in rows)

    def codex(self, home: Path, sid: str, repo: Path, k: int) -> None:
        total = {"input_tokens": 7001 * k, "cached_input_tokens": 3001 * k, "output_tokens": 503 * k,
                 "reasoning_output_tokens": 101 * k, "total_tokens": 7504 * k}
        rows = [("session_meta", {"id": sid, "cwd": str(repo), "git": {
                    "repository_url": "https://example.org/marker-org/marker-repo.git", "branch": "marker-branch"}}),
                ("turn_context", {"model": CODEX, "cwd": str(repo)}),
                ("event_msg", {"type": "user_message", "message": "MARKER PROMPT"}),
                ("event_msg", {"type": "token_count", "info": {"total_token_usage": total, "last_token_usage": total}})]
        folder = home / ".codex" / "sessions" / "2026" / "01" / "01"
        folder.mkdir(parents=True)
        (folder / f"rollout-2026-01-01T00-00-00-{sid}.jsonl").write_text(
            "".join(json.dumps({"timestamp": self.stamp(), "type": t, "payload": p}) + "\n" for t, p in rows),
            encoding="utf-8")

    # -------------------------------------------------------------- the three runs
    def export(self, home: Path, *more: str) -> Path:
        out = home / "tokens.jsonl"
        if "--with-commits" in self.run_program(home, "export-ledger", "--help"):
            more = (*more, "--with-commits")
        self.run_program(home, "export-ledger", "--output", str(out), *more)
        return out

    def counted(self, home: Path, *files: Path) -> dict:
        """Tokens, requests and cost per model, per commit and in total, as `build` wrote them."""
        args = [a for f in files for a in ("--import-ledger", str(f))]
        built = json.loads(self.run_program(home, "build", "--json", *args))
        ir = json.loads(Path(built["ir_path"]).read_text(encoding="utf-8"))
        checks = ir["totals"]["transcript_attribution_diagnostics"]["conservation"]
        self.assertTrue(checks["ok"], checks)
        out = {"models": {}, "commits": {}}
        costs: Counter = Counter()
        for r in (r for day in ir["feed"] for r in day["session_list"]):
            keys = [("models", f"{r['model']} {r['speed_tier']}")]
            keys += [("commits", f"{oid} {r['causality_tier']} {r['attribution']}") for oid in r["linked_oids"]]
            for part, key in keys:
                got = out[part].setdefault(key, Counter())
                got.update({t: r["buckets"][t] for t in TOKENS})
                got["requests"] += r["request_count"]
                costs[part, key] += r["api_equiv_cost_usd"]
        for (part, key), usd in costs.items():
            out[part][key] = {**out[part][key], "usd": round(usd, 4)}
        out["total"] = {k: ir["totals"][k] for k in ("measured_buckets", "measured_4bucket_sessions", "api_equiv_cost_usd")}
        return out

    def direct(self, *homes: Path) -> dict:
        """The same logs in one HOME, read without a ledger."""
        home = self.top / ("direct-" + "-".join(h.name for h in homes))
        for h in homes:
            for folder in (".claude", ".codex"):
                shutil.copytree(h / folder, home / folder, dirs_exist_ok=True)
        return self.counted(home)

    # -------------------------------------------------------------- the four points
    def test_1_totals_per_model(self):
        job = self.job("one")
        want, got = self.direct(job), self.counted(self.top / "home", self.export(job))
        self.assertEqual(set(want["models"]), {f"{m} standard" for m in (MAIN, ADVISOR, SMALL, CODEX)})
        self.assertEqual(want["models"][f"{MAIN} standard"]["uncached_input"], 1012)
        self.assertEqual(got["models"], want["models"])
        self.assertEqual(got["total"], want["total"])

    def test_1_totals_per_commit(self):
        job = self.job("one")
        want, got = self.direct(job), self.counted(self.top / "home", self.export(job))
        self.assertEqual(len({k.split()[0] for k in want["commits"]}), 1, "the direct run must link the commit")
        self.assertEqual(got["commits"], want["commits"])

    def test_1_the_same_when_home_has_the_repository(self):
        job = self.job("one")
        home = self.top / "home"
        clone = home / "projects" / "marker-repo"
        clone.parent.mkdir(parents=True)
        self.git(self.top, "clone", "-q", str(self.origin), str(clone))
        self.assertEqual(self.counted(home, self.export(job)), self.direct(job))

    def test_2_a_second_import_changes_nothing(self):
        file = self.export(self.job("one"))
        again = file.with_name("again.jsonl")
        shutil.copy(file, again)
        home = self.top / "home"
        once = self.counted(home, file)
        self.assertGreater(once["total"]["measured_buckets"]["generated_output"], 0)
        self.assertEqual(self.counted(home, file), once)
        self.assertEqual(self.counted(home, file, again), once)
        again.write_text(file.read_text(encoding="utf-8") * 2, encoding="utf-8")
        self.assertEqual(self.counted(home, again), once)

    def test_2_the_own_logs_are_not_counted_twice(self):
        job = self.job("one")
        file = self.export(job)
        self.assertEqual(self.counted(job, file), self.direct(job))

    def test_3_two_jobs_add_up(self):
        first = self.job("one")
        file1 = self.export(first)
        second = self.job("two")
        file2 = self.export(second)
        home, want = self.top / "home", self.direct(first, second)
        one = self.counted(home, file1)
        both = self.counted(home, file1, file2)
        self.assertEqual(both, want)
        self.assertEqual(self.counted(home, file2, file1), want)
        two = self.counted(self.top / "home2", file2)
        for m, row in both["models"].items():
            for k in (*TOKENS, "requests"):
                self.assertEqual(row[k], one["models"][m][k] + two["models"][m][k], (m, k))

    def test_4_nothing_private_in_the_file(self):
        job = self.job("one")
        logs = "".join(p.read_text(encoding="utf-8") for d in (".claude", ".codex") for p in (job / d).rglob("*.jsonl"))
        for m in MARKERS[:-1]:  # the last one is only in the commit and in Git's settings
            self.assertIn(m, logs)
        full = self.export(job, "--host-tag", "ci").read_text(encoding="utf-8")
        self.assertGreater(len(full.splitlines()), 1)
        plain = self.run_program(job, "export-ledger")
        text = re.sub(r'"schema_version":"tokenblame-ledger/[0-9.]+"', "", full + plain)
        ids = {i for f in job.rglob("*.jsonl") for i in re.findall(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", f.name)}
        self.assertEqual(len(ids), 2)
        for m in (*MARKERS, *ids, "a1b2c3d4e5f60718", str(self.top), "/", "\\"):
            with self.subTest(marker=m):
                self.assertNotIn(m.lower(), text.lower())
        oid = self.git(self.origin, "rev-parse", "main")
        self.assertNotIn(oid, plain, "commit hashes only on request")
        self.assertIn(oid, full)

    # -------------------------------------------------------------- files of 3.1.0, damaged files
    def test_an_old_file_beside_a_new_one_counts_once(self):
        job = self.job("one")
        file = self.export(job)
        raw = {ledger._sanitize_session_id(i): i for i in (JOBS["one"], JOBS["one"].replace("a", "c"))}
        rows = [json.loads(line) for line in file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual({r["session_id"] for r in rows}, set(raw))
        for r in rows:
            r.pop("parts", None)
            r.update(schema_version="tokenblame-ledger/1.0", session_id=raw[r["session_id"]])
        old = file.with_name("old.jsonl")
        old.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        want = self.direct(job)
        alone = self.counted(self.top / "home", old)
        self.assertEqual(alone["total"]["measured_buckets"]["total_measured_tokens"],
                         want["total"]["measured_buckets"]["total_measured_tokens"])
        for files in ((old, file), (file, old)):
            self.assertEqual(self.counted(self.top / "home", *files), want)

    def test_parts_that_do_not_fit_are_refused(self):
        file = self.export(self.job("one"))
        good = next(r for r in map(json.loads, file.read_text(encoding="utf-8").splitlines()) if "parts" in r)
        ledger.parse_ledger_row(json.dumps(good))
        for change in ({"cached_read": 1}, {"commits": ["abc"]}, {"commit_link": "SURE"}, {"cache_write_1h": 10 ** 9},
                       {"model": None}):
            bad = json.loads(json.dumps(good))
            next(p for p in bad["parts"] if "commits" in p).update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                ledger.parse_ledger_row(json.dumps(bad))


if __name__ == "__main__":
    unittest.main()
