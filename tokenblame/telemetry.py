"""Two-tier telemetry (additive; reads SessionRecord.to_dict() rows, never mutates them).

Tier-1 Prefix Health: cold-prefix cache hit rate = cached_read / (cached_read + fresh_input) on turns 1-2 of
each model-day segment (forensics.early_turns) and over whole short sessions (request_count <=
SHORT_SESSION_MAX_TURNS), per model. Sessions without early-turn data (parsed before v2.3) are counted as
missing, never as 0%.

Tier-2 Loop Inflation: cached_read per VERIFIED_OUTCOME session, and the RETRY_LOOP flag (v2.4), decided inside a
sliding window of RETRY_WINDOW_TURNS consecutive turns, never over a whole session:
  - burst: the same call (tool label such as `Bash:pytest` plus identical arguments, compared by an in-memory hash
    that is never stored) in >= RETRY_BURST_MIN_TURNS turns of the window, all after the last progress for that
    call: a file write/edit, an observed success of that call, or a change in what that call returned (timings,
    timestamps and process ids are masked before results are compared), or
  - consecutive failures: >= RETRY_CONSEC_FAIL_MIN observed failures of one label in a row (no success of that
    label and no file edit between them), all inside one window.
A long, healthy session (many calls spread over many turns, with successes or edits) is never flagged by its size.
Rows parsed before v2.4 have no window counters and are not flagged. `live_24h_flagged` counts flagged sessions
whose latest step is within 24h of `now_epoch`. Thresholds are unvalidated defaults.
"""
from __future__ import annotations

from collections import Counter
import time
from typing import Any, Iterable, Optional, Sequence

SHORT_SESSION_MAX_TURNS = 5
RETRY_WINDOW_TURNS = 16
RETRY_BURST_MIN_TURNS = 8
RETRY_CONSEC_FAIL_MIN = 5
# Tool names whose successful (or unknown-outcome) call changes files: progress for the burst rule.
_PROGRESS_TOOLS = frozenset({"write", "edit", "multiedit", "notebookedit", "apply_patch", "replace", "write_file",
                             "str_replace_based_edit_tool", "patch"})


def _is_progress_turn(labels: Sequence[str], outcomes: dict[str, str]) -> bool:
    return any(lbl.split(":", 1)[0].lower() in _PROGRESS_TOOLS and outcomes.get(lbl) != "error" for lbl in labels)


def _merge_outcome(prev: Optional[str], o: str) -> str:
    """Per turn: any success wins, then error, then unknown."""
    if prev is None or o == "success" or (o == "error" and prev == "unknown"):
        return o
    return prev


def detect_retry_loop(
    turns: Sequence[Sequence[Any]],
    turn_outcomes: Optional[Sequence[dict[str, str]]] = None,
    window: int = RETRY_WINDOW_TURNS,
    burst_min: int = RETRY_BURST_MIN_TURNS,
    fail_min: int = RETRY_CONSEC_FAIL_MIN,
) -> dict[str, Any]:
    """Windowed RETRY_LOOP over one session's turns.

    `turns[i]` lists turn i's tool calls, each either a privacy-safe label (`"Bash:pytest"`) or a tuple
    `(label, command_fp, result_fp, outcome)`: `command_fp` / `result_fp` are in-memory hashes of the call's
    arguments and result (never stored), `outcome` is "success" | "error" | "unknown". `turn_outcomes[i]`
    (label -> outcome) fills outcomes for bare labels; None means no result data.

    Burst: one (label, command) in >= burst_min turns of a window, all after the last progress for that call.
    Progress is a file edit (it restarts every run), an observed success of that call, or that call returning a
    result different from its previous one (the run restarts at that turn). Progress before the run does not
    hide it: an edit and then 15 identical stuck turns is a burst of 15. `max_burst` is the longest such run.
    Consecutive failures: >= fail_min observed failures of one label in a row inside one window, with no success
    of that label and no file edit between them (an edit between failing runs is a red-green cycle, not a loop)."""
    n = len(turns)
    outs = list(turn_outcomes) if turn_outcomes is not None else []
    outs += [{}] * (n - len(outs))
    # per turn: {(label, cmd): (outcome, {result fps})} and {label: outcome}
    keyed: list[dict[tuple[str, str], tuple[str, set[str]]]] = []
    by_label: list[dict[str, str]] = []
    for i, t in enumerate(turns):
        kd: dict[tuple[str, str], tuple[str, set[str]]] = {}
        ld: dict[str, str] = {}
        for c in t:
            if isinstance(c, str):
                lbl, cmd, res, oc = c, "", None, outs[i].get(c, "unknown")
            else:
                lbl, cmd, res, oc = (tuple(c) + (None, None, None))[:4]
                cmd = cmd or ""
                oc = oc or outs[i].get(lbl, "unknown")
            prev_o, prev_r = kd.get((lbl, cmd), (None, set()))
            kd[(lbl, cmd)] = (_merge_outcome(prev_o, oc), prev_r | ({res} if res else set()))
            ld[lbl] = _merge_outcome(ld.get(lbl), oc)
        keyed.append(kd)
        by_label.append(ld)
    progress = [_is_progress_turn(list(by_label[i]), by_label[i]) for i in range(n)]
    out: dict[str, Any] = {"window_turns": window, "burst_min_turns": burst_min, "consecutive_failures_min": fail_min,
                           "max_burst": 0, "max_consecutive_failures": 0, "fired": False, "kind": None,
                           "label": None, "count": 0, "reason": None}
    fired_key: Optional[tuple[str, str]] = None

    def _fire(kind: str, label: str, count: int, reason: str) -> None:
        if not out["fired"]:
            out.update(fired=True, kind=kind, label=label, count=count, reason=reason)

    # Burst runs: per (label, command), its turns since the last progress for it, kept inside the window.
    bruns: dict[tuple[str, str], list[int]] = {}
    last_res: dict[tuple[str, str], str] = {}
    for i in range(n):
        if progress[i]:
            bruns.clear()
            last_res.clear()
        for key, (oc, results) in keyed[i].items():
            if oc == "success":
                bruns.pop(key, None)
                last_res.pop(key, None)
                continue
            run = bruns.setdefault(key, [])
            res = next(iter(results)) if len(results) == 1 else None
            if len(results) > 1 or (res is not None and last_res.get(key, res) != res):
                run.clear()  # the call returned something new: progress, and this turn starts a new run
            if res is not None:
                last_res[key] = res
            run.append(i)
            while run[0] <= i - window:
                run.pop(0)
            c = len(run)
            out["max_burst"] = max(out["max_burst"], c)
            if fired_key == key and c > out["count"]:
                out["count"] = c  # report the burst's peak, not the turn it first crossed the threshold
                out["reason"] = f"burst {key[0]} (same command) in {c}/{window} turns, no progress"
            if c >= burst_min and not out["fired"]:
                fired_key = key
                _fire("burst", key[0], c, f"burst {key[0]} (same command) in {c}/{window} turns, no progress")

    runs: dict[str, list[int]] = {}
    for i in range(n):
        if progress[i]:
            runs.clear()  # a file edit between failures is a fix attempt (red-green), not a retry
        for lbl, o in by_label[i].items():
            if o == "success":
                runs[lbl] = []
            elif o == "error":
                run = runs.setdefault(lbl, [])
                run.append(i)
                out["max_consecutive_failures"] = max(out["max_consecutive_failures"], len(run))
                if len(run) >= fail_min and run[-1] - run[-fail_min] + 1 <= window:
                    _fire("consecutive_failures", lbl, len(run),
                          f"{len(run)} consecutive {lbl} failures within {window} turns")
    return out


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
        fx = r.get("forensics") or {}
        rw = fx.get("retry_window")
        if not isinstance(rw, dict):
            legacy += bool(fx.get("loop_warning") or fx.get("max_repeat"))
            continue
        counted += 1
        if rw.get("fired"):
            ep = float(r.get("epoch_sec") or 0.0)
            flagged.append({"session_id": r.get("session_id"), "model": r.get("model"), "repo": r.get("repo_name"),
                            "kind": rw.get("kind"), "label": rw.get("label"), "count": rw.get("count"),
                            "reason": rw.get("reason"), "T": fx.get("max_streak"), "x": fx.get("max_repeat"),
                            "live": bool(ep > 0 and 0 <= now - ep <= 86400)})
    flagged.sort(key=lambda f: (f["count"] or 0, f["x"] or 0), reverse=True)
    out: dict[str, Any] = {
        "tier": "TIER2_LOOP_INFLATION",
        "cached_read_total": cached_total,
        "verified_outcome_sessions": len(verified),
        "cached_read_per_verified_session": round(cached_total / len(verified)) if verified else None,
        "distinct_verified_outcomes": len(outcomes),
        "cached_read_per_distinct_outcome": round(cached_total / len(outcomes)) if outcomes else None,
        "retry_loop": {
            "thresholds": {"window_turns": RETRY_WINDOW_TURNS, "burst_min_turns": RETRY_BURST_MIN_TURNS,
                           "consecutive_failures_min": RETRY_CONSEC_FAIL_MIN},
            "sessions_with_loop_counters": counted,
            "sessions_without_loop_counters": len(measured) - counted,
            "flagged_sessions": len(flagged),
            "live_24h_flagged": sum(1 for f in flagged if f["live"]),
            # rows parsed before v2.4 (whole-session counters only): not evaluated, never flagged
            "legacy_rows_not_evaluated": legacy,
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


def retry_rule_text(th: dict[str, Any]) -> str:
    """One-line statement of the windowed RETRY_LOOP rule from a `thresholds` dict."""
    if "window_turns" not in th:  # an IR written before v2.4
        return f"T>{th.get('T_gt')} or x>{th.get('x_gt')} per session"
    return (f"same tool+command in >={th['burst_min_turns']} of {th['window_turns']} turns with no success or edit, "
            f"or >={th['consecutive_failures_min']} consecutive failures within {th['window_turns']} turns")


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
               f"RETRY_LOOP ({retry_rule_text(rl['thresholds'])}): {rl['flagged_sessions']} "
               f"flagged, {rl['live_24h_flagged']} live in 24h, counters on {rl['sessions_with_loop_counters']} sessions")
    if li.get("missing_denominator"):
        out.append("  missing denominator: " + li["missing_denominator"])
    return out


def telemetry_markdown(payload: dict[str, Any]) -> str:
    return "\n".join(telemetry_lines(payload))
