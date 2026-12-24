"""Blind-spot and non-token columns (additive, read-only).

Every function takes SessionRecord.to_dict() rows (or commit dicts / an optional handoff board) and returns a
dict whose missing inputs are named, never filled by a proxy. Inputs that only some users have (control-plane
paths, a handoff board) are opt-in settings; unset, the column says which setting is missing.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import statistics
from pathlib import Path
from typing import Any, Iterable, Optional

from tokenblame.config import control_plane_paths, matches_path_pattern
from tokenblame.schema import WRITE_1H_MULTIPLIER, resolve_model_pricing

TTL_FLAG_SHARE = 0.10
# Anthropic list multipliers on base input: 5-minute cache write 1.25x, 1-hour cache write 2.0x.
CONTROL_PLANE_RED = 0.15
FLAGSHIP_WARN = 0.25


def _measured(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows or [] if r.get("status") == "MEASURED" and r.get("bucket_fidelity") == "4_bucket"]


def _fx(row: dict[str, Any]) -> dict[str, Any]:
    return row.get("forensics") or {}


def _write_5m_multiplier(model: str) -> Optional[tuple[float, float]]:
    """(cache_write / uncached_input, uncached_input USD per 1M) from the rate card; None when unpriced."""
    rates, _src = resolve_model_pricing(model or "")
    if not rates or not rates[0]:
        return None
    return rates[1] / rates[0], rates[0]


# ---------------------------------------------------------------- TTL cliff
def ttl_cliff(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    measured = _measured(rows)
    cw_total = spike = spike_mid = cw5 = cw1h = 0
    gaps = gaps_mid = gaps_long = 0
    with_data = 0
    candidates = []
    for r in measured:
        t = _fx(r).get("ttl")
        if not isinstance(t, dict):
            continue
        with_data += 1
        cw_total += int(t.get("cache_write_total") or 0)
        spike += int(t.get("spike_cache_write_after_gap") or 0)
        spike_mid += int(t.get("spike_cache_write_300_3600s") or 0)
        cw5 += int(t.get("cache_write_5m") or 0)
        cw1h += int(t.get("cache_write_1h") or 0)
        gaps += int(t.get("gaps_gt_300s") or 0)
        gaps_mid += int(t.get("gaps_300_3600s") or 0)
        gaps_long += int(t.get("gaps_gt_3600s") or 0)
        w5 = int(t.get("cache_write_5m") or 0)
        mult = _write_5m_multiplier(str(r.get("model") or ""))
        if w5 <= 0 or mult is None:
            continue
        m5, r_in = mult
        rewrite = min(int(t.get("spike_cache_write_300_3600s") or 0), w5)
        cost5 = m5 * w5                                   # observed 5m writes, re-writes after cliffs included
        cost1h = WRITE_1H_MULTIPLIER * (w5 - rewrite)     # the same prefix written once at 2.0x, no 5m re-write
        if cost1h < cost5:
            candidates.append({"session_id": r.get("session_id"), "model": r.get("model"),
                               "repo": r.get("repo_name"), "cache_write_5m": w5, "rewrite_after_5m_cliff": rewrite,
                               "cost_5m_input_equiv": cost5, "cost_1h_input_equiv": cost1h,
                               "saving_usd": (cost5 - cost1h) * r_in / 1e6})
    candidates.sort(key=lambda c: c["saving_usd"], reverse=True)
    share = spike / cw_total if cw_total > 0 else None
    out = {
        "ttl_cliff_cache_write_share": share,
        "flag_above_10pct": share is not None and share > TTL_FLAG_SHARE,
        "definition": "cache_write on the first request after an inter-turn gap > 300 s / all cache_write",
        "cache_write_total": cw_total, "spike_cache_write_after_gap": spike,
        "spike_cache_write_300_3600s": spike_mid, "cache_write_5m": cw5, "cache_write_1h": cw1h,
        "share_of_writes_already_1h": cw1h / (cw5 + cw1h) if (cw5 + cw1h) > 0 else None,
        "gaps_gt_300s": gaps, "gaps_300_3600s": gaps_mid, "gaps_gt_3600s": gaps_long,
        "sessions_with_ttl_data": with_data, "sessions_without_ttl_data": len(measured) - with_data,
        "multipliers": {"write_1h": WRITE_1H_MULTIPLIER,
                        "source": "write_5m = cache_write / uncached_input per model from the rate card; "
                                  "write_1h = 2.0x base input (list multiplier for a 1-hour cache write)"},
        "one_hour_ttl_pays_off_count": len(candidates),
        "one_hour_ttl_pays_off": candidates[:20],
    }
    if share is None:
        out["missing_denominator"] = "forensics.ttl with cache_write > 0 (Claude cache_creation per request)"
    return out


# ---------------------------------------------------------------- thinking + output per diff byte
def claude_reasoning(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    claude = [r for r in _measured(rows) if r.get("provider") == "claude"]
    agg = {"blocks": 0, "token_count_requests": 0, "char_fallback_requests": 0, "char_fallback_chars": 0,
           "char_fallback_est_tokens": 0}
    without = 0
    for r in claude:
        th = _fx(r).get("thinking")
        if not isinstance(th, dict):
            without += 1
            continue
        for k in agg:
            agg[k] += int(th.get(k) or 0)
    reas = sum(int((r.get("buckets") or {}).get("reasoning_output") or 0) for r in claude)
    gen = sum(int((r.get("buckets") or {}).get("generated_output") or 0) for r in claude)
    return {"reasoning_output": reas, "generated_output": gen, "reasoning_share": reas / gen if gen else None,
            "sessions": len(claude), "sessions_without_thinking_forensics": without, **agg,
            "fallback_flag": ("CHAR_FALLBACK: %d requests had thinking text but no thinking_tokens; ~chars/4 = %d "
                              "tokens moved from visible to reasoning (generated_output unchanged)"
                              % (agg["char_fallback_requests"], agg["char_fallback_est_tokens"]))
            if agg["char_fallback_requests"] else None}


def output_tok_per_diff_byte(rows: Iterable[dict[str, Any]], diff_bytes: dict[str, int]) -> dict[str, Any]:
    num = 0
    used: dict[str, int] = {}
    missing: set = set()
    sessions = 0
    for r in _measured(rows):
        oids = list(r.get("linked_oids") or [])
        if not oids:
            continue
        have = [o for o in oids if diff_bytes.get(o) is not None]
        missing.update(o for o in oids if diff_bytes.get(o) is None)
        if not have:
            continue
        sessions += 1
        num += int((r.get("buckets") or {}).get("generated_output") or 0)
        for o in have:
            used[o] = int(diff_bytes[o])
    den = sum(used.values())
    out = {"output_tok_per_diff_byte": num / den if den > 0 else None, "generated_output": num, "diff_bytes": den,
           "sessions": sessions, "commits": len(used), "linked_commits_without_diff_bytes": len(missing),
           "note": "linked_oids include TIME_WINDOW_HEURISTIC links; diff bytes = `git log -p` patch bytes per commit"}
    if den == 0:
        out["missing_denominator"] = "commits_fact.diff_bytes for the window's linked commits"
    return out


# ---------------------------------------------------------------- control plane + compaction
def control_plane_cost_share(rows: Iterable[dict[str, Any]], patterns: Optional[list[str]] = None) -> dict[str, Any]:
    """API-equivalent USD of sessions under TOKENBLAME_CONTROL_PLANE_PATHS / all priced sessions."""
    pats = control_plane_paths() if patterns is None else list(patterns)
    base = {"control_plane_cost_share": None, "red_flag_above_15pct": False,
            "definition": "API-equivalent USD of sessions under TOKENBLAME_CONTROL_PLANE_PATHS / all priced sessions"}
    if not pats:
        return dict(base, missing_denominator="TOKENBLAME_CONTROL_PLANE_PATHS is not set")
    fleet = plane = 0.0
    unpriced = plane_unpriced = fleet_priced = plane_priced = 0
    for r in _measured(rows):
        is_plane = (matches_path_pattern(r.get("canonical_repo_root"), pats)
                    or matches_path_pattern(r.get("cwd"), pats))
        c = r.get("api_equiv_cost_usd")
        if c is None:
            unpriced += 1
            plane_unpriced += is_plane
            continue
        fleet += float(c)
        fleet_priced += 1
        if is_plane:
            plane += float(c)
            plane_priced += 1
    share = plane / fleet if fleet > 0 else None
    # Honest null: a USD sum with no priced session behind it is unmeasured, not $0.00.
    out = dict(base, control_plane_cost_share=share,
               red_flag_above_15pct=share is not None and share > CONTROL_PLANE_RED,
               control_plane_usd=round(plane, 2) if plane_priced else None,
               fleet_usd=round(fleet, 2) if fleet_priced else None, unpriced_rows=unpriced,
               control_plane_unpriced_rows=plane_unpriced)
    if share is None:
        out["missing_denominator"] = "priced sessions in the window"
    return out


def compaction(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    agg = {"boundaries": 0, "reads_before": 0, "reads_after": 0, "read_spike": 0}
    sessions = 0
    for r in _measured(rows):
        cp = _fx(r).get("compactions")
        if not isinstance(cp, dict) or not cp.get("boundaries"):
            continue
        sessions += 1
        for k in agg:
            agg[k] += int(cp.get(k) or 0)
    return {**agg, "sessions_with_compaction": sessions,
            "read_spike_per_boundary": agg["read_spike"] / agg["boundaries"] if agg["boundaries"] else None,
            "window": "10 requests before vs 10 after each compact_boundary (Claude only)"}


# ---------------------------------------------------------------- rounds to merge
_ITEM_RE = (re.compile(r"\bitem[ -]?(\d{2,4})\b", re.I), re.compile(r"\b(\d{2,4})[ -]R\d+\b"))
_ROUND_RE = re.compile(r"\bR(\d{1,2})\b")
_FIX_RE = re.compile(r"\b(fix|repair|review|address|close)\b", re.I)


def rounds_to_merge(commits: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Legacy subject-label diagnostic only. Never populate a fact or CLI measurement from this."""
    items: dict[str, dict[str, Any]] = {}
    for c in commits or []:
        subj = str(c.get("subject") or "")
        m = _ITEM_RE[0].search(subj) or _ITEM_RE[1].search(subj)
        if not m:
            continue
        repo = (c.get("repos") or ["?"])[0]
        key = f"{repo}:{m.group(1)}"
        rec = items.setdefault(key, {"item": key, "commits": 0, "round_labels": set(), "unlabelled_fixes": 0,
                                     "last_epoch": 0.0})
        rec["commits"] += 1
        rec["last_epoch"] = max(rec["last_epoch"], float(c.get("epoch_sec") or 0.0))
        labels = _ROUND_RE.findall(subj)
        if labels:
            rec["round_labels"].update(labels)
        elif _FIX_RE.search(subj):
            rec["unlabelled_fixes"] += 1
    out_items = []
    for rec in items.values():
        rounds = len(rec["round_labels"]) + rec["unlabelled_fixes"]
        out_items.append({"item": rec["item"], "commits": rec["commits"], "rounds": rounds,
                          "loop_3_7": 3 <= rounds <= 7, "loop_over_7": rounds > 7, "last_epoch": rec["last_epoch"]})
    out_items.sort(key=lambda x: (x["rounds"], x["commits"]), reverse=True)
    rounds_list = [i["rounds"] for i in out_items]
    return {"items_found": len(out_items), "loop_items": sum(i["loop_3_7"] for i in out_items),
            "over_7_items": sum(i["loop_over_7"] for i in out_items),
            "median_rounds": statistics.median(rounds_list) if rounds_list else None,
            "items": out_items[:25],
            "definition": "per repo + item id ('item N' or 'N R#' in the subject): distinct R# labels + unlabelled "
                          "fix/repair/review/address/close commits",
            "missing_sources": [
                "task-tracker review rounds: no tracker source is read",
                "PR review threads: no forge/API source; '#N' subject refs are ignored"]}


# ---------------------------------------------------------------- flagship tier-2 share
def _is_flagship(model: str) -> bool:
    toks = set(re.split(r"[-_./\s]+", (model or "").lower()))
    return bool(toks & {"opus", "astra", "pro"})


def flagship_tier2_share(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    fleet = flag = 0.0
    unpriced_flag = unpriced = fleet_priced = 0
    by_model: dict[str, float] = {}
    for r in _measured(rows):
        fm = _is_flagship(str(r.get("model") or ""))
        c = r.get("api_equiv_cost_usd")
        if c is None:
            unpriced += 1
            unpriced_flag += fm
            continue
        fleet += float(c)
        fleet_priced += 1
        if fm:
            flag += float(c)
            by_model[str(r.get("model"))] = by_model.get(str(r.get("model")), 0.0) + float(c)
    share = flag / fleet if fleet > 0 else None
    # Honest null: a USD sum with no priced session behind it is unmeasured, not $0.00.
    out = {"flagship_tier2_share": share, "warn_above_25pct": share is not None and share > FLAGSHIP_WARN,
           "flagship_usd": round(flag, 2) if by_model else None,
           "fleet_usd": round(fleet, 2) if fleet_priced else None, "unpriced_rows": unpriced,
           "unpriced_flagship_rows": unpriced_flag,
           "by_model_usd": {k: round(v, 2) for k, v in sorted(by_model.items(), key=lambda kv: -kv[1])},
           "definition": "(Opus + Astra + Pro model tokens) API-equivalent USD / all priced USD"}
    if unpriced_flag:
        out["missing_denominator"] = "%d flagship rows are unpriced (no rate card entry), excluded" % unpriced_flag
    return out


# ---------------------------------------------------------------- gate dwell
def _ts(v: Any) -> Optional[float]:
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.timestamp() if d.tzinfo else None


def _read_jsonl(p: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and e.get("id"):
                    out.append(e)
    except OSError:
        pass
    return out


def gate_dwell_share(wb_root: Optional[Path], since_epoch: Optional[float] = None) -> dict[str, Any]:
    """Handoff 'blocked' intervals (blocked -> next claim/status/open/done/cancel) over open -> done/cancel time,
    read from the optional TOKENBLAME_WB_ROOT board (`board/handoff/*.jsonl`, `board/decisions/*.jsonl`)."""
    hdir = (wb_root / "board" / "handoff") if wb_root else None
    if not hdir or not hdir.is_dir():
        return {"gate_dwell_share": None,
                "missing_denominator": "handoff board not readable (TOKENBLAME_WB_ROOT unset or without board/handoff)"}
    events: dict[tuple[str, str], list[tuple[float, str]]] = {}
    for p in sorted(hdir.glob("*.jsonl")):
        for e in _read_jsonl(p):
            at = _ts(e.get("at"))
            if at is not None:
                events.setdefault((p.stem, str(e["id"])), []).append((at, str(e.get("event") or "")))
    dwell = total = 0.0
    resolved = open_items = blocked_items = 0
    for evs in events.values():
        evs.sort()
        term = [at for at, k in evs if k in ("done", "cancel")]
        if not term:
            open_items += 1
            continue
        start, end = evs[0][0], term[-1]
        if since_epoch is not None and end < since_epoch:
            continue
        resolved += 1
        total += max(0.0, end - start)
        blocked_at = None
        item_dwell = 0.0
        for at, k in evs:
            if k == "blocked" and blocked_at is None:
                blocked_at = at
            elif blocked_at is not None and k in ("claim", "status", "open", "done", "cancel"):
                item_dwell += max(0.0, at - blocked_at)
                blocked_at = None
        blocked_items += item_dwell > 0
        dwell += item_dwell
    waits = []
    ddir = wb_root / "board" / "decisions"
    if ddir.is_dir():
        props: dict[str, float] = {}
        for p in sorted(ddir.glob("*.jsonl")):
            for e in _read_jsonl(p):
                at = _ts(e.get("at"))
                if at is None:
                    continue
                key = f"{p.stem}:{e['id']}"
                if e.get("event") == "propose":
                    props[key] = at
                elif e.get("event") == "decide" and key in props and (since_epoch is None or at >= since_epoch):
                    waits.append((at - props.pop(key)) / 3600.0)
    out = {"gate_dwell_share": dwell / total if total > 0 else None, "blocked_hours": round(dwell / 3600, 2),
           "item_hours": round(total / 3600, 2), "resolved_items": resolved, "items_with_blocked_dwell": blocked_items,
           "open_items_excluded": open_items,
           "decision_waits": {"n": len(waits), "median_wait_h": statistics.median(waits) if waits else None},
           "definition": "handoff 'blocked' -> next claim/status/open/done/cancel, over first event -> done/cancel; "
                         "active worker time is not recorded separately, so the denominator is the item's wall time"}
    if total == 0:
        out["missing_denominator"] = "resolved handoff items with timestamps"
    return out


def columns_headline(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The three gate metrics for `build` output (all-time); `summary` carries the full, window-scoped columns."""
    t, c, p = ttl_cliff(rows), claude_reasoning(rows), control_plane_cost_share(rows)
    return {"ttl_cliff_cache_write_share": t["ttl_cliff_cache_write_share"],
            "ttl_flag_above_10pct": t["flag_above_10pct"],
            "claude_reasoning_output": c["reasoning_output"],
            "claude_char_fallback_requests": c["char_fallback_requests"],
            "control_plane_cost_share": p["control_plane_cost_share"],
            "control_plane_red_flag_above_15pct": p["red_flag_above_15pct"],
            "scope": "all-time, every measured 4-bucket session in the IR"}


def column_report(rows: list[dict[str, Any]], diff_bytes: dict[str, int], commits: list[dict[str, Any]],
                  wb_root: Optional[Path], since_epoch: Optional[float] = None) -> dict[str, Any]:
    linked = {oid for row in _measured(rows) for oid in row.get("linked_oids") or []}
    counts = [c["rounds_to_merge"] for c in commits if c.get("oid") in linked
              and type(c.get("rounds_to_merge")) is int and c["rounds_to_merge"] >= 0]
    return {
        "ttl_cliff": ttl_cliff(rows),
        "claude_reasoning": claude_reasoning(rows),
        "output_per_diff_byte": output_tok_per_diff_byte(rows, diff_bytes),
        "control_plane": control_plane_cost_share(rows),
        "compaction": compaction(rows),
        "rounds_to_merge": {"linked_commits": len(linked), "measured": len(counts),
                            "median_rounds": statistics.median(counts) if counts else None,
                            "missing": len(linked) - len(counts)},
        "flagship_tier2": flagship_tier2_share(rows),
        "gate_dwell": gate_dwell_share(wb_root, since_epoch),
    }
