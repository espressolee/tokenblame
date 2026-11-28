"""One definition of "owner-only text must not ship", used by the unit tests and by CI.

Scans every tracked text file (not only the package) for the owner's absolute paths and
tool/lane names, case-insensitively. `docs/OWNER_CONFIG.md` is the one documented place where
an owner's setup may be shown, so it is the single allowlisted file.

Run directly (`python tests/owner_scan.py`) it prints each hit and exits 1 on any.
"""
from __future__ import annotations

from pathlib import Path
import os
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent

# Files that may name an owner's setup, on purpose.
ALLOW_FILES = frozenset({"docs/OWNER_CONFIG.md"})
# (file, substring): one narrowly allowed line, e.g. the read-only legacy ledger field name.
ALLOW_LINES = (("tokenblame/provenance.py", "orca_pane_key"),)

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
        if rel in ALLOW_FILES or rel in SELF:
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
        print(f"{len(found)} owner-only hit(s): move them to env config (docs/OWNER_CONFIG.md)", file=sys.stderr)
    sys.exit(1 if found else 0)
