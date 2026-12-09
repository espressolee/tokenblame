"""One-click 1:1 commit provenance hook installer (`init`) and environment diagnostics (`doctor`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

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


def _inject_hook(settings: dict[str, Any], spec: dict[str, Any], provider: str, command_bin: str) -> bool:
    """Idempotently inject TokenBlame record-hook without touching unrelated settings. Returns True if changed."""
    if _has_installed_hook(settings, spec["event_key"], provider):
        return False
    hooks_root = settings.setdefault("hooks", {})
    if not isinstance(hooks_root, dict):
        raise ValueError(f"Unexpected non-object `hooks` field for {provider}")
    entries = hooks_root.setdefault(spec["event_key"], [])
    if not isinstance(entries, list):
        raise ValueError(f"Unexpected non-list `hooks.{spec['event_key']}` field for {provider}")
    entries.append(
        {
            "matcher": spec["matcher"],
            "hooks": [
                {
                    "type": "command",
                    "command": f"{command_bin} {spec['cmd_suffix']}",
                }
            ],
        }
    )
    return True


def _remove_hook(settings: dict[str, Any], spec: dict[str, Any], provider: str) -> bool:
    """Remove only TokenBlame record-hook entries while preserving all user hooks. Returns True if changed."""
    hooks_root = settings.get("hooks")
    if not isinstance(hooks_root, dict):
        return False
    event_key = spec["event_key"]
    entries = hooks_root.get(event_key)
    if not isinstance(entries, list):
        return False

    changed = False
    kept_entries: list[Any] = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            kept_entries.append(entry)
            continue
        orig_inner = entry["hooks"]
        filtered_inner = [h for h in orig_inner if not _is_tokenblame_hook_entry(h, provider)]
        if len(filtered_inner) != len(orig_inner):
            changed = True
            if filtered_inner:
                new_entry = dict(entry)
                new_entry["hooks"] = filtered_inner
                kept_entries.append(new_entry)
        else:
            kept_entries.append(entry)

    if changed:
        if kept_entries:
            hooks_root[event_key] = kept_entries
        else:
            hooks_root.pop(event_key, None)
        if not hooks_root:
            settings.pop("hooks", None)
    return changed


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tokenblame.tmp"
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def init_hooks(
    *,
    home_dir: Path | None = None,
    providers: tuple[str, ...] = ("auto",),
    uninstall: bool = False,
    dry_run: bool = False,
    command_bin: str = "tokenblame",
) -> dict[str, Any]:
    """Safely install or uninstall 1:1 commit provenance hooks with automatic backup."""
    home = Path(home_dir).resolve() if home_dir is not None else Path.home()
    if providers == ("auto",):
        selected = [
            name for name, spec in _HOOK_TARGETS.items()
            if (home / spec["dir_name"]).is_dir()
        ]
    else:
        selected = [p for p in providers if p in _HOOK_TARGETS]

    results: list[dict[str, Any]] = []
    for provider in selected:
        spec = _HOOK_TARGETS[provider]
        settings_path = home / spec["settings_rel"]
        backup_path = settings_path.parent / f"{settings_path.name}.tokenblame.bak"

        if settings_path.is_file():
            try:
                settings = json.loads(settings_path.read_text(encoding="utf-8"))
                if not isinstance(settings, dict):
                    raise ValueError("settings.json root must be a JSON object")
            except (OSError, ValueError) as exc:
                results.append(
                    {
                        "provider": provider,
                        "settings_path": str(settings_path),
                        "status": "error",
                        "error": str(exc),
                    }
                )
                continue
        else:
            if uninstall:
                results.append(
                    {
                        "provider": provider,
                        "settings_path": str(settings_path),
                        "status": "not_installed",
                    }
                )
                continue
            settings = {}

        changed = (
            _remove_hook(settings, spec, provider)
            if uninstall
            else _inject_hook(settings, spec, provider, command_bin)
        )
        if not changed:
            results.append(
                {
                    "provider": provider,
                    "settings_path": str(settings_path),
                    "status": "not_installed" if uninstall else "already_installed",
                }
            )
            continue

        action_status = "would_uninstall" if uninstall else "would_install"
        if not dry_run:
            if settings_path.is_file() and not backup_path.exists():
                shutil.copy2(settings_path, backup_path)
                os.chmod(backup_path, 0o600)
            _atomic_write_json(settings_path, settings)
            action_status = "uninstalled" if uninstall else "installed"

        results.append(
            {
                "provider": provider,
                "settings_path": str(settings_path),
                "backup_path": str(backup_path) if backup_path.exists() else None,
                "status": action_status,
            }
        )

    return {
        "mode": "uninstall" if uninstall else "install",
        "dry_run": dry_run,
        "home_dir": str(home),
        "providers_targeted": selected,
        "results": results,
    }


INIT_FIX = "tokenblame init"


def verified_zero_hint(spool_records: int, hooks_status: dict[str, str]) -> dict[str, Any] | None:
    """Why VERIFIED_OUTCOME is 0 when the provenance spool holds no receipt (None when it holds some).

    Only an exact 1:1 hook receipt makes a session VERIFIED; without one, commits link only by a SHA
    seen in a transcript or by the time window, which are reported as weaker tiers."""
    if spool_records > 0:
        return None
    if spool_records < 0:
        return {"cause": "SPOOL_UNREADABLE", "fix": None,
                "why": "VERIFIED is 0: commit_provenance.jsonl exists but could not be read, so no receipt counts."}
    if any(v == "installed" for v in hooks_status.values()):
        return {"cause": "HOOK_INSTALLED_NO_RECEIPT_YET", "fix": None,
                "why": "VERIFIED is 0: record-hook is installed but has written no receipt yet; "
                       "sessions become VERIFIED after an agent with the hook makes a commit and you rebuild."}
    return {"cause": "NO_RECEIPTS_NO_HOOK", "fix": INIT_FIX,
            "why": "VERIFIED is 0: there are 0 provenance receipts and no record-hook is installed, so no session "
                   "has an exact 1:1 commit link (commits link only by SHA in transcripts or by time window)."}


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
    return {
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
