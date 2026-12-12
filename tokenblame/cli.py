"""CLI entry point for ai-tokenblame (build, summary, open)."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path, PurePath
import shlex
import shutil
import subprocess
import sys
from typing import Optional
from urllib.parse import quote

from tokenblame import __version__
from tokenblame.config import board_root, env_path, wb_root as env_wb_root
from tokenblame.harvesters import harvest_all, harvest_cache_path
from tokenblame.hooks import init_hooks, run_doctor
from tokenblame.joiner import (
    build_observatory_ir,
    load_git_worklog,
    load_episodes,
    load_nocheat_verdicts,
    load_wb_handoffs,
    load_workspace_context,
)
from tokenblame.provenance import (
    load_commit_provenance,
    record_hook_invocation,
    resolve_default_observatory_dir,
)
from tokenblame.redact import build_shareable_ir
from tokenblame.render import DEFAULT_FEED_DAYS, render_observatory_html
from tokenblame.schema import (
    SessionRecord,
    load_pricing_file,
    normalize_model_id,
    resolve_local_tz,
    resolve_model_pricing,
    user_pricing,
)
from tokenblame.store import (
    query_commit_columns,
    query_summary_from_store,
    query_window_rows,
    write_observatory_store,
)
from tokenblame.changes import changes_line, load_changes, record_build
from tokenblame.bloat import analyze_bloat, format_bloat_table
from tokenblame.columns import column_report, columns_headline
from tokenblame.ledger import (
    export_ledger_records,
    merge_session_dicts_with_ledgers,
    merge_sessions_with_ledgers,
    sanitize_host_tag,
    write_ledger_jsonl,
)
from tokenblame.optin import optional_settings_lines
from tokenblame.quota import (
    calibrate_quota,
    format_quota_table,
    load_quota_file,
    save_quota_file,
)
from tokenblame.telemetry import telemetry_markdown, telemetry_tiers

# Optional integrations: unset (None) unless the matching TOKENBLAME_* variable is exported.
DEFAULT_GWL_CURRENT = env_path("TOKENBLAME_GWL_DIR")
DEFAULT_WL_ROOT = env_path("TOKENBLAME_WL_ROOT")
DEFAULT_WORKSPACE_DIR = env_path("TOKENBLAME_WORKSPACE_DIR")
DEFAULT_OUT_DIR = resolve_default_observatory_dir()


def resolve_wb_root(explicit: Optional[Path]) -> Optional[Path]:
    """Handoff board root: the given root (a `.../board/handoff` path is read as its board root), else
    TOKENBLAME_WB_ROOT read now, not at import (`none` or unset -> None). There is no built-in default board."""
    return board_root(explicit) if explicit is not None else env_wb_root()


def nocheat_verdicts_for(out_dir: Path) -> list:
    """Optional NoCheat verdict summary: read `nocheat_verdicts.jsonl` only when
    TOKENBLAME_NOCHEAT is set to 1/true/yes/on (off by default)."""
    if os.environ.get("TOKENBLAME_NOCHEAT", "").strip().lower() not in ("1", "true", "yes", "on"):
        return []
    return load_nocheat_verdicts(out_dir / "nocheat_verdicts.jsonl")


def pricing_file_report(
    path: Path, rates: dict[str, tuple[float, float, float, float]], sessions: list[SessionRecord],
) -> dict:
    """Which measured sessions a pricing file priced, and what their price source was without it."""
    by_model: dict[str, dict] = {}
    used: set[str] = set()
    still_unpriced = 0
    for s in sessions:
        if s.status != "MEASURED" or s.bucket_fidelity != "4_bucket":
            continue
        key = normalize_model_id(s.model)
        was = resolve_model_pricing(s.model, speed_tier=s.speed_tier)[1]  # built-in card only (outside the scope)
        if key not in rates:
            still_unpriced += was == "unpriced"
            continue
        used.add(key)
        rec = by_model.setdefault(s.model, {"sessions": 0, "was": was, "generated_output": 0, "session_ids": []})
        rec["sessions"] += 1
        rec["generated_output"] += s.buckets.generated_output
        if len(rec["session_ids"]) < 50:
            rec["session_ids"].append(s.session_id)
    return {
        "path": str(path),
        "models_in_file": len(rates),
        "priced_sessions": sum(r["sessions"] for r in by_model.values()),
        "by_model": dict(sorted(by_model.items(), key=lambda kv: -kv[1]["sessions"])),
        "unused_models": sorted(set(rates) - used),
        "still_unpriced_sessions": still_unpriced,
    }


def _resolve_quota_opts(
    quota_file: Optional[Path] = None,
    quota_opts: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Merge opt-in quota JSON file and explicit CLI/API overrides; returns None if neither given."""
    opts = dict(quota_opts or {})
    has_explicit = any(opts.get(k) is not None for k in ("reset_anchor", "used_pct", "usd_per_pct"))
    if quota_file is None and not has_explicit:
        return None
    loaded = load_quota_file(quota_file) if quota_file else {}
    reset_anchor = opts.get("reset_anchor") or loaded.get("reset_anchor")
    if not reset_anchor:
        raise ValueError("quota requires --reset-anchor (or a quota file containing reset_anchor)")
    usd_per_pct = opts.get("usd_per_pct")
    if usd_per_pct is None and loaded.get("usd_per_1pct") is not None and opts.get("used_pct") is None:
        usd_per_pct = loaded["usd_per_1pct"]
    elif usd_per_pct is None and loaded.get("usd_per_pct") is not None and opts.get("used_pct") is None:
        usd_per_pct = loaded["usd_per_pct"]
    used_pct = opts.get("used_pct")
    if used_pct is None and usd_per_pct is None and loaded.get("used_pct") is not None:
        used_pct = loaded["used_pct"]
    filters = loaded.get("filters") if isinstance(loaded.get("filters"), dict) else {}
    return {
        "reset_anchor": reset_anchor,
        "used_pct": used_pct,
        "usd_per_pct": usd_per_pct,
        "next_reset": opts.get("next_reset") or loaded.get("next_reset"),
        "as_of": opts.get("as_of"),
        "provider": opts.get("provider") if opts.get("provider") is not None else filters.get("provider"),
        "model": opts.get("model") if opts.get("model") is not None else filters.get("model"),
        "plan": opts.get("plan") if opts.get("plan") is not None else loaded.get("plan"),
    }


def build_command(
    gwl_dir: Optional[Path] = DEFAULT_GWL_CURRENT,
    wl_root: Optional[Path] = DEFAULT_WL_ROOT,
    out_dir: Path = DEFAULT_OUT_DIR,
    wb_root: Optional[Path] = None,
    workspace_dir: Optional[Path] = DEFAULT_WORKSPACE_DIR,
    shareable: bool = False,
    extra_scan_roots: list[Path] | None = None,
    view_mode: str = "auto",
    full_feed: bool = False,
    pricing_file: Optional[Path] = None,
    quota_file: Optional[Path] = None,
    quota_opts: Optional[dict[str, Any]] = None,
    import_ledgers: Optional[list[Path]] = None,
) -> dict:
    """Harvest, join and render. A `pricing_file` (no default) prices models for this build only;
    it raises ValueError before anything is written when the file is malformed."""
    rates = load_pricing_file(pricing_file) if pricing_file else None
    resolved_quota = _resolve_quota_opts(quota_file=quota_file, quota_opts=quota_opts)
    with user_pricing(rates):
        result, sessions = _build_once(gwl_dir, wl_root, out_dir, wb_root, workspace_dir, shareable,
                                       extra_scan_roots, view_mode, full_feed, quota_opts=resolved_quota,
                                       import_ledgers=import_ledgers)
    if rates is not None and pricing_file is not None:
        result["pricing_file"] = pricing_file_report(pricing_file, rates, sessions)
    return result


def _build_once(
    gwl_dir: Optional[Path],
    wl_root: Optional[Path],
    out_dir: Path,
    wb_root: Optional[Path],
    workspace_dir: Optional[Path],
    shareable: bool,
    extra_scan_roots: list[Path] | None,
    view_mode: str,
    full_feed: bool,
    quota_opts: Optional[dict[str, Any]] = None,
    import_ledgers: Optional[list[Path]] = None,
) -> tuple[dict, list[SessionRecord]]:
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    cache_db = harvest_cache_path(out_dir)

    sessions, harvest_stats = harvest_all(cache_db=cache_db)
    sessions, ledger_stats = merge_sessions_with_ledgers(sessions, import_ledgers or ())
    commits, repo_map = load_git_worklog(gwl_dir.resolve() if gwl_dir and gwl_dir.exists() else None)
    episodes = load_episodes(wl_root if wl_root and wl_root.exists() else None)
    wb_root = resolve_wb_root(wb_root)
    handoffs = load_wb_handoffs(wb_root if wb_root and wb_root.exists() else None)
    workspace_ctx = load_workspace_context(workspace_dir if workspace_dir and workspace_dir.exists() else None)
    provenance_records = load_commit_provenance(out_dir / "commit_provenance.jsonl")
    nocheat_verdicts = nocheat_verdicts_for(out_dir)

    ir = build_observatory_ir(
        sessions=sessions,
        commits=commits,
        episodes=episodes,
        repo_map=repo_map,
        harvest_stats=harvest_stats,
        cache_db=cache_db,
        workspace_ctx=workspace_ctx,
        handoffs=handoffs,
        provenance_records=provenance_records,
        extra_scan_roots=extra_scan_roots,
        discover_repos=True,
        nocheat_verdicts=nocheat_verdicts,
    )
    if ledger_stats["files_imported"] > 0:
        ir["imported_ledgers"] = ledger_stats
    if quota_opts is not None:
        ir["quota"] = calibrate_quota(
            [s.to_dict() for s in sessions],
            **quota_opts,
        )
    feed_days = None if full_feed else DEFAULT_FEED_DAYS
    html_out = render_observatory_html(ir, view_mode=view_mode, feed_days=feed_days)

    ir_path = out_dir / "observatory-ir.json"
    html_path = out_dir / "observatory.html"
    sqlite_path = out_dir / "observatory.sqlite"
    # Compact: `indent` forces json's pure-Python encoder (0.87 s vs 0.12 s on a 64 MB IR) and 1.7x the bytes.
    ir_path.write_text(json.dumps(ir, separators=(",", ":")), encoding="utf-8")
    html_path.write_text(html_out, encoding="utf-8")
    os.chmod(ir_path, 0o600)
    os.chmod(html_path, 0o600)

    since_last_build = record_build(out_dir, ir)
    commits_for_store = [c for fd in ir.get("feed", []) for c in fd.get("commit_list", [])]
    outcomes_for_store = [ep for fd in ir.get("feed", []) for ep in fd.get("episode_list", [])]
    write_observatory_store(sqlite_path, ir, sessions, commits_for_store, outcomes_for_store)

    result = {
        "ir_path": str(ir_path),
        "html_path": str(html_path),
        "sqlite_path": str(sqlite_path),
        "totals": ir["totals"],
        "models_count": len(ir["models"]),
        "discovered_repos_count": ir["discovered_repos_count"],
        "harvest_stats": harvest_stats,
        "columns_headline": columns_headline([r for fd in ir.get("feed", []) for r in fd.get("session_list", [])]),
        "since_last_build": since_last_build,
    }
    if ledger_stats["files_imported"] > 0:
        result["imported_ledgers"] = ledger_stats
    if shareable:
        s_ir = build_shareable_ir(ir)
        s_html = render_observatory_html(
            s_ir, view_mode="public" if view_mode == "auto" else view_mode, feed_days=feed_days)
        s_ir_path = out_dir / "shareable-ir.json"
        s_html_path = out_dir / "shareable-observatory.html"
        s_ir_path.write_text(json.dumps(s_ir, separators=(",", ":")), encoding="utf-8")
        s_html_path.write_text(s_html, encoding="utf-8")
        os.chmod(s_ir_path, 0o600)
        os.chmod(s_html_path, 0o600)
        result["shareable_ir_path"] = str(s_ir_path)
        result["shareable_html_path"] = str(s_html_path)
    return result, sessions


def _load_or_build_ir(out_dir: Path, gwl_dir: Path, wl_root: Path) -> dict:
    ir_path = out_dir / "observatory-ir.json"
    if not ir_path.exists():
        build_command(gwl_dir, wl_root, out_dir)
    return json.loads(ir_path.read_text(encoding="utf-8"))


def summary_command(
    out_dir: Path,
    gwl_dir: Path,
    wl_root: Path,
    days: int | None = None,
    lane: str | None = None,
    model_filter: str | None = None,
    as_json: bool = False,
    wb_root: Optional[Path] = None,
) -> dict:
    cutoff_day = None
    ir: Optional[dict] = None
    if days is not None and days > 0:
        cutoff = dt.datetime.now(resolve_local_tz()).date() - dt.timedelta(days=days - 1)
        cutoff_day = cutoff.isoformat()

    sqlite_payload = query_summary_from_store(
        db_path=out_dir / "observatory.sqlite",
        html_path=out_dir / "observatory.html",
        days=days,
        cutoff_day=cutoff_day,
        lane=lane,
        model_filter=model_filter,
    )
    if sqlite_payload is not None:
        payload = sqlite_payload
    else:
        ir = _load_or_build_ir(out_dir, gwl_dir, wl_root)
        if cutoff_day is None and not lane and not model_filter:
            payload = {
                "generated_at": ir["generated_at"],
                "window": "all_time",
                "totals": ir["totals"],
                "top_models": ir["models"][:8],
                "top_high_burn_no_commit": [
                    {
                        "day": b["day"],
                        "model": b["model"],
                        "repo": b.get("repo_name") or b.get("lane"),
                        "generated_output": b["buckets"]["generated_output"],
                        "fresh_input": b["buckets"]["fresh_input"],
                        "cost_usd": b.get("api_equiv_cost_usd"),
                        "loop_warning": (b.get("forensics") or {}).get("loop_warning"),
                    }
                    for b in ir.get("futile_burn", [])[:5]
                ],
                "html_path": str(out_dir / "observatory.html"),
            }
            if ir.get("surviving_efficiency") is not None:
                payload["surviving_efficiency"] = ir["surviving_efficiency"]
        else:
            # Filtered aggregation directly over IR feed days
            mod_agg: dict[tuple[str, str], dict] = {}
            tot_out = tot_fresh = tot_cache = tot_sess = tot_comm = tot_ep = 0
            tot_cost = 0.0
            tot_has_cost = False
            burns = []
            for fd in ir.get("feed", []):
                if cutoff_day and fd["day"] < cutoff_day:
                    continue
                day_matched_comm = 0
                for c in fd.get("commit_list", []):
                    if lane and lane.lower() not in ",".join(c.get("lanes", []) + c.get("repos", [])).lower():
                        continue
                    day_matched_comm += 1
                tot_comm += day_matched_comm
                for ep in fd.get("episode_list", []):
                    if lane and lane.lower() not in (ep.get("line") or "").lower():
                        continue
                    tot_ep += 1
                for s in fd.get("session_list", []):
                    s_loc = f"{s.get('lane') or ''} {s.get('repo_name') or ''} {s.get('cwd') or ''}".lower()
                    if lane and lane.lower() not in s_loc:
                        continue
                    if model_filter and model_filter.lower() not in (s.get("model") or "").lower():
                        continue
                    bk = s["buckets"]
                    tot_sess += 1
                    tot_out += bk["generated_output"]
                    tot_fresh += bk["fresh_input"]
                    tot_cache += bk["cached_read"]
                    if s.get("api_equiv_cost_usd") is not None:
                        tot_cost += float(s["api_equiv_cost_usd"])
                        tot_has_cost = True
                    key = (s["provider"], s["model"])
                    mr = mod_agg.setdefault(key, {
                        "provider": s["provider"], "model": s["model"],
                        "sessions": 0, "generated_output": 0, "fresh_input": 0,
                        "cached_read": 0, "api_equiv_cost_usd": None,
                    })
                    mr["sessions"] += 1
                    mr["generated_output"] += bk["generated_output"]
                    mr["fresh_input"] += bk["fresh_input"]
                    mr["cached_read"] += bk["cached_read"]
                    if s.get("api_equiv_cost_usd") is not None:
                        mr["api_equiv_cost_usd"] = (mr["api_equiv_cost_usd"] or 0.0) + float(s["api_equiv_cost_usd"])
                    if s.get("attribution") == "HIGH_BURN_NO_COMMIT":
                        burns.append({
                            "day": s["day"], "model": s["model"],
                            "repo": s.get("repo_name") or s.get("lane"),
                            "generated_output": bk["generated_output"],
                            "cost_usd": s.get("api_equiv_cost_usd"),
                            "loop_warning": (s.get("forensics") or {}).get("loop_warning"),
                        })
            top_models = sorted(mod_agg.values(), key=lambda x: x["generated_output"], reverse=True)[:8]
            for m in top_models:
                if m["api_equiv_cost_usd"] is not None:
                    m["api_equiv_cost_usd"] = round(m["api_equiv_cost_usd"], 2)
            burns.sort(key=lambda x: x["generated_output"], reverse=True)
            payload = {
                "generated_at": ir["generated_at"],
                "window": f"last_{days}_days" if days else "filtered",
                "filters": {"days": days, "lane": lane, "model": model_filter},
                "totals": {
                    "sessions": tot_sess,
                    "commits": tot_comm,
                    "outcomes": tot_ep,
                    "generated_output": tot_out,
                    "fresh_input": tot_fresh,
                    "cached_read": tot_cache,
                    "api_equiv_cost_usd": round(tot_cost, 2) if tot_has_cost else None,
                },
                "top_models": top_models,
                "top_high_burn_no_commit": burns[:5],
                "html_path": str(out_dir / "observatory.html"),
            }
            if ir.get("surviving_efficiency") is not None:
                payload["surviving_efficiency"] = ir["surviving_efficiency"]

    # Telemetry tiers and blind-spot / non-token columns over the same window
    if sqlite_payload is not None:
        window_rows = query_window_rows(out_dir / "observatory.sqlite", cutoff_day, lane, model_filter)
        diff_map, all_commits = query_commit_columns(out_dir / "observatory.sqlite") or ({}, [])
    else:
        ir = ir if ir is not None else _load_or_build_ir(out_dir, gwl_dir, wl_root)
        window_rows = [
            s for fd in ir.get("feed", []) if not cutoff_day or fd["day"] >= cutoff_day
            for s in fd.get("session_list", [])
            if (not lane or lane.lower() in f"{s.get('lane') or ''} {s.get('repo_name') or ''} {s.get('cwd') or ''}".lower())
            and (not model_filter or model_filter.lower() in (s.get("model") or "").lower())
        ]
        all_commits = [c for fd in ir.get("feed", []) for c in fd.get("commit_list", [])]
        diff_map = {c["oid"]: c["diff_bytes"] for c in all_commits if c.get("diff_bytes") is not None}
    if window_rows is not None:
        payload.update(telemetry_tiers(window_rows))
        since = (dt.datetime.fromisoformat(cutoff_day).replace(tzinfo=resolve_local_tz()).timestamp()
                 if cutoff_day else None)
        payload.update(column_report(window_rows, diff_map, all_commits, resolve_wb_root(wb_root), since))
    else:
        missing = "session rows (observatory.sqlite was built before v2.3; rebuild)"
        payload["prefix_health"] = {"status": "UNMEASURED", "missing_denominator": missing}
        payload["loop_inflation"] = {"status": "UNMEASURED", "missing_denominator": missing}

    payload["since_last_build"] = load_changes(out_dir)
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        t = payload["totals"]
        mb = t.get("measured_buckets", t)
        cost_v = t.get("api_equiv_cost_usd")
        cost_s = f"${cost_v:,.2f}" if cost_v is not None else "UNMEASURED"
        print(f"# TokenBlame Observatory ({payload['window']})")
        print(f"- Generated: {payload['generated_at']}")
        ch_line = changes_line(payload["since_last_build"])
        if ch_line:
            print(f"- {ch_line}")
        print(f"- Output: {mb['generated_output']:,} | Fresh Input: {mb['fresh_input']:,} | Cache Read: {mb['cached_read']:,} | Est. Cost: {cost_s}")
        print(telemetry_markdown(payload))
        print("\n## Top Models")
        for m in payload["top_models"]:
            c_str = f"${m['api_equiv_cost_usd']:,.2f}" if m.get("api_equiv_cost_usd") is not None else "Unpriced"
            print(f"- {m['provider']}/{m['model']}: {m['sessions']} sess | out={m['generated_output']:,} | fresh={m['fresh_input']:,} | {c_str}")
        print(f"\nReport: {_file_url(payload['html_path'])}")
    return payload


def resolve_open_command() -> list[str]:
    """Optional external opener from `TOKENBLAME_OPEN_COMMAND` (URL is appended as last argument)."""
    raw = os.environ.get("TOKENBLAME_OPEN_COMMAND", "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return []


def _file_url(path) -> str:
    """A `file://` URL for an absolute local path: `file:///C:/x/y.html` on Windows, `file:///x/y.html` on POSIX.
    (Quoting `str(path)` by hand gave `file://C%3A%5Cx...` on Windows, which no browser opens.)"""
    p = path if isinstance(path, PurePath) else Path(path)
    try:
        return p.as_uri()
    except ValueError:  # not absolute
        return f"file://{quote(str(p))}"


def open_command(
    out_dir: Path,
    gwl_dir: Path,
    wl_root: Path,
    refresh: bool = False,
    dry_run: bool = False,
    shareable: bool = False,
    view_mode: str = "auto",
    as_json: bool = False,
) -> dict:
    target_name = "shareable-observatory.html" if shareable else "observatory.html"
    if refresh or not (out_dir / target_name).exists():
        build_command(gwl_dir, wl_root, out_dir, shareable=shareable, view_mode=view_mode)
    html_path = (out_dir / target_name).resolve()
    url = _file_url(html_path)
    opener = resolve_open_command()
    cmd = [*opener, url] if opener else ["system-browser", url]
    info = {
        "command": cmd,
        "url": url,
        "html_path": str(html_path),
        "exists": html_path.exists(),
        "since_last_build": load_changes(out_dir),
    }
    ch_line = changes_line(info["since_last_build"])
    if ch_line and not as_json:
        print(ch_line)
    if dry_run:
        if as_json:
            print(json.dumps(info, indent=2))
        else:
            print(f"Dashboard ({'shareable' if shareable else 'local'}): {url}")
        return info

    # Optional configured opener first; any failure falls back to the system browser.
    if opener and (Path(opener[0]).is_file() or shutil.which(opener[0]) is not None):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            proc = None
        if proc is not None and proc.returncode == 0:
            info["opener_output"] = proc.stdout.strip()
            info["opened_via"] = "configured_opener"
            if as_json:
                print(json.dumps(info, indent=2))
            else:
                print(f"Opened via configured opener: {url}")
            return info

    import webbrowser
    webbrowser.open(url)
    info["opened_via"] = "system_browser"
    if as_json:
        print(json.dumps(info, indent=2))
    else:
        print(f"Opened in browser: {url}")
    return info


def _write_precheck_health(out_dir: Path, status: str, exit_code: int, **extra) -> None:
    """Record explicit fail-closed precheck status so crashes never masquerade as clean skips (H46)."""
    try:
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        health_path = out_dir / "precheck_health.json"
        payload = {
            "checked_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": status,
            "exit_code": exit_code,
            **extra,
        }
        health_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.chmod(health_path, 0o600)
    except OSError:
        pass


def ack_burn_alert_command(out_dir: Path) -> int:
    """Confirm delivery of pending_burn_alert.json and commit its candidate keys into burn_alert_state.json."""
    pending_path = out_dir / "pending_burn_alert.json"
    if not pending_path.exists():
        print("no pending_burn_alert.json to acknowledge", file=sys.stderr)
        return 1
    try:
        alert = json.loads(pending_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"failed to read pending_burn_alert.json: {exc}", file=sys.stderr)
        return 2
    candidate_keys = list(alert.get("candidate_keys") or [])
    state_path = out_dir / "burn_alert_state.json"
    alerted_keys: list[str] = []
    if state_path.exists():
        try:
            alerted_keys = list(json.loads(state_path.read_text(encoding="utf-8")).get("alerted_keys", []))
        except (OSError, ValueError) as exc:
            print(f"corrupt burn_alert_state.json: {exc}", file=sys.stderr)
            return 2
    merged = list(dict.fromkeys(alerted_keys + candidate_keys))[-2000:]
    state_path.write_text(json.dumps({"alerted_keys": merged}, indent=2), encoding="utf-8")
    os.chmod(state_path, 0o600)
    alert["delivery_state"] = "DELIVERED_ACKED"
    alert["acked_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pending_path.write_text(json.dumps(alert, indent=2), encoding="utf-8")
    os.chmod(pending_path, 0o600)
    print(json.dumps({"acked": len(candidate_keys), "total_alerted_keys": len(merged)}, indent=2))
    return 0


def precheck_burn_command(
    out_dir: Path,
    gwl_dir: Path,
    wl_root: Path,
    days: int = 2,
    min_cost: float = 25.0,
    min_output: int = 100_000,
    no_refresh: bool = False,
    defer_ack: bool = False,
    out_format: str = "json",
) -> int:
    """Zero-LLM precheck for new HIGH_BURN_NO_COMMIT sessions.

    stdout is the alert JSON (unchanged contract); `out_format="ko"` prints only its 5-line Korean
    `alert_text_ko` instead, ready to forward as a message.

    Exit codes (fail-closed per H46):
      0 = threshold breached (alert candidate written to pending_burn_alert.json)
      1 = healthy / below threshold (no alert needed)
      2 = telemetry build/read/parse error (recorded to precheck_health.json; never confused with 1)
    """
    try:
        if not no_refresh:
            build_command(gwl_dir, wl_root, out_dir)
        ir_path = out_dir / "observatory-ir.json"
        if not ir_path.exists():
            msg = "no observatory-ir.json found"
            _write_precheck_health(out_dir, "ERROR", 2, error=msg)
            print(msg, file=sys.stderr)
            return 2
        ir = json.loads(ir_path.read_text(encoding="utf-8"))
        if not isinstance(ir, dict) or "feed" not in ir:
            msg = "malformed observatory-ir.json: missing feed"
            _write_precheck_health(out_dir, "ERROR", 2, error=msg)
            print(msg, file=sys.stderr)
            return 2
    except Exception as exc:
        msg = f"precheck telemetry error: {type(exc).__name__}: {exc}"
        _write_precheck_health(out_dir, "ERROR", 2, error=msg)
        print(msg, file=sys.stderr)
        return 2

    state_path = out_dir / "burn_alert_state.json"
    alerted_keys: list[str] = []
    if state_path.exists():
        try:
            alerted_keys = list(json.loads(state_path.read_text(encoding="utf-8")).get("alerted_keys", []))
        except (OSError, ValueError) as exc:
            msg = f"corrupt burn_alert_state.json: {type(exc).__name__}: {exc}"
            _write_precheck_health(out_dir, "ERROR", 2, error=msg)
            print(msg, file=sys.stderr)
            return 2
    alerted_set = set(alerted_keys)

    cutoff_day = (dt.datetime.now(resolve_local_tz()).date() - dt.timedelta(days=max(1, days) - 1)).isoformat()
    new_sessions: list[dict] = []
    new_keys: list[str] = []
    new_cost = 0.0
    new_output = 0
    priced = 0

    for fd in ir.get("feed", []):
        if fd.get("day", "") < cutoff_day:
            continue
        for s in fd.get("session_list", []):
            if s.get("attribution") != "HIGH_BURN_NO_COMMIT":
                continue
            k = f"{s.get('provider')}:{s.get('session_id')}:{s.get('model')}:{s.get('day')}"
            if k in alerted_set:
                continue
            alerted_set.add(k)
            new_keys.append(k)
            bk = s.get("buckets") or {}
            out_tok = int(bk.get("generated_output") or 0)
            new_output += out_tok
            if s.get("api_equiv_cost_usd") is not None:
                new_cost += float(s["api_equiv_cost_usd"])
                priced += 1
            new_sessions.append(s)

    if not new_sessions or (new_cost < min_cost and new_output < min_output):
        _write_precheck_health(
            out_dir,
            "OK_NO_BREACH",
            1,
            cutoff_day=cutoff_day,
            candidate_sessions=len(new_sessions),
            candidate_output=new_output,
            candidate_cost_usd=round(new_cost, 2),
        )
        print("[TokenBlame] 새 고소모 기준 초과 없음" if out_format == "ko" else "no new high-burn threshold breach")
        return 1

    new_sessions.sort(
        key=lambda r: (r["buckets"]["generated_output"] + r["buckets"]["fresh_input"]),
        reverse=True,
    )
    html_path = (out_dir / "observatory.html").resolve()
    delivery_state = "PENDING_ACK" if defer_ack else "CANDIDATE_EMITTED_UNCONFIRMED"
    alert_payload = {
        "detected_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cutoff_day": cutoff_day,
        "thresholds": {"min_cost": min_cost, "min_output": min_output, "days": days},
        "delivery_state": delivery_state,
        "candidate_keys": new_keys,
        "new_sessions_count": len(new_sessions),
        "new_generated_output": new_output,
        # Honest null: no priced session behind the sum means unmeasured, not $0.00
        "new_api_equiv_cost_usd": round(new_cost, 2) if priced else None,
        "priced_sessions_count": priced,
        "top_sessions": [
            {
                "day": s.get("day"),
                "provider": s.get("provider"),
                "model": s.get("model"),
                "repo_name": s.get("repo_name"),
                "lane": s.get("lane"),
                "generated_output": s["buckets"]["generated_output"],
                "fresh_input": s["buckets"]["fresh_input"],
                "api_equiv_cost_usd": s.get("api_equiv_cost_usd"),
            }
            for s in new_sessions[:8]
        ],
        "html_url": _file_url(html_path),
    }
    alert_payload["alert_text_ko"] = burn_alert_text_ko(alert_payload, new_sessions[0], defer_ack)
    pending_path = out_dir / "pending_burn_alert.json"
    pending_path.write_text(json.dumps(alert_payload, indent=2), encoding="utf-8")
    os.chmod(pending_path, 0o600)

    # Emit the decision BEFORE the dedup write: an interruption (timeout kill, closed pipe) between the two
    # re-emits the alert on the next check (at-least-once) instead of suppressing keys that never reached the caller.
    print(alert_payload["alert_text_ko"] if out_format == "ko" else json.dumps(alert_payload, indent=2), flush=True)

    if not defer_ack:
        updated_keys = (alerted_keys + new_keys)[-2000:]
        state_path.write_text(json.dumps({"alerted_keys": updated_keys}, indent=2), encoding="utf-8")
        os.chmod(state_path, 0o600)

    _write_precheck_health(
        out_dir,
        "ALERT_PENDING",
        0,
        cutoff_day=cutoff_day,
        delivery_state=delivery_state,
        new_sessions_count=len(new_sessions),
        new_generated_output=new_output,
        new_api_equiv_cost_usd=alert_payload["new_api_equiv_cost_usd"],
    )
    return 0


def _k(n: int) -> str:
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.1f}K" if n >= 1e3 else str(n)


def burn_alert_text_ko(p: dict, top: dict, defer_ack: bool) -> str:
    """Exactly five short Korean lines: what, how much, the worst session, which threshold, what to do."""
    n = int(p["new_sessions_count"])
    th = p["thresholds"]
    cost = p.get("new_api_equiv_cost_usd")
    cost_s = "추정 비용 미측정" if cost is None else f"추정 비용 ${cost:,.2f}"
    priced_s = f" (가격 있는 세션 {int(p.get('priced_sessions_count') or 0)}/{n})" if cost is not None else ""
    tb = top.get("buckets") or {}
    loop = (top.get("forensics") or {}).get("loop_warning") or "루프 경고 없음"
    tcost = top.get("api_equiv_cost_usd")
    breached = []
    if cost is not None and cost >= float(th["min_cost"]):
        breached.append(f"비용 ≥ ${float(th['min_cost']):,.2f} 초과")
    if int(p["new_generated_output"]) >= int(th["min_output"]):
        breached.append(f"출력 ≥ {_k(int(th['min_output']))} 초과")
    lines = [
        f"[TokenBlame] 고소모 무커밋 세션 {n}건 (최근 {int(th['days'])}일, {p['cutoff_day']}부터)",
        f"합계: 출력 {_k(int(p['new_generated_output']))} 토큰 · {cost_s}{priced_s}",
        f"최대: {top.get('day')} {top.get('repo_name') or top.get('lane') or '-'} · {top.get('model')} · "
        f"출력 {_k(int(tb.get('generated_output') or 0))} · "
        f"{'미측정' if tcost is None else f'${float(tcost):,.2f}'} · {loop}",
        "기준: " + (" · ".join(breached) or "기준 초과"),
        "확인: tokenblame open" + (" · 전달 후 tokenblame ack-burn-alert" if defer_ack else ""),
    ]
    return "\n".join(lines)


def _load_quota_rows(
    out_dir: Path,
    gwl_dir: Optional[Path],
    wl_root: Optional[Path],
    *,
    no_refresh: bool = False,
) -> list[dict[str, Any]]:
    db_path = out_dir / "observatory.sqlite"
    ir_path = out_dir / "observatory-ir.json"
    if db_path.is_file() and (not ir_path.is_file() or db_path.stat().st_mtime >= ir_path.stat().st_mtime):
        rows = query_window_rows(db_path)
        if rows is not None:
            return rows
    if ir_path.is_file():
        ir = json.loads(ir_path.read_text(encoding="utf-8"))
        return [s for fd in ir.get("feed", []) for s in fd.get("session_list", [])]
    if no_refresh:
        raise ValueError(f"no observatory-ir.json or observatory.sqlite in {out_dir}")
    build_command(gwl_dir, wl_root, out_dir)
    ir = json.loads(ir_path.read_text(encoding="utf-8"))
    return [s for fd in ir.get("feed", []) for s in fd.get("session_list", [])]


def quota_command(
    out_dir: Path,
    gwl_dir: Optional[Path],
    wl_root: Optional[Path],
    *,
    reset_anchor: Optional[str] = None,
    used_pct: Optional[float] = None,
    usd_per_pct: Optional[float] = None,
    next_reset: Optional[str] = None,
    quota_file: Optional[Path] = None,
    save: bool = False,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    plan: Optional[str] = None,
    as_of: Optional[str] = None,
    no_refresh: bool = False,
    as_json: bool = False,
    import_ledgers: Optional[list[Path]] = None,
) -> int:
    """Calibrate weekly subscription capacity and project runway to next reset."""
    cal_path = quota_file or (out_dir / "quota_calibration.json")
    stored: dict[str, Any] = {}
    if quota_file is not None:
        stored = load_quota_file(quota_file)
    elif cal_path.is_file():
        stored = load_quota_file(cal_path)

    eff_anchor = reset_anchor or stored.get("reset_anchor")
    if not eff_anchor:
        print("tokenblame quota: --reset-anchor is required (no saved quota_calibration.json found)", file=sys.stderr)
        return 2

    eff_usd_per_pct = usd_per_pct
    if eff_usd_per_pct is None and used_pct is None:
        if stored.get("usd_per_1pct") is not None:
            eff_usd_per_pct = stored["usd_per_1pct"]
        elif stored.get("usd_per_pct") is not None:
            eff_usd_per_pct = stored["usd_per_pct"]

    filters = stored.get("filters") if isinstance(stored.get("filters"), dict) else {}
    eff_provider = provider if provider is not None else filters.get("provider")
    eff_model = model if model is not None else filters.get("model")
    eff_plan = plan if plan is not None else stored.get("plan")
    eff_next = next_reset or (stored.get("next_reset") if reset_anchor is None else None)

    try:
        try:
            rows = _load_quota_rows(out_dir, gwl_dir, wl_root, no_refresh=no_refresh)
        except ValueError:
            if not import_ledgers:
                raise
            rows = []
        rows, _ = merge_session_dicts_with_ledgers(rows, import_ledgers or ())
        payload = calibrate_quota(
            rows,
            reset_anchor=eff_anchor,
            used_pct=used_pct,
            usd_per_pct=eff_usd_per_pct,
            next_reset=eff_next,
            as_of=as_of,
            provider=eff_provider,
            model=eff_model,
            plan=eff_plan,
        )
    except ValueError as exc:
        print(f"tokenblame quota: {exc}", file=sys.stderr)
        return 2

    if save:
        save_quota_file(out_dir / "quota_calibration.json", payload)
    print(json.dumps(payload, indent=2) if as_json else format_quota_table(payload))
    return 0


def export_ledger_command(
    out_dir: Path,
    gwl_dir: Optional[Path],
    wl_root: Optional[Path],
    *,
    output: Optional[Path] = None,
    host_tag: Optional[str] = None,
    since: Optional[str] = None,
    no_refresh: bool = False,
    as_json: bool = False,
) -> int:
    """Export prompt-free, path-free 4-bucket session ledger records as JSONL."""
    try:
        clean_tag = sanitize_host_tag(host_tag)
        if no_refresh:
            rows: list = _load_quota_rows(out_dir, gwl_dir, wl_root, no_refresh=True)
        else:
            out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(out_dir, 0o700)
            rows, _ = harvest_all(cache_db=harvest_cache_path(out_dir))
        records = export_ledger_records(rows, host_tag=clean_tag, since=since)
        if output is not None:
            write_ledger_jsonl(output, records)
            summary = {
                "exported": len(records),
                "output_path": str(output),
                "host_tag": clean_tag,
            }
            if as_json:
                print(json.dumps(summary, indent=2))
            else:
                print(f"Exported {len(records)} 4-bucket session(s) to {output}")
        else:
            if as_json:
                print(json.dumps({
                    "exported": len(records),
                    "host_tag": clean_tag,
                    "records": records,
                }, indent=2))
            else:
                for rec in records:
                    print(json.dumps(rec, separators=(",", ":")))
    except ValueError as exc:
        print(f"tokenblame export-ledger: {exc}", file=sys.stderr)
        return 2
    return 0


def bloat_command(
    out_dir: Path,
    gwl_dir: Optional[Path],
    wl_root: Optional[Path],
    *,
    top: int = 10,
    min_turns: int = 2,
    seed_tokens: Optional[int] = None,
    no_refresh: bool = False,
    as_json: bool = False,
    import_ledgers: Optional[list[Path]] = None,
) -> int:
    """Evaluate context-bloat tax and optimal new-chat break-even rotation thresholds."""
    try:
        try:
            rows = _load_quota_rows(out_dir, gwl_dir, wl_root, no_refresh=no_refresh)
        except ValueError:
            if not import_ledgers:
                raise
            rows = []
        rows, _ = merge_session_dicts_with_ledgers(rows, import_ledgers or ())
        report = analyze_bloat(rows, top=top, min_turns=min_turns, seed_tokens=seed_tokens)
    except ValueError as exc:
        print(f"tokenblame bloat: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if as_json else format_bloat_table(report))
    return 0


def record_hook_command(
    provider: str,
    spool_file: Path,
    emit_empty_json: bool = False,
) -> int:
    """Fast, fail-safe hook receiver reading stdin JSON and spooling 1:1 commit receipts."""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
        if raw.strip():
            record_hook_invocation(raw, provider=provider, spool_path=spool_file)
    except Exception:
        pass
    if emit_empty_json:
        print("{}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tokenblame")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    sub = parser.add_subparsers(dest="cmd", required=False)

    b = sub.add_parser("build", help="Harvest local agent logs, join Git survival, and build offline HTML dashboard")
    b.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    b.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    b.add_argument("--wb-root", type=Path, default=None, help=argparse.SUPPRESS)
    b.add_argument("--workspace-dir", type=Path, default=DEFAULT_WORKSPACE_DIR, help=argparse.SUPPRESS)
    b.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for SQLite store and HTML dashboard")
    b.add_argument("--shareable", action="store_true", help="Also emit privacy-redacted shareable-observatory.html & shareable-ir.json")
    b.add_argument("--view", choices=("auto", "public", "workbench"), default="auto", help="Dashboard layout profile (default: auto)")
    b.add_argument("--scan-root", type=Path, action="append", dest="scan_roots", default=None, help="Additional parent directory to scan for Git repos")
    b.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    b.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON build summary")
    b.add_argument("--pricing-file", type=Path, default=None, metavar="JSON",
                   help='Per-model USD/1M rates for this build: {"models": {"<id>": {"input", "cache_write", '
                        '"cache_read", "output"}}}; overrides or adds to the built-in card (no default file)')
    b.add_argument("--full-feed", action="store_true",
                   help=f"List every day in the HTML day feed (default: last {DEFAULT_FEED_DAYS} days; IR/SQLite keep all)")
    b.add_argument("--quota-file", type=Path, default=None, metavar="JSON",
                   help="Opt-in quota calibration JSON for rendering the dashboard fuel/runway card")
    b.add_argument("--reset-anchor", type=str, default=None,
                   help="Opt-in reset anchor (ISO-8601 or 'Sat 18:00 +08:00') to render dashboard quota card")
    b.add_argument("--used-pct", type=float, default=None, help="Current used quota percentage (0..100) for dashboard card")
    b.add_argument("--usd-per-pct", type=float, default=None, help="Calibrated API-equiv USD per 1%% quota for dashboard card")
    b.add_argument("--next-reset", type=str, default=None, help="Optional next reset timestamp for dashboard card")
    b.add_argument("--quota-provider", type=str, default=None, help="Optional provider filter for dashboard quota card")
    b.add_argument("--quota-model", type=str, default=None, help="Optional model filter for dashboard quota card")
    b.add_argument("--quota-plan", type=str, default=None, help="Optional plan label for dashboard quota card")
    b.add_argument("--import-ledger", type=Path, action="append", dest="import_ledgers", default=None,
                   help="Merge prompt-free 4-bucket JSONL ledger from another host (repeatable)")

    s = sub.add_parser("summary", help="Print sub-10ms summary from observatory.sqlite / observatory-ir.json")
    s.add_argument("--days", type=int, default=None, help="Limit summary to last N days")
    s.add_argument("--lane", "--repo", dest="lane", type=str, default=None, help="Filter by repository or lane substring")
    s.add_argument("--model", type=str, default=None, help="Filter by model substring")
    s.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    s.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    s.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    s.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Observatory data directory")
    s.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    o = sub.add_parser("open", help="Open offline HTML dashboard in browser (or TOKENBLAME_OPEN_COMMAND)")
    o.add_argument("--refresh", action="store_true", help="Rebuild ledger before opening")
    o.add_argument("--dry-run", action="store_true", help="Print target URL without launching browser")
    o.add_argument("--shareable", action="store_true", help="Open privacy-redacted shareable dashboard")
    o.add_argument("--view", choices=("auto", "public", "workbench"), default="auto", help="Dashboard layout profile when refreshing")
    o.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    o.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    o.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    o.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Observatory data directory")
    o.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    p = sub.add_parser("precheck-burn", help="Deterministic fail-closed precheck for high-burn alerts (0=alert,1=ok,2=error)")
    p.add_argument("--days", type=int, default=2)
    p.add_argument("--min-cost", type=float, default=25.0)
    p.add_argument("--min-output", type=int, default=100_000)
    p.add_argument("--no-refresh", action="store_true")
    p.add_argument("--defer-ack", action="store_true", help="Do not commit dedup keys until ack-burn-alert runs")
    p.add_argument("--format", choices=("json", "ko"), default="json", dest="out_format",
                   help="stdout: alert JSON (default) or only its 5-line Korean alert text")
    p.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    p.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    ab = sub.add_parser("ack-burn-alert", help="Commit pending_burn_alert.json candidate keys after confirmed delivery")
    ab.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)

    rh = sub.add_parser("record-hook", help="Record post-tool commit provenance out-of-repo (fail-safe)")
    rh.add_argument("--provider", type=str, default="claude")
    rh.add_argument("--spool-file", type=Path, default=DEFAULT_OUT_DIR / "commit_provenance.jsonl")
    rh.add_argument("--emit-empty-json", action="store_true")

    ini = sub.add_parser("init", help="Safely install (or --uninstall) 1:1 commit provenance hooks for detected agents")
    ini.add_argument("--claude", action="store_true", help="Target Claude Code (~/.claude/settings.json)")
    ini.add_argument("--gemini", action="store_true", help="Target Gemini CLI (~/.gemini/settings.json)")
    ini.add_argument("--uninstall", action="store_true", help="Remove TokenBlame hooks while preserving user hooks")
    ini.add_argument("--dry-run", action="store_true", help="Preview hook changes without writing files")
    ini.add_argument("--home-dir", type=Path, default=None, help="Override home directory (for testing)")
    ini.add_argument("--json", action="store_true", dest="as_json")

    doc = sub.add_parser("doctor", help="Inspect runtime prerequisites, agent transcript roots, hooks, and SQLite store")
    doc.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    doc.add_argument("--home-dir", type=Path, default=None, help="Override home directory (for testing)")
    doc.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    doc.add_argument("--json", action="store_true", dest="as_json")

    q = sub.add_parser("quota", help="Calibrate subscription 100%% capacity from 4-bucket telemetry and project runway")
    q.add_argument("--reset-anchor", type=str, default=None,
                   help="Window reset timestamp (ISO-8601 or weekday+HH:MM+offset like 'Sat 18:00 +08:00')")
    q.add_argument("--next-reset", type=str, default=None,
                   help="Optional next reset timestamp (defaults to 7 days after --reset-anchor)")
    q.add_argument("--used-pct", type=float, default=None, help="Reported used subscription quota percentage (0..100)")
    q.add_argument("--usd-per-pct", type=float, default=None, help="Stored/known API-equivalent USD per 1%% quota (>0)")
    q.add_argument("--quota-file", type=Path, default=None, metavar="JSON",
                   help="Load saved calibration JSON (defaults to <out-dir>/quota_calibration.json if present)")
    q.add_argument("--save", action="store_true", help="Save calibration result to <out-dir>/quota_calibration.json (0600)")
    q.add_argument("--provider", type=str, default=None, help="Filter sessions by provider (e.g. claude, codex)")
    q.add_argument("--model", type=str, default=None, help="Filter sessions by model substring")
    q.add_argument("--plan", type=str, default=None, help="Optional subscription plan label (e.g. 'Claude Max')")
    q.add_argument("--as-of", type=str, default=None, help="Reference ISO-8601 timestamp (default: now)")
    q.add_argument("--no-refresh", action="store_true", help="Do not run build if observatory data is missing")
    q.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    q.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    q.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    q.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Observatory data directory")
    q.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    q.add_argument("--import-ledger", type=Path, action="append", dest="import_ledgers", default=None,
                   help="Merge prompt-free 4-bucket JSONL ledger from another host (repeatable)")

    el = sub.add_parser("export-ledger", help="Export prompt-free, path-free 4-bucket session ledger as JSONL")
    el.add_argument("--output", type=Path, default=None, help="Output JSONL file path (default: stdout)")
    el.add_argument("--host-tag", type=str, default=None, help="Optional safe label for this host (no filesystem paths)")
    el.add_argument("--since", type=str, default=None, help="Filter sessions since N days (e.g. '7' or '7d') or ISO-8601 timestamp")
    el.add_argument("--no-refresh", action="store_true", help="Read existing store instead of re-harvesting logs")
    el.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary (or JSON object when stdout)")
    el.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    el.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    el.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Observatory data directory")
    el.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    bl = sub.add_parser("bloat", help="Compute context-bloat tax and optimal new-chat break-even turn per session")
    bl.add_argument("--top", type=int, default=10, help="Show top N bloated sessions (default: 10)")
    bl.add_argument("--min-turns", type=int, default=2, help="Minimum session turns to evaluate (default: 2)")
    bl.add_argument("--seed-tokens", type=int, default=None, help="Override cold-start context seed token count")
    bl.add_argument("--no-refresh", action="store_true", help="Do not run build if observatory data is missing")
    bl.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    bl.add_argument("--import-ledger", type=Path, action="append", dest="import_ledgers", default=None,
                    help="Merge prompt-free 4-bucket JSONL ledger from another host (repeatable)")
    bl.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    bl.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    bl.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Observatory data directory")
    bl.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    args = parser.parse_args(argv)
    tz_override = getattr(args, "tz", None)
    if tz_override:
        try:
            resolve_local_tz(tz_override)
        except Exception as exc:
            print(f"invalid --tz value {tz_override!r}: {exc}", file=sys.stderr)
            return 2
        os.environ["TOKENBLAME_TZ"] = tz_override

    if args.cmd is None:
        build_command()
        summary_command(DEFAULT_OUT_DIR, DEFAULT_GWL_CURRENT, DEFAULT_WL_ROOT, days=30)
        return 0
    if args.cmd == "build":
        q_opts = {
            "reset_anchor": args.reset_anchor,
            "used_pct": args.used_pct,
            "usd_per_pct": args.usd_per_pct,
            "next_reset": args.next_reset,
            "provider": args.quota_provider,
            "model": args.quota_model,
            "plan": args.quota_plan,
        }
        try:
            res = build_command(
                args.gwl_dir,
                args.wl_root,
                args.out_dir,
                args.wb_root,
                args.workspace_dir,
                shareable=args.shareable,
                extra_scan_roots=args.scan_roots,
                view_mode=args.view,
                full_feed=args.full_feed,
                pricing_file=args.pricing_file,
                quota_file=args.quota_file,
                quota_opts=q_opts if any(v is not None for v in q_opts.values()) else None,
                import_ledgers=args.import_ledgers,
            )
        except ValueError as exc:
            if (args.pricing_file is None and args.quota_file is None and args.reset_anchor is None
                    and args.used_pct is None and args.usd_per_pct is None and not args.import_ledgers):
                raise
            print(f"tokenblame: {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            t = res["totals"]
            mb = t["measured_buckets"]
            dur = t.get("durability") or {}
            ls = dur.get("line_survival_30d_pct")
            surv_s = f"{ls}% HEAD line retention (recent 30d commits)" if ls is not None else f"{dur.get('commit_survival_pct', 100.0)}% commit survival"
            print(f"# TokenBlame Build Complete ({res['discovered_repos_count']} repos · {t['commits']:,} commits)")
            est_v = t.get("api_equiv_cost_usd")
            est_s = f"${est_v:,.2f}" if est_v is not None else "UNMEASURED"
            print(f"- Tokens: Out {mb['generated_output']:,} | Fresh {mb['fresh_input']:,} | CacheRead {mb['cached_read']:,} | Est. {est_s}")
            print(f"- Durability: {surv_s} ({dur.get('ai_attributed_commits', 0)} AI commits, {dur.get('ai_reverted_commits', 0)} reverted)")
            ch_line = changes_line(res.get("since_last_build"))
            if ch_line:
                print(f"- {ch_line}")
            pf = res.get("pricing_file")
            if pf:
                print(f"- Pricing file: priced {pf['priced_sessions']:,} sessions across {len(pf['by_model'])} models "
                      f"({pf['still_unpriced_sessions']:,} still unpriced; unused file models: "
                      f"{', '.join(pf['unused_models']) or 'none'})")
            print(f"- Dashboard: {_file_url(res['html_path'])}")
            if res.get("shareable_html_path"):
                print(f"- Shareable: {_file_url(res['shareable_html_path'])}")
        return 0
    if args.cmd == "summary":
        summary_command(args.out_dir, args.gwl_dir, args.wl_root, args.days, args.lane, args.model, args.as_json)
        return 0
    if args.cmd == "open":
        open_command(
            args.out_dir,
            args.gwl_dir,
            args.wl_root,
            args.refresh,
            args.dry_run,
            shareable=args.shareable,
            view_mode=args.view,
            as_json=args.as_json,
        )
        return 0
    if args.cmd == "precheck-burn":
        return precheck_burn_command(
            args.out_dir, args.gwl_dir, args.wl_root,
            args.days, args.min_cost, args.min_output, args.no_refresh, args.defer_ack,
            out_format=args.out_format,
        )
    if args.cmd == "ack-burn-alert":
        return ack_burn_alert_command(args.out_dir)
    if args.cmd == "record-hook":
        return record_hook_command(args.provider, args.spool_file, args.emit_empty_json)
    if args.cmd == "init":
        selected: list[str] = []
        if args.claude:
            selected.append("claude")
        if args.gemini:
            selected.append("gemini_cli")
        res = init_hooks(
            home_dir=args.home_dir,
            providers=tuple(selected) if selected else ("auto",),
            uninstall=args.uninstall,
            dry_run=args.dry_run,
        )
        if args.as_json:
            print(json.dumps(res, indent=2))
        else:
            if not res["results"]:
                print("No supported agent config directories (~/.claude or ~/.gemini) detected.")
            for item in res["results"]:
                bak = f" (backup: {item['backup_path']})" if item.get("backup_path") else ""
                print(f"[{item['provider']}] {item['status']}: {item['settings_path']}{bak}")
        return 0 if all(r.get("status") != "error" for r in res["results"]) else 2
    if args.cmd == "doctor":
        rep = run_doctor(home_dir=args.home_dir, out_dir=args.out_dir, tz_name=tz_override)
        if args.as_json:
            print(json.dumps(rep, indent=2))
        else:
            print(f"# TokenBlame Doctor ({rep['status']})")
            print(f"- Python: {rep['python_version']} | git: {'ok' if rep['git_available'] else 'MISSING'} | TZ: {rep['timezone']}")
            detected = ", ".join(k for k, v in rep["agents_detected"].items() if v) or "none"
            print(f"- Agent log roots detected: {detected}")
            hooks_s = ", ".join(f"{k}={v}" for k, v in rep["hooks_status"].items())
            print(f"- 1:1 Provenance hooks: {hooks_s}")
            print(f"- Store: {rep['out_dir']} (sqlite={'yes' if rep['sqlite_store_exists'] else 'no'}, spool_records={rep['provenance_spool_records']})")
            vz = rep.get("verified_zero")
            if vz:
                print(f"- {vz['why']}" + (f" Fix: {vz['fix']}" if vz.get("fix") else ""))
            if rep.get("optional_settings"):
                print("\n".join(optional_settings_lines(rep["optional_settings"])))
        return 0 if rep["status"] == "OK" else 1
    if args.cmd == "quota":
        return quota_command(
            args.out_dir,
            args.gwl_dir,
            args.wl_root,
            reset_anchor=args.reset_anchor,
            used_pct=args.used_pct,
            usd_per_pct=args.usd_per_pct,
            next_reset=args.next_reset,
            quota_file=args.quota_file,
            save=args.save,
            provider=args.provider,
            model=args.model,
            plan=args.plan,
            as_of=args.as_of,
            no_refresh=args.no_refresh,
            as_json=args.as_json,
            import_ledgers=args.import_ledgers,
        )
    if args.cmd == "export-ledger":
        return export_ledger_command(
            args.out_dir,
            args.gwl_dir,
            args.wl_root,
            output=args.output,
            host_tag=args.host_tag,
            since=args.since,
            no_refresh=args.no_refresh,
            as_json=args.as_json,
        )
    if args.cmd == "bloat":
        return bloat_command(
            args.out_dir,
            args.gwl_dir,
            args.wl_root,
            top=args.top,
            min_turns=args.min_turns,
            seed_tokens=args.seed_tokens,
            no_refresh=args.no_refresh,
            as_json=args.as_json,
            import_ledgers=args.import_ledgers,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
