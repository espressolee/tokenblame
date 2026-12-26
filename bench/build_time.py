"""How long does `tokenblame build` take the first time, and again when nothing has changed?

    python bench/build_time.py            # needs Python 3.11 or later and Git; no network

Everything is made up and lies in a temporary folder with its own HOME: 100 Claude Code logs of 200 requests each
and one small Git repository. Your logs and your store are not read. A cold build starts without a store, a warm one
finds the store of the build before it and the same logs. Both times include the start of Python."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SESSIONS, REQUESTS, RUNS = 100, 200, 5
TOKENS = {"input_tokens": 12, "cache_creation_input_tokens": 900, "cache_read_input_tokens": 60_000, "output_tokens": 350}


def write_logs(home: Path, repo: Path) -> int:
    """100 sessions over the last 25 days; every request runs a command that returns about 2 kB. Returns the bytes."""
    folder = home / ".claude" / "projects" / "bench"
    folder.mkdir(parents=True)
    start = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=26)
    result = "a line of made-up program output, as a tool prints it\n" * 38
    size = 0
    for s in range(SESSIONS):
        sid, lines = f"00000000-0000-4000-8000-{s:012d}", []
        for r in range(REQUESTS):
            stamp = (start + dt.timedelta(hours=6 * s, seconds=20 * r)).strftime("%Y-%m-%dT%H:%M:%SZ")
            base = {"sessionId": sid, "cwd": str(repo), "gitBranch": "main", "version": "2.1.0", "timestamp": stamp}
            call = f"t{s}-{r}"
            lines.append({**base, "type": "assistant", "uuid": f"a{s}-{r}", "requestId": f"r{s}-{r}", "message": {
                "id": f"m{s}-{r}", "model": "claude-opus-5-6", "usage": TOKENS, "content": [
                    {"type": "tool_use", "id": call, "name": "Bash", "input": {"command": f"python check.py --part {r}"}}]}})
            lines.append({**base, "type": "user", "uuid": f"u{s}-{r}", "message": {
                "content": [{"type": "tool_result", "tool_use_id": call, "content": f"part {r}\n{result}"}]}})
        text = "".join(json.dumps(line) + "\n" for line in lines)
        (folder / f"{sid}.jsonl").write_text(text, encoding="utf-8")
        size += len(text)
    return size


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        home = Path(td).resolve() / "home"
        repo = home / "code" / "bench"
        repo.mkdir(parents=True)
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "TEMP", "TMP") if k in os.environ}
        env.update(HOME=str(home), USERPROFILE=str(home), PYTHONPATH=str(ROOT), GIT_CONFIG_NOSYSTEM="1",
                   **{f"GIT_{who}_{what}": v for who in ("AUTHOR", "COMMITTER")
                      for what, v in (("NAME", "bench"), ("EMAIL", "bench@example.org"))})
        (repo / "check.py").write_text("print('made up')\n", encoding="utf-8")
        for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "start"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, env=env)
        size = write_logs(home, repo)
        want = {k: SESSIONS * REQUESTS * v for k, v in TOKENS.items()}

        def build(out: Path) -> float:
            t0 = time.perf_counter()
            p = subprocess.run([sys.executable, "-c", "import sys; from tokenblame.cli import main; sys.exit(main())",
                                "build", "--json", "--out-dir", str(out)], env=env, cwd=home, capture_output=True, text=True)
            took = time.perf_counter() - t0
            if p.returncode:
                sys.exit(p.stderr)
            got = json.loads(p.stdout)["totals"]["measured_buckets"]
            if (got["uncached_input"], got["cache_write"], got["cached_read"], got["generated_output"]) != tuple(want.values()):
                sys.exit(f"wrong totals: {got}, expected {want}")
            return took

        build(home / "first")  # not counted: Python writes its compiled files, the system fills its file cache
        cold = [build(home / f"cold{n}") for n in range(RUNS)]
        warm = [build(home / "cold0") for _ in range(RUNS)]

    sys.path.insert(0, str(ROOT))
    from tokenblame import __version__
    git = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout.strip()
    print(f"{SESSIONS} made-up sessions, {SESSIONS * REQUESTS:,} requests, {size / 1e6:.0f} MB of logs; {RUNS} runs each")
    for name, times in (("cold", cold), ("warm", warm)):
        print(f"{name} build: median {statistics.median(times):.2f} s ({min(times):.2f} to {max(times):.2f})")
    print(f"warm is {statistics.median(cold) / statistics.median(warm):.1f} times as fast")
    print(f"tokenblame {__version__}, Python {platform.python_version()}, {git}, "
          f"{platform.platform()}, {platform.machine()}, {os.cpu_count()} cores")


if __name__ == "__main__":
    main()
