"""Two-tier telemetry (additive; reads SessionRecord.to_dict() rows, never mutates them).

Tier-1 Prefix Health: cold-prefix cache hit rate = cached_read / (cached_read + fresh_input) on turns 1-2 of
each model-day segment (forensics.early_turns) and over whole short sessions (request_count <=
SHORT_SESSION_MAX_TURNS), per model. Sessions without early-turn data (parsed before v2.3) are counted as
missing, never as 0%.

Tier-2 Loop Inflation: cached_read per VERIFIED_OUTCOME session, and the RETRY_LOOP flag: max same-tool
consecutive-turn streak T > 19 or max same-tool repeat count x > 30 in one session. `live_24h_flagged` counts
flagged sessions whose latest step is within 24h of `now_epoch`. Thresholds are unvalidated defaults.
"""
from __future__ import annotations

import re
import time
from typing import Any, Iterable, Optional

SHORT_SESSION_MAX_TURNS = 5
RETRY_LOOP_T = 19
RETRY_LOOP_X = 30
# Rows parsed before v2.3 carry only the loop label; its `xN` is the repeat count.
_LEGACY_X = re.compile(r"(?:RETRY|FAILURE|ITERATION)_LOOP\(.* x(\d+)[,)]")


def _measured(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows or [] if r.get("status") == "MEASURED" and r.get("bucket_fidelity") == "4_bucket"]


def _cell(fresh: int, cached: int, sessions: int, missing: int = 0) -> dict[str, Any]:
    total = fresh + cached
    cell = {"sessions": sessions, "fresh_input": fresh, "cached_read": cached,
            "hit_rate": cached / total if total > 0 else None,
            "status": "MEASURED" if total > 0 else "UNMEASURED"}
    if missing:
        cell["missing_early_turn_sessions"] = missing
    return cell


def prefix_health(rows: Iterable[dict[str, Any]], short_max_turns: int = SHORT_SESSION_MAX_TURNS) -> dict[str, Any]:
    acc: dict[str, dict[str, int]] = {}
    measured = _measured(rows)
    with_early = 0
    for r in measured:
        m = acc.setdefault(str(r.get("model") or "unknown"),
                           {"ef": 0, "ec": 0, "en": 0, "miss": 0, "sf": 0, "sc": 0, "sn": 0})
        fx = r.get("forensics") or {}
        early = fx.get("early_turns")
        if isinstance(early, dict):
            with_early += 1
            m["ef"] += int(early.get("fresh_input") or 0)
            m["ec"] += int(early.get("cached_read") or 0)
            m["en"] += 1
        else:
            m["miss"] += 1
        turns = int(r.get("request_count") or fx.get("turns") or 0)
        if 0 < turns <= short_max_turns:
            b = r.get("buckets") or {}
            m["sf"] += int(b.get("fresh_input") or 0)
            m["sc"] += int(b.get("cached_read") or 0)
            m["sn"] += 1
    by_model = {
        model: {"turns_1_2": _cell(v["ef"], v["ec"], v["en"], v["miss"]),
                "short_sessions": _cell(v["sf"], v["sc"], v["sn"])}
        for model, v in sorted(acc.items())
    }
    tot = {k: sum(v[k] for v in acc.values()) for k in ("ef", "ec", "en", "miss", "sf", "sc", "sn")}
    overall = {"turns_1_2": _cell(tot["ef"], tot["ec"], tot["en"], tot["miss"]),
               "short_sessions": _cell(tot["sf"], tot["sc"], tot["sn"])}
    if overall["turns_1_2"]["status"] != "MEASURED":
        overall["turns_1_2"]["missing_denominator"] = (
            "forensics.early_turns (turn 1-2 fresh_input/cached_read) on %d of %d measured sessions"
            % (len(measured) - with_early, len(measured)))
    if overall["short_sessions"]["status"] != "MEASURED":
        overall["short_sessions"]["missing_denominator"] = "measured sessions with request_count <= %d" % short_max_turns
    return {"tier": "TIER1_PREFIX_HEALTH", "definition": "cached_read / (cached_read + fresh_input)",
            "short_session_max_turns": short_max_turns,
            "coverage": {"measured_sessions": len(measured), "with_early_turns": with_early},
            "overall": overall, "by_model": by_model}


def _loop_counts(fx: dict[str, Any]) -> tuple[Optional[int], Optional[int], bool]:
    """(T, x, legacy): T = max consecutive-turn streak, x = max repeat count; a legacy label gives x only."""
    t, x = fx.get("max_streak"), fx.get("max_repeat")
    if isinstance(t, int) or isinstance(x, int):
        return (t if isinstance(t, int) else None, x if isinstance(x, int) else None, False)
    m = _LEGACY_X.match(str(fx.get("loop_warning") or ""))
    if m:
        return (None, int(m.group(1)), True)
    return (None, None, False)


def loop_inflation(rows: Iterable[dict[str, Any]], now_epoch: Optional[float] = None) -> dict[str, Any]:
    now = time.time() if now_epoch is None else float(now_epoch)
    measured = _measured(rows)
    cached_total = sum(int((r.get("buckets") or {}).get("cached_read") or 0) for r in measured)
    verified = [r for r in measured if r.get("attribution") == "VERIFIED_OUTCOME"]
    outcomes = {o for r in verified for o in (list(r.get("linked_oids") or []) + list(r.get("linked_episodes") or []))}
    flagged = []
    counted = 0
    legacy = 0
    for r in measured:
        t, x, is_legacy = _loop_counts(r.get("forensics") or {})
        if t is None and x is None:
            continue
        counted += 1
        reasons = []
        if t is not None and t > RETRY_LOOP_T:
            reasons.append(f"T={t}>{RETRY_LOOP_T}")
        if x is not None and x > RETRY_LOOP_X:
            reasons.append(f"x={x}>{RETRY_LOOP_X}")
        if reasons:
            legacy += is_legacy
            ep = float(r.get("epoch_sec") or 0.0)
            flagged.append({"session_id": r.get("session_id"), "model": r.get("model"), "repo": r.get("repo_name"),
                            "T": t, "x": x, "reason": ";".join(reasons),
                            "live": bool(ep > 0 and 0 <= now - ep <= 86400)})
    flagged.sort(key=lambda f: (f["x"] or 0, f["T"] or 0), reverse=True)
    out: dict[str, Any] = {
        "tier": "TIER2_LOOP_INFLATION",
        "cached_read_total": cached_total,
        "verified_outcome_sessions": len(verified),
        "cached_read_per_verified_session": round(cached_total / len(verified)) if verified else None,
        "distinct_verified_outcomes": len(outcomes),
        "cached_read_per_distinct_outcome": round(cached_total / len(outcomes)) if outcomes else None,
        "retry_loop": {
            "thresholds": {"T_gt": RETRY_LOOP_T, "x_gt": RETRY_LOOP_X},
            "sessions_with_loop_counters": counted,
            "sessions_without_loop_counters": len(measured) - counted,
            "flagged_sessions": len(flagged),
            "live_24h_flagged": sum(1 for f in flagged if f["live"]),
            "legacy_loop_warning_basis": legacy,
            "top": flagged[:10],
        },
    }
    if not verified:
        out["missing_denominator"] = "VERIFIED_OUTCOME sessions = 0 among %d measured sessions" % len(measured)
    return out


def telemetry_tiers(rows: Iterable[dict[str, Any]], now_epoch: Optional[float] = None) -> dict[str, Any]:
    rows = list(rows or [])
    return {"prefix_health": prefix_health(rows), "loop_inflation": loop_inflation(rows, now_epoch)}


def _pct(v: Optional[float]) -> str:
    return "UNMEASURED" if v is None else f"{100.0 * v:.1f}%"


def _num(v: Optional[float]) -> str:
    return "UNMEASURED" if v is None else f"{v:,}"


def telemetry_lines(payload: dict[str, Any]) -> list[str]:
    ph = payload.get("prefix_health") or {}
    li = payload.get("loop_inflation") or {}
    if "overall" not in ph or "retry_loop" not in li:
        return ["Tier-1 Prefix Health: " + str(ph.get("missing_denominator", "UNMEASURED")),
                "Tier-2 Loop Inflation: " + str(li.get("missing_denominator", "UNMEASURED"))]
    ov = ph["overall"]
    cov = ph.get("coverage") or {}
    out = [f"Tier-1 Prefix Health: turns 1-2 hit {_pct(ov['turns_1_2']['hit_rate'])} | short (<= "
           f"{ph.get('short_session_max_turns')} turns) hit {_pct(ov['short_sessions']['hit_rate'])} | "
           f"early-turn coverage {cov.get('with_early_turns')}/{cov.get('measured_sessions')}"]
    for model, v in sorted((ph.get("by_model") or {}).items(), key=lambda kv: -kv[1]["turns_1_2"]["sessions"])[:8]:
        out.append(f"  - {model}: turns 1-2 {_pct(v['turns_1_2']['hit_rate'])} (n={v['turns_1_2']['sessions']}) | "
                   f"short {_pct(v['short_sessions']['hit_rate'])} (n={v['short_sessions']['sessions']})")
    rl = li["retry_loop"]
    out.append(f"Tier-2 Loop Inflation: cached_read/verified session {_num(li.get('cached_read_per_verified_session'))} "
               f"(n={li.get('verified_outcome_sessions')}) | cached_read/distinct outcome "
               f"{_num(li.get('cached_read_per_distinct_outcome'))} (n={li.get('distinct_verified_outcomes')}) | "
               f"RETRY_LOOP (T>{rl['thresholds']['T_gt']} or x>{rl['thresholds']['x_gt']}): {rl['flagged_sessions']} "
               f"flagged, {rl['live_24h_flagged']} live in 24h, counters on {rl['sessions_with_loop_counters']} sessions")
    if li.get("missing_denominator"):
        out.append("  missing denominator: " + li["missing_denominator"])
    return out


def telemetry_markdown(payload: dict[str, Any]) -> str:
    return "\n".join(telemetry_lines(payload))
