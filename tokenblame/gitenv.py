"""Environment for read-only child `git` processes."""
from __future__ import annotations

import os
from typing import Mapping, Optional


def clean_git_env(base: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Copy of the environment without any `GIT_*` variable.

    Hooks run inside a git process that exports GIT_DIR / GIT_INDEX_FILE / GIT_WORK_TREE etc.
    A child `git -C <repo>` that inherits them reads the *parent's* repository, so provenance
    and survival would be computed against the wrong repo.
    """
    src = os.environ if base is None else base
    return {k: v for k, v in src.items() if not k.startswith("GIT_")}
