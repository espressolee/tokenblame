"""Upgrade check with a store that a published older version really wrote; started by CI, never by the test suite.

    python tests/upgrade_check.py OLD_PYTHON NEW_PYTHON

Each argument is a Python in whose environment that version is installed. Three made-up sessions: one log stays, one is
deleted before the last run of the old version, one after it. The new version must count each of them once."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main(old: str, new: str) -> int:
    failed = []

    def check(name: str, got, want) -> None:
        print(f"{'ok     ' if got == want else 'FAILED '} {name}: {got}" + ("" if got == want else f", expected {want}"))
        failed.extend([] if got == want else [name])

    with tempfile.TemporaryDirectory(prefix="tb-upgrade-") as tmp:
        home, data = Path(tmp) / "home", Path(tmp) / "data"
        logs = home / ".claude" / "projects" / "p"
        for d in (logs, home / "projects"):
            d.mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKENBLAME_", "GIT_", "PYTHON"))}
        env.update(HOME=str(home), TOKENBLAME_DIR=str(data), TOKENBLAME_TZ="UTC", TOKENBLAME_AUTHOR_ALLOW="none",
                   TOKENBLAME_SCAN_ROOTS=str(home / "projects"))

        def run(python: str, *args: str) -> str:
            p = subprocess.run([python, "-m", "tokenblame.cli", *args], cwd=home, env=env, capture_output=True, text=True)
            if p.returncode:
                sys.exit(f"FAILED: {args} with {python} ended with {p.returncode}\n{p.stderr[-3000:]}")
            return p.stdout

        def output_tokens(python: str, *args: str) -> int:
            run(python, "build", "--json", *args)
            ir = json.loads((data / "observatory-ir.json").read_text(encoding="utf-8"))
            return ir["totals"]["measured_buckets"]["generated_output"]

        for n, (sid, tokens) in enumerate((("stays", 300), ("goes-early", 700), ("goes-late", 50))):
            (logs / f"{sid}.jsonl").write_text(json.dumps({
                "type": "assistant", "version": "2.1.0", "sessionId": sid, "requestId": f"r{n}",
                "timestamp": f"2026-12-2{n}T10:00:00Z", "cwd": "/nowhere",
                "message": {"id": f"r{n}", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "ok"}],
                            "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 0,
                                      "cache_read_input_tokens": 0, "output_tokens": tokens}}}) + "\n", encoding="utf-8")
        print("old:", run(old, "--version").strip(), "| new:", run(new, "--version").strip())
        check("old version, three logs", output_tokens(old), 1050)
        (logs / "goes-early.jsonl").unlink()
        check("old version, one log deleted", output_tokens(old), 1050)
        (logs / "goes-late.jsonl").unlink()
        caches = {p: p.read_bytes() for p in data.glob("harvest_cache*.sqlite")}
        for cmd in ("prescribe", "roi"):
            check(f"{cmd} before the first build gives JSON", isinstance(json.loads(run(new, cmd, "--json")), dict), True)
        check("new version, first build", output_tokens(new), 1050)
        check("new version, second build", output_tokens(new), 1050)
        check("new version, build --full", output_tokens(new, "--full"), 1050)
        check("the old cache is unchanged", bool(caches) and all(p.read_bytes() == b for p, b in caches.items()), True)
    print("ALL CHECKS PASSED" if not failed else f"{len(failed)} FAILED")
    return bool(failed)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    sys.exit(main(*sys.argv[1:]))
