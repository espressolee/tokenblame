"""Smoke test of an installed package in an empty home; used by both workflows, never by the test suite.

    python tests/smoke_check.py [path of the `tokenblame` program]

One made-up session and one made-up repository; the installed program must count and report them."""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    program = sys.argv[1] if len(sys.argv) > 1 else shutil.which("tokenblame")
    assert program, "tokenblame is not installed"
    # Relative to "now", so that `summary --days 30` never ages out.
    session_ts = (datetime.datetime.now(datetime.timezone.utc)
                  - datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with tempfile.TemporaryDirectory() as td:
        fake_home = Path(td) / "home"
        repo = fake_home / "code" / "demo-service"
        repo.mkdir(parents=True)
        git_env = {**os.environ, "HOME": str(fake_home), "GIT_AUTHOR_NAME": "CI", "GIT_AUTHOR_EMAIL": "ci@example.com",
                   "GIT_COMMITTER_NAME": "CI", "GIT_COMMITTER_EMAIL": "ci@example.com"}
        (repo / "app.py").write_text("x = 1\ny = 2\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "app.py"], ["commit", "-q", "-m", "feat: init"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=git_env)
        logs = fake_home / ".claude" / "projects" / "demo-service"
        logs.mkdir(parents=True)
        (logs / "s1.jsonl").write_text(json.dumps({
            "sessionId": "ci-sess-1", "requestId": "req-1", "timestamp": session_ts, "cwd": str(repo),
            "message": {"model": "claude-opus-5-5", "usage": {
                "input_tokens": 1200, "cache_read_input_tokens": 8000, "output_tokens": 3500}}}) + "\n",
            encoding="utf-8")
        env = {"PATH": os.environ["PATH"], "HOME": str(fake_home), "USERPROFILE": str(fake_home),  # Windows
               "XDG_DATA_HOME": str(fake_home / ".local" / "share"),
               # Windows processes need these to start; absent elsewhere
               **{k: os.environ[k] for k in ("SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP") if k in os.environ}}

        def run(*args: str) -> str:
            p = subprocess.run([program, *args], env=env, cwd=fake_home, capture_output=True, text=True)
            assert p.returncode == 0, f"{args} ended with {p.returncode}: {p.stderr[-2000:]}"
            return p.stdout

        version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
        assert version in run("--version"), "another version is installed"
        built = json.loads(run("build", "--shareable", "--json"))
        for key in ("html_path", "sqlite_path", "shareable_html_path"):
            assert Path(built[key]).is_file(), key
        assert "demo-service" not in Path(built["shareable_html_path"]).read_text(encoding="utf-8")
        summary = json.loads(run("summary", "--days", "30", "--json"))
        assert summary["query_engine"] == "sqlite_indexed"
        assert summary["totals"]["generated_output"] == 3500
    print("CLEAN_HOME_SMOKE_OK", version)


if __name__ == "__main__":
    main()
