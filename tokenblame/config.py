"""Optional, environment-driven settings. Every integration is OFF unless its variable is set.

The package ships no personal directory or tool names. See `docs/OWNER_CONFIG.md` for an
example of wiring a private setup through these variables.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

# Generic scan directories under $HOME (documented in README).
DEFAULT_SCAN_DIRS = ("projects", "code", "dev", "src", "work", "repos", "GitHub")
DEFAULT_LANE_LABELS = {"projects": "Projects"}
WORKSPACE_LANE = "Workspace"


def env_path(name: str) -> Optional[Path]:
    """Return the path in env var `name`, or None when unset/empty."""
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def env_list(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [p.strip() for p in raw.split(",") if p.strip()]


def scan_roots() -> list[Path]:
    """Default scan roots under $HOME plus `TOKENBLAME_SCAN_ROOTS` (os.pathsep-separated)."""
    roots = [Path.home() / d for d in DEFAULT_SCAN_DIRS]
    extra = os.environ.get("TOKENBLAME_SCAN_ROOTS", "")
    for part in extra.split(os.pathsep):
        part = part.strip()
        if part:
            roots.append(Path(part).expanduser())
    return roots


def lane_labels() -> dict[str, str]:
    """Directory name -> lane label; `TOKENBLAME_LANE_LABELS` is an optional JSON object."""
    labels = dict(DEFAULT_LANE_LABELS)
    raw = os.environ.get("TOKENBLAME_LANE_LABELS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
        except ValueError:
            extra = {}
        if isinstance(extra, dict):
            labels.update({str(k): str(v) for k, v in extra.items()})
    return labels
