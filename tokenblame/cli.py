"""CLI entry point for ai-tokenblame (build, summary, open)."""
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import datetime as dt
import gc
import itertools
import json
import math
import os
from pathlib import Path, PurePath
import re
import shlex
import shutil
import sqlite3
from contextlib import closing
import subprocess
import sys
from typing import Any, Callable, Optional
from urllib.parse import quote

from tokenblame import __version__, guard_route, pr_roi, prescribe
from tokenblame.calibration import stats_cache_calibration
from tokenblame.config import board_root, env_path, wb_root as env_wb_root
from tokenblame.fsutil import (
    LinkRefused, PrintableStream, claim_files, ensure_private_dir, printable, refuse_side_links, sqlite_uri,
    write_private_text,
)
from tokenblame.gitenv import given_up
from tokenblame.harvesters import IncrementalCache, harvest_all, harvest_cache_path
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
    query_observations,
    query_commit_columns,
    query_summary_from_store,
    query_window_rows,
    stored_format_warnings,
    undated_records,
    write_observatory_store,
)
from tokenblame.changes import SNAPSHOT_NAME, changes_line, load_changes, record_build
from tokenblame.bloat import analyze_bloat, format_bloat_table
from tokenblame.columns import column_report, columns_headline
from tokenblame.ledger import (
    export_ledger_records,
    export_salt,
    merge_session_dicts_with_ledgers,
    merge_sessions_with_ledgers,
    sanitize_host_tag,
    write_ledger_jsonl,
)
from tokenblame.log_format import background_text, format_warnings, unrecorded_text, unsplit_text, warning_text
from tokenblame.optin import optional_settings_lines
from tokenblame.quota import (
    CLAUDE_WEEK_SEC,
    CODEX_WEEK_MIN,
    ESTIMATE_NOTE,
    calibrate_quota,
    codex_window,
    format_quota_table,
    latest_claude_weekly_limit,
    latest_codex_rate_limits,
    load_quota_file,
    parse_anchor_spec,
    parse_iso_dt,
    rate_is_stale,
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


def author_filter_line(totals: dict) -> str:
    """One build-summary line for the author filter; loud (`!!`) whenever commits were counted unfiltered."""
    af = totals.get("author_filter") or {}
    head = (f"Author filter: {af.get('status', 'UNMEASURED')} (source={af.get('source', 'unknown')}, "
            f"allow_patterns={af.get('allow_patterns', 0)}, repos_by_source={af.get('repos_by_source') or {}})")
    return f"!! {af['warning']} [{head}]" if af.get("warning") else head


def outcome_sources(wl_root: Optional[Path], wb_root: Optional[Path], episodes: list, handoffs: list) -> dict:
    """Which outcome sources this build read, so the page can fail closed instead of reporting "none detected"
    when a source was never wired (episodes: TOKENBLAME_WL_ROOT; handoffs: TOKENBLAME_WB_ROOT)."""
    return {
        "episodes": {"env": "TOKENBLAME_WL_ROOT", "wired": bool(wl_root and Path(wl_root).exists()),
                     "loaded": len(episodes or [])},
        "handoffs": {"env": "TOKENBLAME_WB_ROOT", "wired": bool(wb_root and Path(wb_root).exists()),
                     "loaded": len(handoffs or [])},
    }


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


def _model_scope_reason(model: str, saved_model: Optional[str]) -> str:
    scope = (f"model {saved_model} without an explicit --usd-per-pct" if saved_model == model
             else f"model {saved_model}" if saved_model else "all models")
    return (f"--model {model}: the saved $ per 1% was calibrated on {scope} of the provider, so it cannot "
            "calibrate this model's spend; pass --usd-per-pct to calibrate this model")


def _blank_filter_reason(provider: Optional[str], model: Optional[str], prefix: str = "--") -> Optional[str]:
    """A given but blank provider / model filter would silently widen the spend set (blank means "all"), so a saved
    or scoped calibration would apply to spend it was not measured on: refuse it."""
    for name, val in (("provider", provider), ("model", model)):
        if val is not None and not str(val).strip():
            return f"{prefix}{name} must not be blank (omit it to use the saved filter)"
    return None


def _saved_rate_scoped(saved: dict[str, Any], model: Optional[str]) -> bool:
    """Whether a saved file's $ per 1% / used % may calibrate spend under `model`: always without a model filter;
    with one, only when the file was saved with that model *and* its rate was given explicitly (--usd-per-pct)."""
    if not model:
        return True
    filters = saved.get("filters") if isinstance(saved.get("filters"), dict) else {}
    return filters.get("model") == model and _saved_rate_origin(saved).get("saved_rate_source") == "flag"


def _saved_rate_origin(saved: dict[str, Any]) -> dict[str, Any]:
    """Where a saved calibration file's $ per 1% came from (its own `anchor_source`), for display. A file that was
    itself re-saved from a saved file keeps the original source."""
    src = saved.get("anchor_source") if isinstance(saved.get("anchor_source"), dict) else {}
    out: dict[str, Any] = {}
    if src.get("usd_per_pct") == "saved_file" and src.get("saved_rate_source"):
        out["saved_rate_source"] = src["saved_rate_source"]
    elif src.get("usd_per_pct"):
        out["saved_rate_source"] = src["usd_per_pct"]
    for k in ("calibration_window", "calibration_window_usd", "calibration_window_sessions"):
        if src.get(k) is not None:
            out[k] = src[k]
    return out


def _resolve_quota_opts(
    quota_file: Optional[Path] = None,
    quota_opts: Optional[dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """Merge opt-in quota JSON file and explicit CLI/API overrides; returns None if neither given."""
    opts = dict(quota_opts or {})
    has_explicit = any(opts.get(k) is not None for k in ("reset_anchor", "used_pct", "usd_per_pct"))
    if quota_file is None and not has_explicit:
        return None
    blank = _blank_filter_reason(opts.get("provider"), opts.get("model"), prefix="--quota-")
    if blank:
        raise ValueError(blank)
    loaded = load_quota_file(quota_file) if quota_file else {}
    filters = loaded.get("filters") if isinstance(loaded.get("filters"), dict) else {}
    # Same provider check as `tokenblame quota`: never inherit another provider's anchor, used % or rate.
    prov_req = str(opts.get("provider") or "").strip().lower() or None
    st_prov = str(filters.get("provider") or "").strip().lower() or None
    scoped_out = bool(loaded and prov_req and st_prov and st_prov != prov_req)
    if scoped_out:
        loaded, filters = {}, {}
    reset_anchor = opts.get("reset_anchor") or loaded.get("reset_anchor")
    if not reset_anchor:
        why = f" (the quota file is for provider {st_prov!r}, not {prov_req!r})" if scoped_out else ""
        raise ValueError(f"quota requires --reset-anchor (or a quota file containing reset_anchor){why}")
    model = opts.get("model") if opts.get("model") is not None else filters.get("model")
    # A saved rate / used % is provider-wide unless it was given explicitly for the same model filter.
    saved_ok = _saved_rate_scoped(loaded, model)
    usd_per_pct = opts.get("usd_per_pct")
    if not saved_ok:
        pass
    elif usd_per_pct is None and loaded.get("usd_per_1pct") is not None and opts.get("used_pct") is None:
        usd_per_pct = loaded["usd_per_1pct"]
    elif usd_per_pct is None and loaded.get("usd_per_pct") is not None and opts.get("used_pct") is None:
        usd_per_pct = loaded["usd_per_pct"]
    used_pct = opts.get("used_pct")
    if saved_ok and used_pct is None and usd_per_pct is None and loaded.get("used_pct") is not None:
        used_pct = loaded["used_pct"]
    withhold = None
    if not saved_ok and usd_per_pct is None and used_pct is None and (
            loaded.get("usd_per_1pct") is not None or loaded.get("usd_per_pct") is not None):
        withhold = _model_scope_reason(model, filters.get("model"))
    origin = _saved_rate_origin(loaded) if (usd_per_pct is not None and opts.get("usd_per_pct") is None) else {}
    provider = opts.get("provider") if opts.get("provider") is not None else filters.get("provider")
    saved_rate = usd_per_pct is not None and opts.get("usd_per_pct") is None
    return {
        "stale_rate": saved_rate and rate_is_stale(loaded, provider),
        **({"rate_origin": dict(origin, usd_per_pct="saved_file")} if origin else {}),
        **({"withhold_usd": withhold} if withhold else {}),
        "reset_anchor": reset_anchor,
        "used_pct": used_pct,
        "usd_per_pct": usd_per_pct,
        "next_reset": opts.get("next_reset") or loaded.get("next_reset"),
        "as_of": opts.get("as_of"),
        "provider": provider,
        "model": model,
        "plan": opts.get("plan") if opts.get("plan") is not None else loaded.get("plan"),
    }


@contextlib.contextmanager
def _no_cycle_collection():
    """A build makes millions of long-lived objects and next to no reference cycles; the cycle collector would walk
    all of them again and again (about a quarter of an unchanged build)."""
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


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
    legacy_receipt_fallback: bool = False,
    legacy_cutover_epoch: Optional[float] = None,
    review_metadata: Optional[Path] = None,
    full: bool = False,
) -> dict:
    """Harvest, join and render. `full` reads every live transcript and asks Git everything again. A `pricing_file` (no default) prices models for this build only;
    it raises ValueError before anything is written when the file is malformed."""
    if legacy_receipt_fallback and legacy_cutover_epoch is None:
        raise ValueError("--legacy-receipt-fallback requires --legacy-cutover")
    rates = load_pricing_file(pricing_file) if pricing_file else None
    resolved_quota = _resolve_quota_opts(quota_file=quota_file, quota_opts=quota_opts)
    with user_pricing(rates), _no_cycle_collection():
        result, sessions = _build_once(gwl_dir, wl_root, out_dir, wb_root, workspace_dir, shareable,
                                       extra_scan_roots, view_mode, full_feed, quota_opts=resolved_quota,
                                       import_ledgers=import_ledgers, review_metadata=review_metadata,
                                       legacy_receipt_fallback=legacy_receipt_fallback,
                                       legacy_cutover_epoch=legacy_cutover_epoch, full=full)
    if rates is not None and pricing_file is not None:
        result["pricing_file"] = pricing_file_report(pricing_file, rates, sessions)
    return result


def parse_cutover(value: Optional[str]) -> Optional[float]:
    """`--legacy-cutover` value (ISO-8601 with offset, or a UTC epoch number) -> UTC epoch; None stays None."""
    if value is None:
        return None
    s = value.strip()
    try:
        return float(s)
    except ValueError:
        pass
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        raise ValueError("--legacy-cutover needs an explicit UTC offset")
    return d.timestamp()


def attribution_v3_command(
    out_dir: Path,
    provenance_file: Optional[Path] = None,
    legacy_receipt_fallback: bool = False,
    legacy_cutover_epoch: Optional[float] = None,
    extra_scan_roots: Optional[list[Path]] = None,
) -> dict:
    """Writer v3 read-only attribution run (fixed entry point for the U4 labelled evaluation).

    Harvests the local agent transcripts, discovers local Git repos and runs the 6-gate resolver without
    survival work. Reads transcripts, repos and (optionally) a provenance ledger read-only; writes ONLY into
    `out_dir`, which must not be the default data directory: `harvest_cache.<rev>.sqlite`, `exact_v3.jsonl`
    (one row per EXACT commit) and `attribution_v3_diagnostics.json`."""
    if legacy_receipt_fallback and legacy_cutover_epoch is None:
        raise ValueError("--legacy-receipt-fallback requires --legacy-cutover")
    out_dir = Path(out_dir).expanduser()
    default_real = os.path.realpath(str(DEFAULT_OUT_DIR))
    out_real = os.path.realpath(str(out_dir))
    if out_real == default_real or out_real.startswith(default_real.rstrip(os.sep) + os.sep):
        raise ValueError("attribution-v3 refuses the default data directory; pass a scratch --out-dir")
    claim_files(out_dir, "exact_v3.jsonl", "attribution_v3_diagnostics.json")
    cache_db = harvest_cache_path(out_dir)
    sessions, harvest_stats = harvest_all(cache_db=cache_db)
    prov = load_commit_provenance(provenance_file) if provenance_file else []
    ir = build_observatory_ir(
        sessions=sessions, commits=[], episodes=[], repo_map={}, harvest_stats=harvest_stats,
        cache_db=cache_db, provenance_records=prov, extra_scan_roots=extra_scan_roots, discover_repos=True,
        compute_survival=False, legacy_receipt_fallback=legacy_receipt_fallback,
        legacy_cutover_epoch=legacy_cutover_epoch,
    )
    commit_info = {c["oid"]: c for fd in ir.get("feed", []) for c in fd.get("commit_list", [])}
    rows: list[dict[str, Any]] = []
    for s in sessions:
        for tier, oids in (("EXACT_TRANSCRIPT_OID", s.exact_oids), ("EXACT_HOOK_OID", s.provenance_oids)):
            for oid in oids:
                c = commit_info.get(oid) or {}
                kinds = sorted({e.evidence_kind for e in s.commit_evidence
                                if e.status == "ok" and oid.startswith(e.oid_token)})
                rows.append({"commit_oid": oid, "tier": tier, "session_id": s.session_id, "provider": s.provider,
                             "repo_root": c.get("repo_root"), "committer_epoch": c.get("committer_epoch"),
                             "evidence_kinds": kinds})
    rows.sort(key=lambda r: (r["tier"], r["commit_oid"], r["session_id"]))
    exact_path = out_dir / "exact_v3.jsonl"
    diag_path = out_dir / "attribution_v3_diagnostics.json"
    write_private_text(exact_path, "".join(json.dumps(r) + "\n" for r in rows))
    t = ir["totals"]
    by_provider: dict[str, dict[str, int]] = {}
    for s in sessions:
        bp = by_provider.setdefault(s.provider, {"evidence_ok": 0, "evidence_contest": 0, "exact_commits": 0})
        for e in s.commit_evidence:
            bp["evidence_ok" if e.status == "ok" else "evidence_contest"] += 1
    for r in rows:
        if r["tier"] == "EXACT_TRANSCRIPT_OID":
            by_provider.setdefault(r["provider"], {"evidence_ok": 0, "evidence_contest": 0,
                                                   "exact_commits": 0})["exact_commits"] += 1
    diag = {
        "sessions": len({s.session_id for s in sessions}),
        "session_records": len(sessions),
        "sessions_by_provider": {p: len({s.session_id for s in sessions if s.provider == p})
                                 for p in sorted({s.provider for s in sessions})},
        "by_provider": by_provider,
        "harvest_stats": harvest_stats,
        "commits": t["commits"],
        "discovered_repos": ir.get("discovered_repos_count"),
        "commit_stage_counts": t["commit_stage_counts"],
        "causality_breakdown": t["causality_breakdown"],
        "transcript_attribution_diagnostics": t["transcript_attribution_diagnostics"],
    }
    write_private_text(diag_path, json.dumps(diag, indent=2, sort_keys=True, default=str))
    return {"exact_path": str(exact_path), "diagnostics_path": str(diag_path), "exact_rows": len(rows), **diag}


def _old_shared_files(out_dir: Path) -> list[str]:
    """The files for others here that a version before 3.1.3 made: they can say more than this version lets out."""
    page, data = out_dir / "shareable-observatory.html", out_dir / "shareable-ir.json"
    old, size, mark = [], 1 << 20, b'"epoch_sec"'  # read in pieces: the files can be large. The mark: the time of a session or commit
    if page.is_file():
        with page.open("rb") as f:
            title = re.search(rb"<title>TokenBlame v(\d+)\.(\d+)\.(\d+)", f.read(size))
        if title and tuple(map(int, title.groups())) < (3, 1, 3):
            old.append(str(page))
    if data.is_file():
        found, end = bool(old), b""  # one build makes both files
        with data.open("rb") as f:
            while not found and (piece := f.read(size)):
                found, end = mark in end + piece, piece[-len(mark):]
        if found:
            old.append(str(data))
    return old


def _checked(what: str, check: Callable[[], Any]) -> Any:
    """The result of a check beside the work of a command. It never stops the command: if it fails, one line says so."""
    try:
        return check()
    except Exception:
        print(f"WARNING could not check {what}", file=sys.stderr)
        return None


_UNDATED, _OLD_SHARED = "for records without a readable time", "for files for others that an older version made"
_DAMAGED = ".damaged"


def _set_damaged_aside(out_dir: Path) -> bool:
    """Rename each of our two databases that SQLite cannot read any more. Nothing is deleted: the cache may be the only
    place that still has the sessions of deleted logs."""
    moved = False
    for db in (harvest_cache_path(out_dir), out_dir / "observatory.sqlite"):
        refuse_side_links(db)
        try:
            with contextlib.closing(sqlite3.connect(sqlite_uri(db, "mode=ro"), uri=True)) as conn:
                sound = conn.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        except sqlite3.Error as exc:
            sound = not _is_damage(exc)
        if sound:
            continue
        n = next(i for i in itertools.count(1) if not (out_dir / f"{db.name}{_DAMAGED}-{i}").exists())
        for suffix in ("-journal", "-wal", "-shm", ""):
            if (out_dir / (db.name + suffix)).exists():
                os.replace(out_dir / (db.name + suffix), out_dir / f"{db.name}{_DAMAGED}-{n}{suffix}")
        moved = True
    return moved


def _is_damage(exc: BaseException) -> bool:
    return getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _despite_damage(out_dir: Path, work: Callable[[], Any]) -> Any:
    """Do `work`; if it fails on a damaged database of ours, set that aside and do it once more."""
    try:
        return work()
    except sqlite3.DatabaseError as exc:
        if not _is_damage(exc) or not _set_damaged_aside(out_dir):
            raise
    return work()


def _build_once(*args: Any, **kwargs: Any) -> tuple[dict, list[SessionRecord]]:
    out_dir = args[2]
    result, sessions = _despite_damage(out_dir, lambda: _build(*args, **kwargs))
    damaged = sorted(p.name for p in out_dir.glob(f"*{_DAMAGED}-*") if not p.name.endswith(("-journal", "-wal", "-shm")))
    if damaged:
        result["damaged_files"] = damaged
    return result, sessions


def _build(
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
    legacy_receipt_fallback: bool = False,
    legacy_cutover_epoch: Optional[float] = None,
    review_metadata: Optional[Path] = None,
    full: bool = False,
) -> tuple[dict, list[SessionRecord]]:
    claim_files(out_dir, "observatory-ir.json", "observatory.html", SNAPSHOT_NAME, "observatory.sqlite",
                *(("shareable-ir.json", "shareable-observatory.html") if shareable else ()))
    cache_db = harvest_cache_path(out_dir)
    if full:
        cache = IncrementalCache(cache_db)
        cache.forget()
        cache.close()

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
        review_metadata=review_metadata,
        legacy_receipt_fallback=legacy_receipt_fallback,
        legacy_cutover_epoch=legacy_cutover_epoch,
    )
    if ledger_stats["files_imported"] > 0:
        ir["imported_ledgers"] = ledger_stats
    ir["totals"]["outcome_sources"] = outcome_sources(wl_root, wb_root, episodes, handoffs)
    ir["totals"]["claude_stats_cache_calibration"] = stats_cache_calibration(
        Path.home() / ".claude" / "stats-cache.json", sessions)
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
    # A number that is not finite is an error here, not `Infinity` in a file that other programs then refuse.
    write_private_text(ir_path, json.dumps(ir, separators=(",", ":"), allow_nan=False))
    write_private_text(html_path, printable(html_out))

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
        write_private_text(s_ir_path, json.dumps(s_ir, separators=(",", ":"), allow_nan=False))
        write_private_text(s_html_path, printable(s_html))
        result["shareable_ir_path"] = str(s_ir_path)
        result["shareable_html_path"] = str(s_html_path)
    for key, found in (("undated", _checked(_UNDATED, lambda: undated_records(out_dir))),
                       ("old_shared_files", _checked(_OLD_SHARED, lambda: _old_shared_files(out_dir)))):
        if found:
            result[key] = found
    return result, sessions


def _load_or_build_ir(out_dir: Path, gwl_dir: Path, wl_root: Path) -> dict:
    ir_path = out_dir / "observatory-ir.json"
    if not ir_path.exists():
        build_command(gwl_dir, wl_root, out_dir)
    return json.loads(ir_path.read_text(encoding="utf-8"))


def read_problems(built: dict) -> list[str]:
    """What the build could not read; printed after every build so that a low total is never silent."""
    out = [f"WARNING {warning_text(w)}" for w in built["totals"].get("format_warnings") or []]
    stats = built.get("harvest_stats") or {}
    if stats.get("codex_zst_skipped"):
        out.append(f"WARNING {stats['codex_zst_skipped']:,} compressed Codex logs (.jsonl.zst) were not read: "
                   "no zstd reader was found (install the zstd program); totals are too low")
    if stats.get("codex_sqlite_error"):
        out.append("WARNING could not read the Codex thread database (state_5.sqlite); "
                   "sessions that are only there are missing")
    if stats.get("old_caches_unread"):
        out.append("WARNING could not read the cache of an older version (" + ", ".join(stats["old_caches_unread"])
                   + "); sessions of deleted logs that only it keeps are missing")
    if built.get("undated"):
        out.append(f"WARNING records without a readable time: {built['undated']['records']:,}. Their {built['undated']['tokens']:,} "
                   "tokens are in the totals, but under no day: the list of days, every --days window, quota, bloat and "
                   "precheck-burn lack them")
    out += [f"WARNING {path} was made by an older version and can show private names. Do not share it: delete it, or make "
            "it again with: tokenblame build --shareable" for path in built.get("old_shared_files") or []]
    out += [f"WARNING Git does not answer in {repo}: nothing new was measured there in this build. If you do not know why, "
            "look at the folder's .git" for repo in sorted(given_up)]
    if built.get("damaged_files"):
        out.append("WARNING TokenBlame's own database was damaged; it was set aside and made anew from the logs ("
                   + ", ".join(built["damaged_files"]) + "). Sessions whose logs are deleted are missing if only it had "
                   "them. Move that file elsewhere to end this warning")
    return out


def _warn_undated(out_dir: Path) -> None:
    """For a command that reads the days in the store and not a new build."""
    for line in read_problems({"totals": {}, "undated": _checked(_UNDATED, lambda: undated_records(out_dir))}):
        print(line, file=sys.stderr)


def first_screen_text(payload: dict, rows: list[dict]) -> str:
    """The screen of plain `tokenblame`: the totals of the window and its three largest sessions without a commit."""
    days, t = payload["filters"]["days"], payload["totals"]
    head = f"TokenBlame (last {days} days): "
    ids = {r["session_id"] for r in rows}
    if not ids:
        return head + ("no agent sessions found\n\nWhich log folders are read: "
                       "https://github.com/espressolee/tokenblame#supported-agents\nCheck the setup: tokenblame doctor")

    def usd(v: Optional[float], none: str) -> str:
        return f"${v:,.2f}" if v is not None else none

    unpriced = len({r["session_id"] for r in rows if r.get("api_equiv_cost_usd") is None})
    cost = t["api_equiv_cost_usd"]
    out = [f"{head}{len(ids):,} session{'s' * (len(ids) != 1)}, {t['commits']:,} commit{'s' * (t['commits'] != 1)}, "
           + ("cost not known (no price for these models)" if cost is None else f"{usd(cost, '')} estimated at API rates"),
           f"Tokens: {t['generated_output']:,} output | {t['fresh_input']:,} fresh input | {t['cached_read']:,} cache read"]
    if unpriced and cost is not None:
        out.append(f"{unpriced:,} of {len(ids):,} sessions has no price, or only in part, and is not fully in the cost"
                   if unpriced == 1 else
                   f"{unpriced:,} of {len(ids):,} sessions have no price, or only in part, and are not fully in the cost")
    burns = payload["top_high_burn_no_commit"][:3]
    out += ["", "Largest sessions without a linked commit (research and review also look like this):" if burns
            else "No high-use session without a linked commit."]
    for n, b in enumerate(burns, 1):
        loop = f" | {b['loop_warning']}" if b.get("loop_warning") else ""
        out.append(f"{n}. {b['day']} | {b['repo'] or '-'} | {b['model']} | {b['generated_output']:,} output | "
                   f"{usd(b['cost_usd'], 'no price')}{loop}")
    text = "\n".join([*out, "", "Details: tokenblame open"])
    return text.encode("ascii", "backslashreplace").decode("ascii")


def summary_command(
    out_dir: Path,
    gwl_dir: Path,
    wl_root: Path,
    days: int | None = None,
    lane: str | None = None,
    model_filter: str | None = None,
    as_json: bool = False,
    wb_root: Optional[Path] = None,
    first_screen: bool = False,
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
    elif first_screen:
        print(first_screen_text(payload, window_rows or []))
    else:
        t = payload["totals"]
        mb =t.get("measured_buckets", t)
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
    old = _checked(_OLD_SHARED, lambda: _old_shared_files(out_dir)) if shareable else []
    for line in read_problems({"totals": {}, "old_shared_files": old}):
        print(line, file=sys.stderr)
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
        ensure_private_dir(out_dir)
        health_path = out_dir / "precheck_health.json"
        payload = {
            "checked_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": status,
            "exit_code": exit_code,
            **extra,
        }
        write_private_text(health_path, json.dumps(payload, indent=2))
    except OSError:
        pass


def ack_burn_alert_command(out_dir: Path) -> int:
    """Confirm delivery of pending_burn_alert.json and commit its candidate keys into burn_alert_state.json."""
    pending_path = out_dir / "pending_burn_alert.json"
    if not pending_path.exists():
        print("no pending_burn_alert.json to acknowledge", file=sys.stderr)
        return 1
    claim_files(out_dir, "burn_alert_state.json", pending_path.name)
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
    write_private_text(state_path, json.dumps({"alerted_keys": merged}, indent=2))
    alert["delivery_state"] = "DELIVERED_ACKED"
    alert["acked_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_private_text(pending_path, json.dumps(alert, indent=2))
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
      2 = telemetry build/read/parse error (recorded to precheck_health.json; never confused with 1), or an output
          file that is a link (not recorded)
    """
    claim_files(out_dir, "burn_alert_state.json", "pending_burn_alert.json", "precheck_health.json")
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
    except LinkRefused:
        raise  # nothing was written, and nothing is written beside the link either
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
    write_private_text(pending_path, json.dumps(alert_payload, indent=2))

    # Emit the decision BEFORE the dedup write: an interruption (timeout kill, closed pipe) between the two
    # re-emits the alert on the next check (at-least-once) instead of suppressing keys that never reached the caller.
    print(alert_payload["alert_text_ko"] if out_format == "ko" else json.dumps(alert_payload, indent=2), flush=True)

    if not defer_ack:
        updated_keys = (alerted_keys + new_keys)[-2000:]
        write_private_text(state_path, json.dumps({"alerted_keys": updated_keys}, indent=2))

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
    codex_root: Optional[Path] = None,
    claude_root: Optional[Path] = None,
) -> int:
    """Calibrate weekly subscription capacity and project runway to next reset.

    Precedence per value: explicit flag > provider's own local rate-limit record (Codex `rate_limits`, Claude Code
    429 `quotaLimits`) > saved calibration file of the same provider."""
    blank = _blank_filter_reason(provider, model)
    if blank:
        print(f"tokenblame quota: {blank}", file=sys.stderr)
        return 2
    if save:
        claim_files(out_dir, "quota_calibration.json")
    cal_path = quota_file or (out_dir / "quota_calibration.json")
    stored: dict[str, Any] = {}
    try:
        if quota_file is not None or cal_path.is_file():
            stored = load_quota_file(cal_path)
    except ValueError as exc:
        print(f"tokenblame quota: {exc}", file=sys.stderr)
        return 2

    filters = stored.get("filters") if isinstance(stored.get("filters"), dict) else {}
    prov_req = provider.strip().lower() if provider and provider.strip() else None
    st_prov = str(filters.get("provider") or "").strip().lower() or None
    stored_scoped_out = False
    if stored and prov_req and st_prov and st_prov != prov_req:
        stored, filters, stored_scoped_out = {}, {}, True  # never anchor one provider's window with another's file

    eff_provider = provider if provider is not None else filters.get("provider")
    prov_l = str(eff_provider or "").strip().lower()
    src: dict[str, Any] = {"reset_anchor": None, "used_pct": None, "usd_per_pct": None}
    log_anchor: Optional[str] = None
    log_next: Optional[str] = None
    log_used: Optional[float] = None
    rl: Optional[dict[str, Any]] = None
    claude_lim: Optional[dict[str, Any]] = None
    iso_utc = lambda ep: dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).isoformat()  # noqa: E731
    try:
        ref_ep = (parse_iso_dt(as_of, default_tz=resolve_local_tz()).timestamp() if as_of
                  else dt.datetime.now(dt.timezone.utc).timestamp())
    except ValueError as exc:
        print(f"tokenblame quota: {exc}", file=sys.stderr)
        return 2
    w_live: Optional[dict[str, Any]] = None
    if prov_l == "codex":
        # Only a weekly reading observed at or before as_of whose window has not reset by as_of.
        rl = latest_codex_rate_limits(codex_root, at_or_before=ref_ep, window_minutes=CODEX_WEEK_MIN)
        w_live = codex_window(rl, at=ref_ep)
        if w_live is None:
            rl = None
    elif prov_l == "claude":
        claude_lim = latest_claude_weekly_limit(claude_root)  # refusals only
    suppressed: Optional[str] = None
    if next_reset and not reset_anchor and (w_live is not None or claude_lim is not None):
        if w_live is not None:
            prov_start, prov_reset = float(w_live["window_start_epoch"]), float(w_live["resets_at"])
        else:
            r0 = int(claude_lim["resets_at"])
            prov_start = r0 + CLAUDE_WEEK_SEC * math.floor((ref_ep - r0) / CLAUDE_WEEK_SEC)
            prov_reset = prov_start + CLAUDE_WEEK_SEC
        try:
            nr_ep: Optional[float] = parse_anchor_spec(
                next_reset, as_of=dt.datetime.fromtimestamp(prov_start, tz=dt.timezone.utc),
                default_tz=dt.timezone.utc, forward=True).timestamp()
        except ValueError:
            nr_ep = None
        if nr_ep is None or abs(nr_ep - prov_reset) > 1.0:
            suppressed = (f"--next-reset {next_reset} conflicts with the provider window reset {iso_utc(prov_reset)}; "
                          "the automatic rate-limit reading is not used")
            rl = w_live = claude_lim = None
            src["auto_reading_suppressed"] = suppressed
        else:
            # Accepted: the window ends at the provider's own reset, so observed_at <= as_of < next_reset holds.
            if iso_utc(prov_reset) != next_reset:
                src["next_reset_override"] = next_reset
            next_reset = iso_utc(prov_reset)
    if not reset_anchor and w_live is not None and rl is not None:
        log_anchor, log_next = iso_utc(w_live["window_start_epoch"]), iso_utc(w_live["resets_at"])
        log_used = float(w_live["used_percent"])
        src.update(reset_anchor="codex_rate_limits", rate_limits_observed_at=rl.get("observed_at"),
                   window_minutes=w_live["window_minutes"],
                   window_member=next((n for n in ("primary", "secondary") if rl.get(n) is w_live), None),
                   window_resets_at=w_live["resets_at_iso"])
    if not reset_anchor and claude_lim is not None:
        r_ep = int(claude_lim["resets_at"])
        start = r_ep + CLAUDE_WEEK_SEC * math.floor((ref_ep - r_ep) / CLAUDE_WEEK_SEC)
        log_anchor, log_next = iso_utc(start), iso_utc(start + CLAUDE_WEEK_SEC)
        src.update(reset_anchor="claude_429_resetsAt", logged_resets_at=claude_lim["resets_at_iso"],
                   assumption="weekly reset assumed to recur on a 7-day periodicity from the logged resetsAt; "
                              "Claude Code logs no used %, only 429 refusals")

    if reset_anchor:
        src["reset_anchor"] = "flag"
    eff_anchor = reset_anchor or log_anchor or stored.get("reset_anchor")
    if not eff_anchor:
        why = "no saved quota_calibration.json found" if not stored_scoped_out else (
            f"the saved quota_calibration.json is for provider {st_prov!r}, not {prov_req!r}")
        why_log = suppressed or f"no {prov_l or 'provider'} rate-limit record in local logs"
        print(f"tokenblame quota: --reset-anchor is required ({why}, and {why_log})", file=sys.stderr)
        return 2
    if src["reset_anchor"] is None:
        src["reset_anchor"] = "saved_file"

    eff_used_pct = used_pct
    if used_pct is not None:
        src["used_pct"] = "flag"
    elif usd_per_pct is None and log_used is not None and src["reset_anchor"] == "codex_rate_limits":
        eff_used_pct = log_used
        src["used_pct"] = "codex_rate_limits"

    eff_model = model if model is not None else filters.get("model")
    eff_plan = plan if plan is not None else stored.get("plan")
    if next_reset:
        eff_next: Optional[str] = next_reset
    elif reset_anchor is None and log_anchor:
        eff_next = log_next
    else:
        eff_next = stored.get("next_reset") if reset_anchor is None else None

    try:
        try:
            rows = _load_quota_rows(out_dir, gwl_dir, wl_root, no_refresh=no_refresh)
        except ValueError:
            if not import_ledgers:
                raise
            rows = []
        _warn_undated(out_dir)
        rows, _ = merge_session_dicts_with_ledgers(rows, import_ledgers or ())

        # The spend's end: the latest row the window spend itself counts (same provider / model / fidelity /
        # window / as_of filters and the same ISO-or-epoch time conversion as the $ numerator).
        probe = calibrate_quota(rows, reset_anchor=eff_anchor, next_reset=eff_next, as_of=as_of,
                                provider=eff_provider, model=eff_model)
        end_iso = probe.get("window_spend_end")
        data_as_of = parse_iso_dt(end_iso, default_tz=dt.timezone.utc).timestamp() if end_iso else None
        aligned_rate: Optional[float] = None
        withhold: Optional[str] = None
        if data_as_of is not None:
            src["data_as_of"] = iso_utc(data_as_of)
        auto_rate = usd_per_pct is None and (src["used_pct"] == "codex_rate_limits" or (
            eff_used_pct is None and claude_lim is not None))
        if eff_model and auto_rate:
            withhold = (f"--model {eff_model}: the provider's used % / refusal covers all models, so it cannot "
                        "calibrate model-specific $; pass --usd-per-pct to calibrate this model")
        if (src["used_pct"] == "codex_rate_limits" and usd_per_pct is None and data_as_of is not None
                and rl is not None and w_live is not None and not eff_model):
            # $/1% needs a reading taken at the spend's end (same millisecond) in the same weekly window.
            live_ep = parse_iso_dt(str(rl.get("observed_at")), default_tz=dt.timezone.utc).timestamp()
            old = latest_codex_rate_limits(codex_root, at_or_before=data_as_of, window_minutes=CODEX_WEEK_MIN)
            w_old = codex_window(old, at=data_as_of)
            if w_old is not None and w_old["resets_at"] != w_live["resets_at"]:
                w_old = None
            old_ep = (parse_iso_dt(str(old.get("observed_at")), default_tz=dt.timezone.utc).timestamp()
                      if w_old is not None and old is not None else None)
            if (old_ep is not None and round(old_ep * 1000) == round(data_as_of * 1000)
                    and float(w_old["used_percent"]) > 0.0):
                point = calibrate_quota(rows, reset_anchor=eff_anchor, used_pct=float(w_old["used_percent"]),
                                        next_reset=eff_next, as_of=iso_utc(data_as_of), provider=eff_provider,
                                        model=eff_model)
                if point["status"] == "CALIBRATED" and point.get("usd_per_1pct"):
                    aligned_rate = point["usd_per_1pct"]
                    src.update(usd_per_pct="codex_rate_limits_at_data_end", rate_used_pct=w_old["used_percent"],
                               rate_used_pct_observed_at=old.get("observed_at"))
            if aligned_rate is None:
                withhold = (f"no rate_limits reading at the spend end ({iso_utc(data_as_of)}) in this window; "
                            "$ calibration withheld (the used % reading and the stored spend are from different "
                            "moments); run `tokenblame build` to refresh the spend")
            # Provider pace between two of its own readings in this window (independent of the stored spend).
            if old_ep is not None and w_old is not None and live_ep > old_ep:
                d_pp = float(w_live["used_percent"]) - float(w_old["used_percent"])
                if d_pp > 0.0:
                    pace = d_pp / ((live_ep - old_ep) / 3600.0)
                    exh = live_ep + max(0.0, 100.0 - float(w_live["used_percent"])) / pace * 3600.0
                    src.update(pace_pp_per_hour=round(pace, 4), pace_exhaustion_at=iso_utc(exh),
                               pace_status=("EXHAUSTS_BEFORE_RESET" if exh < w_live["resets_at"]
                                            else "CLEARS_RESET"),
                               pace_between=[old.get("observed_at"), rl.get("observed_at")])

        eff_usd_per_pct = usd_per_pct
        if usd_per_pct is not None:
            src["usd_per_pct"] = "flag"
        elif aligned_rate is not None:
            eff_usd_per_pct = aligned_rate
        elif eff_used_pct is None and claude_lim is not None and claude_lim.get("first_rejected_at") \
                and not eff_model:
            r_ep = int(claude_lim["resets_at"])
            point = calibrate_quota(rows, reset_anchor=iso_utc(r_ep - CLAUDE_WEEK_SEC), next_reset=iso_utc(r_ep),
                                    used_pct=100.0, as_of=claude_lim["first_rejected_at"], provider=eff_provider,
                                    model=eff_model)
            if point["status"] == "CALIBRATED" and point.get("usd_per_1pct"):
                eff_usd_per_pct = point["usd_per_1pct"]
                src.update(usd_per_pct="claude_429_first_rejection_100pct",
                           calibration_window=[point["window_start"], point["as_of"]],
                           calibration_window_usd=point["window_api_equiv_usd"],
                           calibration_window_sessions=point["window_sessions"])
        stored_rate = stored.get("usd_per_1pct") if stored.get("usd_per_1pct") is not None \
            else stored.get("usd_per_pct")
        if (eff_usd_per_pct is None and eff_used_pct is None and withhold is None and stored_rate is not None
                and not _saved_rate_scoped(stored, eff_model)):
            # A saved rate is scoped to the model filter it was saved with; provider-wide cannot calibrate a model.
            withhold = _model_scope_reason(eff_model, filters.get("model"))
        if eff_usd_per_pct is None and eff_used_pct is None and withhold is None:
            if stored.get("usd_per_1pct") is not None:
                eff_usd_per_pct = stored["usd_per_1pct"]
                src["usd_per_pct"] = "saved_file"
            elif stored.get("usd_per_pct") is not None:
                eff_usd_per_pct = stored["usd_per_pct"]
                src["usd_per_pct"] = "saved_file"
            if src["usd_per_pct"] == "saved_file":
                src.update(_saved_rate_origin(stored))

        payload = calibrate_quota(
            rows,
            reset_anchor=eff_anchor,
            used_pct=eff_used_pct,
            usd_per_pct=eff_usd_per_pct,
            next_reset=eff_next,
            as_of=as_of,
            provider=eff_provider,
            model=eff_model,
            plan=eff_plan,
            withhold_usd=withhold if eff_usd_per_pct is None else None,
            stale_rate=src["usd_per_pct"] == "saved_file" and rate_is_stale(stored, eff_provider),
        )
    except ValueError as exc:
        print(f"tokenblame quota: {exc}", file=sys.stderr)
        return 2

    if src["used_pct"] == "flag":
        src["used_pct_basis"] = "flag"
    elif src["used_pct"] == "codex_rate_limits":
        src["used_pct_basis"] = "provider_reading"
    elif payload.get("used_pct") is not None:
        src["used_pct_basis"] = "estimate"  # local spend / $ per 1%, never a provider reading
        payload["lower_bound_note"] = ESTIMATE_NOTE
    else:
        src["used_pct_basis"] = None
    payload["anchor_source"] = src
    if rl is not None:
        payload["codex_rate_limits"] = rl
    if claude_lim is not None:
        payload["claude_rate_limit"] = claude_lim

    if save:
        save_quota_file(out_dir / "quota_calibration.json", payload)
    print(json.dumps(payload, indent=2, allow_nan=False) if as_json else format_quota_table(payload))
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
    with_commits: bool = False,
    as_json: bool = False,
) -> int:
    """Export prompt-free, path-free 4-bucket session ledger records as JSONL."""
    def writing(step: Callable[..., None], *args: Any) -> None:
        try:
            step(*args)
        except OSError as exc:
            why = "it is a symbolic link; name the file itself" if output.is_symlink() else exc
            raise ValueError(f"cannot write {output}: {why}") from exc

    undated: Counter[str] = Counter()
    try:
        clean_tag = sanitize_host_tag(host_tag)
        if output is not None:
            writing(claim_files, output.parent, output.name)
        if no_refresh:
            rows: list = _load_quota_rows(out_dir, gwl_dir, wl_root, no_refresh=True)
            missing = _checked(_UNDATED + " and changed log formats", lambda: undated_records(out_dir))  # they are not among the rows
            built: dict[str, Any] = {"totals": {}}
            if missing is not None:
                undated.update({"left out": missing.get("records", 0), "tokens left out": missing.get("tokens", 0)})
                stored = {"totals": {"format_warnings": _checked("for changed log formats", lambda: stored_format_warnings(out_dir))}}
                if _checked("for changed log formats", lambda: read_problems(stored)) is not None:  # damaged ones fail here
                    built = stored
        elif with_commits:  # only a build links sessions to commits
            with _no_cycle_collection():
                built, rows = _build_once(gwl_dir, wl_root, out_dir, None, DEFAULT_WORKSPACE_DIR, False, None, "auto", False)
        else:
            ensure_private_dir(out_dir)
            rows, stats = _despite_damage(out_dir, lambda: harvest_all(cache_db=harvest_cache_path(out_dir)))
            built = {"harvest_stats": stats, "totals": {"format_warnings": format_warnings(rows)}}
        records = export_ledger_records(rows, host_tag=clean_tag, since=since, with_commits=with_commits,
                                        salt=export_salt(out_dir), undated=undated)
        built.pop("undated", None)  # said below, for the ledger
        for line in read_problems(built):  # not into the output, which may be the ledger itself
            print(line, file=sys.stderr)
        if undated["kept"]:
            print(f"WARNING {undated['sessions']} of {len(records)} sessions hold a record without a readable time "
                  f"(records: {undated['kept']:,}); in the ledger it has the date 1970-01-01 ({undated['tokens kept']:,} tokens)", file=sys.stderr)
        if undated["left out"]:
            print(f"WARNING records without a readable time: {undated['left out']:,} left out, because --since and --no-refresh "
                  f"go by the day. The sum of this ledger lacks their {undated['tokens left out']:,} tokens", file=sys.stderr)
        if output is not None:
            writing(write_ledger_jsonl, output, records)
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
                }, indent=2, allow_nan=False))
            else:
                for rec in records:
                    print(json.dumps(rec, separators=(",", ":"), allow_nan=False))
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
    days: Optional[int] = None,
    min_turns: int = 2,
    seed_tokens: Optional[int] = None,
    no_refresh: bool = False,
    as_json: bool = False,
    import_ledgers: Optional[list[Path]] = None,
) -> int:
    """Evaluate context-bloat tax and optimal new-chat break-even rotation thresholds."""
    try:
        if days is not None and days < 1:
            raise ValueError("--days must be >= 1")
        try:
            rows = _load_quota_rows(out_dir, gwl_dir, wl_root, no_refresh=no_refresh)
        except ValueError:
            if not import_ledgers:
                raise
            rows = []
        _warn_undated(out_dir)
        rows, _ = merge_session_dicts_with_ledgers(rows, import_ledgers or ())
        if days is not None:
            today = dt.datetime.now(resolve_local_tz()).date()
            cutoff_day = dt.date.fromordinal(max(1, today.toordinal() - days + 1)).isoformat()
            rows = [r for r in rows if (r.get("day") or "") >= cutoff_day]
        report = analyze_bloat(rows, top=top, min_turns=min_turns, seed_tokens=seed_tokens)
    except ValueError as exc:
        print(f"tokenblame bloat: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False) if as_json else format_bloat_table(report))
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


def _report_rows(args):
    if args.input is not None:
        if args.input == "-":
            data = json.load(sys.stdin)
        else:
            data = json.loads(Path(args.input).read_text(encoding="utf-8"))
        if isinstance(data, list) and args.cmd == "prescribe":
            data = {"sessions": data}
        sessions = data["sessions"]
        commits = data["commits"] if args.cmd == "roi" else []
    else:
        db = args.store or args.out_dir / "observatory.sqlite"
        refuse_side_links(db)
        with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            if "session_json" not in [r[1] for r in conn.execute("PRAGMA table_info(sessions_fact)")] and conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'sessions_fact'").fetchone():
                print(f"{args.cmd}: this store was written by an older version; run `tokenblame build` first",
                      file=sys.stderr)
                return [], []
            sessions = [json.loads(r[0]) for r in conn.execute("SELECT session_json FROM sessions_fact")]
            commits = ([dict(r) for r in conn.execute("SELECT * FROM commits_fact ORDER BY rowid")]
                       if args.cmd == "roi" else [])
    for rows in (sessions, commits):
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("expected arrays of objects")
    return sessions, commits


def _report_command(args) -> int:
    try:
        sessions, commits = _report_rows(args)
        if args.cmd == "prescribe":
            report = prescribe.build_prescriptions(sessions, seed_threshold=args.seed_threshold,
                                                    baseline=args.baseline, shareable=args.shareable)
            render = prescribe.format_prescriptions
        else:
            report = pr_roi.compute_surviving_roi(sessions, commits, stratum=args.stratum,
                                                  include_heuristics=args.include_heuristics)
            render = pr_roi.format_roi_table
        print(json.dumps(report, allow_nan=False) if args.as_json else render(report))
        return 0
    except LinkRefused:
        raise
    except (OSError, sqlite3.Error, KeyError, ValueError, TypeError, AttributeError,
            ArithmeticError, RecursionError):
        print(f"{args.cmd}: invalid input or unreadable store", file=sys.stderr)
        return 2


def main(argv=None) -> int:
    """Run one command. Names and texts from logs are printed in many places, so what is printed is filtered here."""
    with contextlib.redirect_stdout(PrintableStream(sys.stdout)), \
            contextlib.redirect_stderr(PrintableStream(sys.stderr)):
        try:
            return _main(argv)
        except LinkRefused as exc:
            print(f"tokenblame: {exc}", file=sys.stderr)
            return 2


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tokenblame")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    sub = parser.add_subparsers(dest="cmd", required=False)
    guard_route.add_commands(sub)
    for name, help_text in (("prescribe", "rank potential token savings"),
                            ("roi", "show spend per merged commit and surviving lines")):
        report = sub.add_parser(name, help=help_text)
        source = report.add_mutually_exclusive_group()
        source.add_argument("--input", help="JSON snapshot file or - for stdin")
        source.add_argument("--store", type=Path, help="existing observatory.sqlite")
        source.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
        report.add_argument("--json", action="store_true", dest="as_json")
        if name == "prescribe":
            report.add_argument("--seed-threshold", type=int, default=35_000)
            report.add_argument("--baseline", type=int, default=10_000)
            report.add_argument("--shareable", action="store_true")
        else:
            report.add_argument("--stratum", choices=("all", *pr_roi.REPO_TYPES), default="software")
            report.add_argument("--include-heuristics", action="store_true")
        report.set_defaults(action=_report_command)

    b = sub.add_parser("build", help="Harvest local agent logs, join Git survival, and build offline HTML dashboard")
    b.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    b.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    b.add_argument("--wb-root", type=Path, default=None, help=argparse.SUPPRESS)
    b.add_argument("--workspace-dir", type=Path, default=DEFAULT_WORKSPACE_DIR, help=argparse.SUPPRESS)
    b.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for SQLite store and HTML dashboard")
    b.add_argument("--shareable", action="store_true", help="Also emit privacy-redacted shareable-observatory.html & shareable-ir.json")
    b.add_argument("--review-metadata", type=Path, metavar="JSON",
                   help='Local array of {"oid": full SHA, "pr" or "item": id, "rounds_to_merge": final count}')
    b.add_argument("--view", choices=("auto", "public", "workbench"), default="auto", help="Dashboard layout profile (default: auto)")
    b.add_argument("--scan-root", type=Path, action="append", dest="scan_roots", default=None, help="Additional parent directory to scan for Git repos")
    b.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    b.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON build summary")
    b.add_argument("--pricing-file", type=Path, default=None, metavar="JSON",
                   help='Per-model USD/1M rates for this build: {"models": {"<id>": {"input", "cache_write", '
                        '"cache_read", "output"}}}; overrides or adds to the built-in card (no default file)')
    b.add_argument("--full", action="store_true",
                   help="Read every transcript and ask Git everything again (archived sessions are kept)")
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
    b.add_argument("--legacy-receipt-fallback", action="store_true",
                   help="Opt-in: keep pre-cutover stdout-proven hook receipts as EXACT_HOOK_OID (separate count)")
    b.add_argument("--legacy-cutover", type=str, default=None, metavar="ISO",
                   help="Hook cutover time (ISO-8601 with offset, or UTC epoch); required with --legacy-receipt-fallback")

    av3 = sub.add_parser("attribution-v3",
                         help="Read-only writer-v3 EXACT attribution run into a scratch --out-dir (U4 evaluation entry)")
    av3.add_argument("--out-dir", type=Path, required=True, help="Scratch output directory (never the default data dir)")
    av3.add_argument("--provenance-file", type=Path, default=None, help="Hook ledger to read (read-only) as hints")
    av3.add_argument("--scan-root", type=Path, action="append", dest="scan_roots", default=None)
    av3.add_argument("--legacy-receipt-fallback", action="store_true")
    av3.add_argument("--legacy-cutover", type=str, default=None, metavar="ISO")
    av3.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")
    av3.add_argument("--json", action="store_true", dest="as_json")

    obs = sub.add_parser("observations", help="Read JSON turn traces, first test, net lines, rounds and model pairs")
    obs.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Existing observatory data directory")
    obs.add_argument("--shareable", action="store_true", help="Recompute sequence digests from coarse categories")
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
    ini.add_argument("--codex", action="store_true", help="Target Codex")
    ini.add_argument("--antigravity", action="store_true", help="Target Antigravity")
    ini.add_argument("--all", action="store_true", help="Target all four providers")
    ini.add_argument("--guard", action="store_true", help="Also check for warnings at session end")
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
    q.add_argument("--claude-root", type=Path, default=None, help=argparse.SUPPRESS)
    q.add_argument("--codex-root", type=Path, default=None, help=argparse.SUPPRESS)

    el = sub.add_parser("export-ledger", help="Export prompt-free, path-free 4-bucket session ledger as JSONL")
    el.add_argument("--output", type=Path, default=None, help="Output JSONL file path (default: stdout)")
    el.add_argument("--host-tag", type=str, default=None, help="Optional safe label for this host (no filesystem paths)")
    el.add_argument("--since", type=str, default=None, help="Filter sessions since N days (e.g. '7' or '7d') or ISO-8601 timestamp")
    el.add_argument("--with-commits", action="store_true",
                    help="Also write the full hashes of the linked commits (a public repository can be found by them)")
    el.add_argument("--no-refresh", action="store_true", help="Read existing store instead of re-harvesting logs")
    el.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary (or JSON object when stdout)")
    el.add_argument("--gwl-dir", type=Path, default=DEFAULT_GWL_CURRENT, help=argparse.SUPPRESS)
    el.add_argument("--wl-root", type=Path, default=DEFAULT_WL_ROOT, help=argparse.SUPPRESS)
    el.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Observatory data directory")
    el.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    it = sub.add_parser("items", help="Per-work-item tokens and API-equivalent USD, split at worker dispatch preambles")
    it.add_argument("--days", type=int, default=7, help="Local calendar days ending on --as-of (default: 7)")
    it.add_argument("--as-of", type=str, default=None, help="Reference ISO-8601 timestamp (default: now)")
    it.add_argument("--items-json", type=Path, default=None, metavar="JSON",
                    help="Saved item-list JSON (items with number, title and dispatch links)")
    it.add_argument("--items-command", action="append", dest="items_commands", default=None, metavar="CMD",
                    help="Read-only command printing item-list JSON, paged with --cursor (repeatable; "
                         "default: TOKENBLAME_ITEMS_COMMAND)")
    it.add_argument("--dispatch-parent-command", type=str, default=None, metavar="CMD",
                    help="Read-only command ({dispatch} placeholder) whose JSON names followUpOf / retryOfDispatchId "
                         "/ creatorDispatchId (default: TOKENBLAME_DISPATCH_PARENT_COMMAND)")
    it.add_argument("--top", type=int, default=25, help="Items to print in the table (default: 25)")
    it.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    it.add_argument("--claude-root", type=Path, default=None, help=argparse.SUPPRESS)
    it.add_argument("--codex-root", type=Path, default=None, help=argparse.SUPPRESS)
    it.add_argument("--no-chain", action="store_true", help="Do not resolve unlinked dispatches through their parents")
    it.add_argument("--tz", type=str, default=None, help="IANA timezone override (default: OS local timezone)")

    bl = sub.add_parser("bloat", help="Compute context-bloat tax and optimal new-chat break-even turn per session")
    bl.add_argument("--top", type=int, default=10, help="Show top N bloated sessions (default: 10)")
    bl.add_argument("--days", type=int, help="Include the last N local calendar days including today (default: all)")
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

    if hasattr(args, "action"):
        return args.action(args)
    if args.cmd != "record-hook":  # a hook must never fail, and has no use for local days
        try:
            resolve_local_tz()
        except Exception as exc:
            print(f"invalid TOKENBLAME_TZ value {os.environ.get('TOKENBLAME_TZ')!r}: {exc}", file=sys.stderr)
            return 2
    if args.cmd is None:
        built = build_command()
        summary_command(DEFAULT_OUT_DIR, DEFAULT_GWL_CURRENT, DEFAULT_WL_ROOT, days=7, first_screen=True)
        for line in read_problems(built):
            print(line)
        return 0
    if args.cmd == "observations":
        data = query_observations(args.out_dir / "observatory.sqlite", args.shareable)
        if data is None:
            print("tokenblame: no readable session and commit facts", file=sys.stderr)
            return 2
        print(json.dumps(data))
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
                full=args.full,
                pricing_file=args.pricing_file,
                quota_file=args.quota_file,
                quota_opts=q_opts if any(v is not None for v in q_opts.values()) else None,
                import_ledgers=args.import_ledgers,
                review_metadata=args.review_metadata,
                legacy_receipt_fallback=args.legacy_receipt_fallback,
                legacy_cutover_epoch=parse_cutover(args.legacy_cutover),
            )
        except ValueError as exc:
            if (args.review_metadata is None and args.pricing_file is None and args.quota_file is None and args.reset_anchor is None
                    and args.used_pct is None and args.usd_per_pct is None and not args.import_ledgers
                    and not args.legacy_receipt_fallback and args.legacy_cutover is None):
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
            print(f"- {author_filter_line(t)}")
            for line in read_problems(res):
                print(f"- {line}")
            est_v = t.get("api_equiv_cost_usd")
            est_s = f"${est_v:,.2f}" if est_v is not None else "UNMEASURED"
            print(f"- Tokens: Out {mb['generated_output']:,} | Fresh {mb['fresh_input']:,} | CacheRead {mb['cached_read']:,} | Est. {est_s}")
            if unsplit_text(mb):
                print(f"- {unsplit_text(mb)}")
            if t.get("claude_background"):
                print(f"- {background_text(t['claude_background'])}")
            for u in t.get("unrecorded_buckets") or []:
                print(f"- {unrecorded_text(u)}")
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
    if args.cmd == "attribution-v3":
        try:
            res = attribution_v3_command(args.out_dir, provenance_file=args.provenance_file,
                                         legacy_receipt_fallback=args.legacy_receipt_fallback,
                                         legacy_cutover_epoch=parse_cutover(args.legacy_cutover),
                                         extra_scan_roots=args.scan_roots)
        except ValueError as exc:
            print(f"tokenblame: {exc}", file=sys.stderr)
            return 2
        if args.as_json:
            print(json.dumps(res, indent=2, sort_keys=True, default=str))
        else:
            sc = res["commit_stage_counts"]
            tad = res["transcript_attribution_diagnostics"]
            print(f"# attribution-v3: {res['sessions']:,} sessions · {res['commits']:,} commits · "
                  f"EXACT {sc['EXACT']:,} · LEGACY_HOOK_EXACT {sc['LEGACY_HOOK_EXACT']:,}")
            print(f"- evidence {tad['evidence_total']:,} ({tad['evidence_by_status']}) · "
                  f"conservation ok={tad['conservation']['ok']}")
            print(f"- {res['exact_path']}\n- {res['diagnostics_path']}")
        return 0
    if args.cmd == "summary":
        summary_command(args.out_dir, args.gwl_dir, args.wl_root, args.days, args.lane, args.model, args.as_json)
        _warn_undated(args.out_dir)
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
        if os.name == "nt":
            print("tokenblame init does not run on Windows itself: use the container described in docs/advanced.md, "
                  "section \"Windows (Docker)\", which needs no hooks.", file=sys.stderr)
            return 2
        selected = [name for name, enabled in (("claude", args.claude), ("gemini_cli", args.gemini),
                                                ("codex", args.codex), ("antigravity", args.antigravity))
                    if enabled or args.all]
        res = init_hooks(
            home_dir=args.home_dir,
            providers=tuple(selected) if selected else ("auto",),
            include_guard=args.guard,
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
            for w in rep.get("warnings") or []:
                print(f"!! {w}")
            af = rep.get("author_filter") or {}
            print(f"- Author filter: {af.get('status')} (source={af.get('source')}, "
                  f"allow_patterns={af.get('allow_patterns')})")
            print(f"- Python: {rep['python_version']} | git: {'ok' if rep['git_available'] else 'MISSING'} | TZ: {rep['timezone']}")
            detected = ", ".join(k for k, v in rep["agents_detected"].items() if v) or "none"
            print(f"- Agent log roots detected (looks only for Claude Code, Codex CLI, Gemini CLI and Antigravity): {detected}")
            hooks_s = ", ".join(f"{k}={v}" for k, v in rep["hooks_status"].items())
            print(f"- Optional provenance hooks (Writer v3 discovery hints): {hooks_s}")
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
            codex_root=args.codex_root,
            claude_root=args.claude_root,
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
            with_commits=args.with_commits,
            as_json=args.as_json,
        )
    if args.cmd == "items":
        from tokenblame.items import items_command

        return items_command(
            days=args.days,
            as_of=args.as_of,
            items_json=args.items_json,
            items_commands=args.items_commands,
            dispatch_parent_command=args.dispatch_parent_command,
            claude_root=args.claude_root,
            codex_root=args.codex_root,
            top=args.top,
            as_json=args.as_json,
            resolve_chain=not args.no_chain,
        )
    if args.cmd == "bloat":
        return bloat_command(
            args.out_dir,
            args.gwl_dir,
            args.wl_root,
            top=args.top,
            days=args.days,
            min_turns=args.min_turns,
            seed_tokens=args.seed_tokens,
            no_refresh=args.no_refresh,
            as_json=args.as_json,
            import_ledgers=args.import_ledgers,
        )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
