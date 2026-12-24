"""Container check for docs/advanced.md, "Windows (Docker)". Started by hand and by the Docker job in CI, never by the test suite.

    python3 tests/docker_check.py            # builds the image (downloads python:3.12-slim, git, zstd), runs, compares
    python3 tests/docker_check.py --direct   # only the direct run: no Docker, no network

It writes made-up logs with Windows paths and one made-up repository below out/, builds them once directly and once in
the container without a network, and compares the totals. Exit code 0 means that all checks passed."""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
IMAGE = VOLUME = "tokenblame-check"
WIN = r"C:\Users\me\code"
COMPARED = ("commits", "measured_buckets", "api_equiv_cost_usd", "causality_breakdown", "measured_4bucket_sessions")


def run(cmd: list[str], **kw) -> str:
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if p.returncode:
        sys.exit(f"FAILED ({p.returncode}): {' '.join(cmd[:4])} ...\n{p.stdout[-2000:]}{p.stderr[-4000:]}")
    return p.stdout


def make_world(home: Path) -> None:
    repo = home / "repos" / "alpha"
    repo.mkdir(parents=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0) - dt.timedelta(hours=1)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    for who in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{who}_NAME": "u", f"GIT_{who}_EMAIL": "u@example.org", f"GIT_{who}_DATE": now.isoformat()}
    (repo / "a.py").write_text("x = 1\ny = 2\n")
    for args in (["init", "-q", "--template=", "-b", "main"], ["add", "."], ["-c", "commit.gpgsign=false", "commit", "-qm", "first"]):
        run(["git", "-C", str(repo), *args], env=env)
    oid = run(["git", "-C", str(repo), "rev-parse", "HEAD"]).strip()
    logs = home / ".claude" / "projects" / "p"
    logs.mkdir(parents=True)
    (home / ".codex" / "sessions").mkdir(parents=True)
    (home / "out").mkdir()
    (home / "out").chmod(0o777)  # on Linux the container's user has another number than the one who runs this
    for sid, cwd in (("inside", WIN + r"\alpha"), ("outside", r"D:\other\alpha")):  # the second must stay unlinked
        base = {"sessionId": sid, "cwd": cwd, "timestamp": now.isoformat().replace("+00:00", "Z")}
        text = f"[main {oid[:7]}] first\n 1 file changed"
        rows = [{**base, "requestId": "r" + sid, "uuid": "u" + sid, "message": {
                    "model": "claude-opus-5-5", "usage": {"input_tokens": 1200, "output_tokens": 3500},
                    "content": [{"type": "tool_use", "id": "t" + sid, "name": "Bash",
                                 "input": {"command": f'cd "{cwd}" && git.exe commit -m first'}}]}},
                {**base, "toolUseResult": {"stdout": text, "stderr": "", "interrupted": False}, "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "t" + sid, "content": text}]}}]
        (logs / f"{sid}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    usage = {"input_tokens": 5000, "cached_input_tokens": 4000, "output_tokens": 600, "total_tokens": 5600}
    rows = [{"type": "session_meta", "payload": {"id": "packed", "cwd": WIN + r"\alpha"}},
            {"type": "turn_context", "payload": {"model": "gpt-5.5", "cwd": WIN + r"\alpha"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": usage}}}]
    plain = home / ".codex" / "sessions" / "rollout-packed.jsonl"
    plain.write_text("".join(json.dumps({"timestamp": base["timestamp"], **r}) + "\n" for r in rows))
    run(["zstd", "-q", "--rm", str(plain)])  # only the compressed log stays


def direct(home: Path, *args: str, zone: str = "UTC", data: str = "data") -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
           "TOKENBLAME_DIR": str(home / data), "TOKENBLAME_SCAN_ROOTS": str(home / "repos"), "TOKENBLAME_TZ": zone,
           "TOKENBLAME_PATH_MAP": f"{WIN}={home / 'repos'}", "TOKENBLAME_AUTHOR_ALLOW": "u@example.org"}
    return run([sys.executable, "-m", "tokenblame.cli", *args], env=env)


def container(home: Path, *args: str, zone: str = "UTC") -> str:
    def bind(src: Path, dst: str) -> list[str]:
        return ["--mount", f"type=bind,src={src},dst={dst},readonly"]
    return run(["docker", "run", "--rm", "--network", "none",
                *bind(home / ".claude" / "projects", "/home/tokenblame/.claude/projects"),
                *bind(home / ".codex" / "sessions", "/home/tokenblame/.codex/sessions"),
                *bind(home / "repos", "/repos"), "--mount", f"type=bind,src={home / 'out'},dst=/out",
                "--mount", f"type=volume,src={VOLUME},dst=/data", "-e", f"TOKENBLAME_PATH_MAP={WIN}=/repos",
                "-e", "TOKENBLAME_AUTHOR_ALLOW=u@example.org", "-e", f"TOKENBLAME_TZ={zone}", IMAGE, *args])


def main() -> int:
    if not shutil.which("zstd"):
        sys.exit("NOT RUN: this check needs the zstd program on this machine, to write and read a compressed Codex log")
    (ROOT / "out").mkdir(exist_ok=True)
    # Below out/, not in the system's temp folder: TokenBlame never links a repository in a temp folder.
    home = Path(tempfile.mkdtemp(prefix="docker-check-", dir=ROOT / "out"))
    failed = []

    def check(name: str, ok: bool) -> None:
        print(("ok      " if ok else "FAILED  ") + name)
        failed.extend([] if ok else [name])

    try:
        make_world(home)
        totals = json.loads(direct(home, "build", "--json"))["totals"]
        want = {k: totals[k] for k in COMPARED}
        print(json.dumps(want))
        # 14 hours ahead of UTC, or 11 behind: one of them has another day than UTC at any time.
        def days(started, zone: str, **kw) -> list[str]:
            started(home, "build", zone=zone, **kw)
            listed = json.loads(started(home, "bloat", "--json", "--min-turns", "1", zone=zone, **kw))
            return sorted(f"{s['session_id']} {s['day']}" for s in listed["top_sessions"])

        in_utc = days(direct, "UTC")
        zone, in_zone = next((z, d) for z in ("Pacific/Kiritimati", "Pacific/Pago_Pago")
                             if (d := days(direct, z, data="fresh-" + z[-4:])) != in_utc)
        check(f"direct run: a store built in UTC gives the days of {zone} when the zone changes",
              days(direct, zone) == in_zone and len(in_zone) == 3)
        check("direct run: of three sessions only the one that committed inside the map is linked",
              want["causality_breakdown"].get("EXACT_TRANSCRIPT_OID") == 1 and want["measured_4bucket_sessions"] == 3)
        check("direct run: the compressed Codex log is counted",
              want["measured_buckets"]["cached_read"] == 4000 and want["measured_buckets"]["generated_output"] == 7600)
        if "--direct" in sys.argv[1:]:
            return bool(failed)
        run(["docker", "build", "-t", IMAGE, str(ROOT)])
        check("not root", run(["docker", "run", "--rm", "--entrypoint", "id", IMAGE, "-u"]).strip() != "0")
        try:
            got = json.loads(container(home, "build", "--json"))["totals"]
            check("container totals equal the direct run", {k: got[k] for k in COMPARED} == want)
            print(json.dumps({k: got[k] for k in COMPARED}))
            screen = container(home)  # the command of the docs, second run on the same volume
            print(screen)
            check("first screen, no log left unread", "3 sessions, 1 commit, " in screen and "WARNING" not in screen)
            check("page is in the output folder", (home / "out" / "observatory.html").is_file())
            check(f"the days change with TOKENBLAME_TZ={zone} on the same volume",
                  days(container, "UTC") == in_utc and days(container, zone) == in_zone)
        finally:
            subprocess.run(["docker", "volume", "rm", "-f", VOLUME], capture_output=True)
    finally:
        shutil.rmtree(home, ignore_errors=True)
    print("ALL CHECKS PASSED" if not failed else f"{len(failed)} FAILED")
    return bool(failed)


if __name__ == "__main__":
    sys.exit(main())
