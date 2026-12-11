"""One definition of "owner-only text must not ship", used by the unit tests and by CI.

Scans tracked text files for the owner's absolute paths and tool/lane names,
case-insensitively.

Run directly (`python tests/owner_scan.py`) it prints each hit and exits 1 on any.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent

# (file, substring): one narrowly allowed line, e.g. the read-only legacy ledger field name.
ALLOW_LINES = (
    ("tokenblame/provenance.py", "orca_pane_key"),
    # v2.4 built-in fallbacks adopted by the owner (item 302): exactly these two constant lines.
    ("tokenblame/config.py", 'DEFAULT_CONTROL_PLANE_PARTS = (".orca", "bots")'),
    ("tokenblame/config.py", 'DEFAULT_WB_HANDOFF_PARTS = ("projects", "research-workbench", "board", "handoff")'),
)

# Shipped files: anything owner-specific is a hit.
SHIPPED_BANNED = re.compile(
    r"/Users/|warmlogic|research-workbench|resonance|orca|axiom|attic|"
    r"Application Support/git-worklog|AI Worklog|Research OS|[\"']lanes[\"'],\s*[\"']code[\"']",
    re.IGNORECASE,
)
# Tests legitimately use fixture paths like /Users/me/..., so only the owner's own are hits.
TEST_BANNED = re.compile(
    r"/Users/espressolee|\.orca/|~/attic|~/projects/tokenblame|axiom/|warmlogic", re.IGNORECASE
)
# This module and the test that pins it must spell the patterns out.
SELF = frozenset({"tests/owner_scan.py", "tests/test_review_r2.py", "tests/test_integrity.py"})


def tracked_files() -> list[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(ROOT), "ls-files", "-z"],
            capture_output=True, text=True, check=True, env=env, timeout=20,
        ).stdout
        names = [n for n in out.split("\0") if n]
        if names:
            return sorted(names)
    except (OSError, subprocess.SubprocessError):
        pass
    found = []
    for p in ROOT.rglob("*"):
        rel = p.relative_to(ROOT)
        if p.is_file() and ".git" not in rel.parts and "__pycache__" not in rel.parts:
            found.append(rel.as_posix())
    return sorted(found)


def scan() -> list[str]:
    hits: list[str] = []
    for rel in tracked_files():
        if rel in SELF:
            continue
        path = ROOT / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary asset
        rx = TEST_BANNED if rel.startswith("tests/") else SHIPPED_BANNED
        for n, line in enumerate(text.splitlines(), 1):
            m = rx.search(line)
            if not m:
                continue
            if any(rel == f and sub in line for f, sub in ALLOW_LINES):
                continue
            hits.append(f"{rel}:{n}: {m.group(0)!r}")
    return hits


if __name__ == "__main__":
    found = scan()
    for h in found:
        print(h)
    if found:
        print(f"{len(found)} owner-only hit(s): configure these values through environment settings", file=sys.stderr)
    sys.exit(1 if found else 0)
