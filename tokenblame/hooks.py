"""One-click 1:1 commit provenance hook installer (`init`) and environment diagnostics (`doctor`)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
from typing import Any

from tokenblame import patch_match
from tokenblame.optin import optional_settings
from tokenblame.provenance import resolve_default_observatory_dir
from tokenblame.schema import resolve_local_tz

_HOOK_TARGETS = {
    "claude": {
        "dir_name": ".claude",
        "settings_rel": Path(".claude") / "settings.json",
        "event_key": "PostToolUse",
        "matcher": "Bash",
        "cmd_suffix": "record-hook --provider claude",
    },
    "gemini_cli": {
        "dir_name": ".gemini",
        "settings_rel": Path(".gemini") / "settings.json",
        "event_key": "AfterTool",
        "matcher": "run_shell_command",
        "cmd_suffix": "record-hook --provider gemini_cli --emit-empty-json",
    },
}


def _is_tokenblame_hook_entry(hook_obj: Any, provider: str) -> bool:
    if not isinstance(hook_obj, dict):
        return False
    cmd = str(hook_obj.get("command") or "")
    return "tokenblame" in cmd and "record-hook" in cmd and f"--provider {provider}" in cmd


def _has_installed_hook(settings: dict[str, Any], event_key: str, provider: str) -> bool:
    hooks_root = settings.get("hooks")
    if not isinstance(hooks_root, dict):
        return False
    entries = hooks_root.get(event_key)
    if not isinstance(entries, list):
        return False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        inner = entry.get("hooks")
        if isinstance(inner, list) and any(_is_tokenblame_hook_entry(h, provider) for h in inner):
            return True
    return False


def init_hooks(
    *,
    home_dir: Path | None = None,
    providers: tuple[str, ...] = ("auto",),
    uninstall: bool = False,
    dry_run: bool = False,
    command_bin: str = "tokenblame",
    include_guard: bool = False,
) -> dict[str, Any]:
    """Keep automatic detection limited to the original two providers."""
    home = Path(home_dir).absolute() if home_dir is not None else Path.home()
    selected = ([p for p, spec in _HOOK_TARGETS.items() if (home / spec["dir_name"]).is_dir()]
                if providers == ("auto",) else list(dict.fromkeys(providers)))
    apply = patch_match.plan_4agent_hooks if dry_run else patch_match.apply_4agent_hooks
    try:
        summary = apply(home, providers=selected, include_guard=include_guard,
                        uninstall=uninstall, command_bin=command_bin)
    except (ValueError, OSError, RecursionError) as exc:
        return {"mode": "uninstall" if uninstall else "install", "dry_run": dry_run,
                "home_dir": str(home), "providers_targeted": selected,
                "results": [{"provider": p, "settings_path": str(home / patch_match.HOOK_PATHS.get(p, "")),
                             "status": "error", "error": str(exc)} for p in selected]}
    for row in summary["results"]:
        # A unified diff may contain unrelated private settings.
        row.pop("diff", None)
        if row["status"] in {"already_installed", "not_installed"}:
            row.pop("backup_path", None)
    return summary


def verified_zero_hint(spool_records: int, hooks_status: dict[str, str]) -> dict[str, Any] | None:
    """Describe the optional legacy spool without inferring VERIFIED_OUTCOME from it."""
    if spool_records > 0:
        return None
    proof = "Writer v3 uses EXACT_TRANSCRIPT_OID as primary exact proof. Hooks are discovery hints by default."
    if spool_records < 0:
        return {"cause": "SPOOL_UNREADABLE", "fix": None,
                "why": f"Could not read commit_provenance.jsonl. {proof}"}
    if any(v == "installed" for v in hooks_status.values()):
        return {"cause": "HOOK_INSTALLED_NO_RECEIPT_YET", "fix": None,
                "why": f"Record-hook installed with no receipts yet. {proof}"}
    return {"cause": "NO_RECEIPTS_NO_HOOK", "fix": None,
            "why": f"No hook receipts. Legacy 1:1 Hook (opt-in) is optional. {proof}"}


def doctor_author_filter() -> dict[str, Any]:
    """The author filter a build would apply outside any one repo (env list, opt-out, or the machine's global
    git identity / GIT_AUTHOR_EMAIL, read from the config files: doctor spawns no git). Counts only; per-repo
    identities are resolved at build time."""
    from tokenblame.config import DEFAULT_LOCAL_BOT_AUTHORS, author_filter_warning, resolve_author_allow_no_git

    pats, source = resolve_author_allow_no_git()
    n = len(pats) if source == "env" else (sum(1 for p in pats if p not in DEFAULT_LOCAL_BOT_AUTHORS)
                                          if source == "git_config_auto" else 0)
    return {
        "source": source,
        "status": "FILTERED" if source in ("env", "git_config_auto") else "UNFILTERED",
        "allow_patterns": n,
        "warning": author_filter_warning(source),
    }


def run_doctor(
    *,
    home_dir: Path | None = None,
    out_dir: Path | None = None,
    tz_name: str | None = None,
) -> dict[str, Any]:
    """Inspect local runtime prerequisites, agent transcript roots, hooks, and SQLite state."""
    home = Path(home_dir).resolve() if home_dir is not None else Path.home()
    obs_dir = Path(out_dir) if out_dir is not None else resolve_default_observatory_dir()
    tz = resolve_local_tz(tz_name)
    git_path = shutil.which("git")

    agent_dirs = {
        "claude": home / ".claude" / "projects",
        "codex": home / ".codex" / "sessions",
        "gemini_cli": home / ".gemini" / "tmp",
        "antigravity": home / ".gemini" / "antigravity" / "conversations",
    }
    agents_detected = {k: p.is_dir() for k, p in agent_dirs.items()}

    hooks_status: dict[str, str] = {}
    for provider, spec in _HOOK_TARGETS.items():
        sp = home / spec["settings_rel"]
        if not sp.is_file():
            hooks_status[provider] = "not_configured"
            continue
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
            hooks_status[provider] = (
                "installed"
                if isinstance(data, dict) and _has_installed_hook(data, spec["event_key"], provider)
                else "not_installed"
            )
        except (OSError, ValueError):
            hooks_status[provider] = "unreadable_settings"

    spool_path = obs_dir / "commit_provenance.jsonl"
    spool_records = 0
    if spool_path.is_file():
        try:
            spool_records = sum(1 for ln in spool_path.read_text(encoding="utf-8").splitlines() if ln.strip())
        except OSError:
            spool_records = -1

    sqlite_path = obs_dir / "observatory.sqlite"
    af = doctor_author_filter()
    # review r3: the last build's own author-filter status (from last_build.json; doctor never loads the IR), so a
    # build with repos that could not be enumerated is reported here too, not only in the build summary / IR.
    from tokenblame.changes import load_changes

    cur = (load_changes(obs_dir) or {}).get("current") or {}
    last = {"status": cur.get("author_filter_status"), "warning": cur.get("author_filter_warning"),
            "enumeration_failed_repos": int(cur.get("enumeration_failed_repos") or 0),
            "generated_at": cur.get("generated_at")}
    warnings = [af["warning"]] if af.get("warning") else []
    if last["status"] in ("PARTIAL", "UNFILTERED") and last["warning"]:
        warnings.append(f"Last build ({last['generated_at']}) {last['status']}: {last['warning']}")
    return {
        "author_filter": af,
        "last_build_author_filter": last,
        "warnings": warnings,
        "verified_zero": verified_zero_hint(spool_records, hooks_status),
        "optional_settings": optional_settings(obs_dir),
        "status": "OK" if git_path and sys.version_info >= (3, 11) else "WARN",
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "git_available": bool(git_path),
        "timezone": str(tz),
        "agents_detected": agents_detected,
        "hooks_status": hooks_status,
        "out_dir": str(obs_dir),
        "out_dir_exists": obs_dir.is_dir(),
        "sqlite_store_exists": sqlite_path.is_file(),
        "provenance_spool_records": spool_records,
    }
