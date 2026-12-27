"""Subscription quota calibration & runway projection from 4-bucket telemetry."""
# does: calibrate 100% subscription capacity in API-equivalent USD/tokens and project runway to reset
# inputs: observatory session rows, --reset-anchor, --used-pct or --usd-per-pct, optional --next-reset
# outputs: quota calibration JSON/text report and opt-in dashboard quota card payload
# test: python3 -I -B -m unittest tests/test_quota.py
# cadence: on-demand CLI (`tokenblame quota`) or opt-in build (`tokenblame build --quota-file`)
from __future__ import annotations

import datetime as dt
import io
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Iterable, Optional

from tokenblame import log_format
from tokenblame.fsutil import open_log, open_private_file
from tokenblame.schema import resolve_local_tz

_WEEKDAYS = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}

_WEEKDAY_ANCHOR_RE = re.compile(
    r"^\s*([A-Za-z]+)\s+(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(Z|UTC|[+-]\d{2}:?\d{2}))?\s*$",
    re.IGNORECASE,
)


def parse_offset(spec: str) -> dt.tzinfo:
    """Parse a fixed UTC offset (`Z`, `UTC`, `+08:00`, `-0500`) without requiring tzdata."""
    s = spec.strip().upper()
    if s in ("Z", "UTC"):
        return dt.timezone.utc
    m = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", s)
    if not m:
        raise ValueError(f"invalid timezone offset {spec!r}")
    sign = 1 if m.group(1) == "+" else -1
    hh, mm = int(m.group(2)), int(m.group(3))
    if hh > 23 or mm > 59:
        raise ValueError(f"out-of-range timezone offset {spec!r}")
    return dt.timezone(sign * dt.timedelta(hours=hh, minutes=mm))


def parse_iso_dt(spec: str, default_tz: Optional[dt.tzinfo] = None) -> dt.datetime:
    """Parse an ISO-8601 timestamp; naive inputs get `default_tz` or `resolve_local_tz()`."""
    if not isinstance(spec, str):
        raise ValueError(f"timestamp must be a string (got {spec!r})")
    s = spec.strip()
    if not s:
        raise ValueError("empty timestamp")
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    d = dt.datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=default_tz if default_tz is not None else resolve_local_tz())
    return d


def parse_anchor_spec(
    spec: str,
    *,
    as_of: Optional[dt.datetime] = None,
    default_tz: Optional[dt.tzinfo] = None,
    forward: bool = False,
) -> dt.datetime:
    """Parse ISO-8601 or weekday+HH:MM[+offset] (e.g. `Sat 18:00 +08:00`)."""
    if not isinstance(spec, str):
        raise ValueError(f"reset anchor must be a string (got {spec!r})")
    raw = spec.strip()
    if not raw:
        raise ValueError("reset anchor cannot be empty")
    m = _WEEKDAY_ANCHOR_RE.fullmatch(raw)
    if m:
        wday = _WEEKDAYS.get(m.group(1).lower())
        if wday is None:
            raise ValueError(f"unknown weekday in anchor {spec!r}")
        hh, mm, ss = int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)
        if hh > 23 or mm > 59 or ss > 59:
            raise ValueError(f"invalid time of day in anchor {spec!r}")
        tz = parse_offset(m.group(5)) if m.group(5) else (default_tz if default_tz is not None else resolve_local_tz())
        ref = (as_of if as_of is not None else dt.datetime.now(dt.timezone.utc)).astimezone(tz)
        base = ref.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        if forward:
            days = (wday - ref.weekday()) % 7
            cand = base + dt.timedelta(days=days)
            if cand.timestamp() <= ref.timestamp():
                cand += dt.timedelta(days=7)
            return cand
        days = (ref.weekday() - wday) % 7
        cand = base - dt.timedelta(days=days)
        if cand.timestamp() > ref.timestamp():
            cand -= dt.timedelta(days=7)
        return cand
    try:
        return parse_iso_dt(raw, default_tz=default_tz)
    except ValueError as exc:
        raise ValueError(f"invalid reset anchor {spec!r}: expected ISO-8601 or 'Weekday HH:MM +HH:MM'") from exc


def _session_epoch(row: dict[str, Any]) -> Optional[float]:
    ep = row.get("epoch_sec")
    if isinstance(ep, bool):
        raise ValueError(f"session epoch_sec must not be bool (got {ep!r})")
    if isinstance(ep, (int, float)) and math.isfinite(ep) and ep > 0:
        return float(ep)
    ts = row.get("timestamp")
    if isinstance(ts, bool):
        raise ValueError(f"session timestamp must not be bool (got {ts!r})")
    if isinstance(ts, str) and ts.strip():
        try:
            return parse_iso_dt(ts, default_tz=dt.timezone.utc).timestamp()
        except ValueError:
            return None
    return None


def _validate_pct(val: Optional[float], name: str = "used_pct") -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{name} must be a number, not bool (got {val!r})")
    f = float(val)
    if not math.isfinite(f) or f < 0.0 or f > 100.0:
        raise ValueError(f"{name} must be between 0 and 100 (got {val!r})")
    return f


def _validate_pos(val: Optional[float], name: str = "usd_per_pct") -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"{name} must be a number, not bool (got {val!r})")
    f = float(val)
    if not math.isfinite(f) or f <= 0.0:
        raise ValueError(f"{name} must be a finite number > 0 (got {val!r})")
    return f


ESTIMATE_NOTE = (
    "Estimate, not a provider reading: used % = local indexed 4-bucket spend / calibrated $ per 1%. Spend on other "
    "hosts or in web chat is not seen and the calibration point is inferred, so the true value can be higher or "
    "lower.")


# A saved $ per 1% that was fitted before one-hour cache writes had their own rate does not fit today's costs.
STALE_RATE = ("the saved $ per 1% was fitted by a version that priced one-hour Claude cache writes at the 5-minute rate; "
              "costs are higher now, so the used % is shown too high: fit it again (tokenblame quota with --used-pct "
              "and --save, or --usd-per-pct)")
WRITE_RATES = "5m_and_1h"


def rate_is_stale(saved: dict[str, Any], provider: Optional[str]) -> bool:
    """A file without the mark is from an older version (or written by hand); only spend with Claude in it changed."""
    return saved.get("cache_write_rates") != WRITE_RATES and str(provider or "claude").strip().lower() == "claude"


def calibrate_quota(
    rows: Iterable[dict[str, Any]],
    *,
    reset_anchor: str,
    used_pct: Optional[float] = None,
    usd_per_pct: Optional[float] = None,
    next_reset: Optional[str] = None,
    as_of: Optional[str | dt.datetime] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    plan: Optional[str] = None,
    withhold_usd: Optional[str] = None,
    rate_origin: Optional[dict[str, Any]] = None,
    stale_rate: bool = False,
) -> dict[str, Any]:
    """Calibrate subscription 100% capacity in API-equivalent USD/tokens and project runway.

    Window spend is the rows in [window_start, next_reset) up to as_of; `window_spend_end` is the latest of them
    (the time a used % reading must match to calibrate $ from that spend). `withhold_usd` (a reason) keeps a given
    `used_pct` / remaining % but derives no $ or token capacity from the window spend (status UNCALIBRATED).
    A used % derived from local spend and a $-per-1% rate is flagged `used_pct_estimated` and the note says it is an
    estimate; `rate_origin` (where a saved rate came from) is echoed for display."""
    pct_in = _validate_pct(used_pct, "--used-pct")
    rate_in = _validate_pos(usd_per_pct, "--usd-per-pct")

    local_tz = resolve_local_tz()
    if as_of is None:
        as_of_dt = dt.datetime.now(local_tz)
    elif isinstance(as_of, dt.datetime):
        as_of_dt = as_of if as_of.tzinfo is not None else as_of.replace(tzinfo=local_tz)
    elif isinstance(as_of, str):
        as_of_dt = parse_iso_dt(as_of, default_tz=local_tz)
    else:
        raise ValueError(f"as_of must be an ISO-8601 string or datetime (got {as_of!r})")

    anchor_default_tz = (
        local_tz
        if os.environ.get("TOKENBLAME_TZ", "").strip() and not isinstance(local_tz, dt.timezone)
        else as_of_dt.tzinfo
    )
    anchor_dt = parse_anchor_spec(reset_anchor, as_of=as_of_dt, default_tz=anchor_default_tz, forward=False)
    as_of_local = as_of_dt.astimezone(anchor_dt.tzinfo)
    if next_reset is not None:
        next_reset_dt = parse_anchor_spec(next_reset, as_of=anchor_dt, default_tz=anchor_dt.tzinfo, forward=True)
    else:
        next_reset_dt = anchor_dt + dt.timedelta(days=7)

    anchor_ep = anchor_dt.timestamp()
    as_of_ep = as_of_local.timestamp()
    next_reset_ep = next_reset_dt.timestamp()
    if anchor_ep > as_of_ep:
        raise ValueError(
            f"reset_anchor ({anchor_dt.isoformat()}) cannot be after as_of ({as_of_local.isoformat()})"
        )
    if next_reset_ep <= anchor_ep:
        raise ValueError(
            f"next_reset ({next_reset_dt.isoformat()}) must be after reset_anchor ({anchor_dt.isoformat()})"
        )
    burn_start_ep = as_of_ep - 86_400.0
    prov_f = provider.strip().lower() if provider and provider.strip() else None
    model_f = model.strip() if model and model.strip() else None
    model_cmp = model_f.lower() if model_f else None

    uncached_in = cache_write = cache_read = gen_out = 0
    win_sessions = priced_sessions = unpriced_sessions = 0
    win_cost = 0.0
    win_last_ep: Optional[float] = None
    burn_24h_cost = 0.0
    burn_24h_sessions = 0

    for row in rows or ():
        if row.get("status") != "MEASURED" or row.get("bucket_fidelity") != "4_bucket":
            continue
        if prov_f and str(row.get("provider") or "").lower() != prov_f:
            continue
        if model_cmp and model_cmp not in str(row.get("model") or "").lower():
            continue
        ep = _session_epoch(row)
        if ep is None or ep > as_of_ep:
            continue
        cost_raw = row.get("api_equiv_cost_usd")
        if isinstance(cost_raw, bool):
            raise ValueError(f"session api_equiv_cost_usd must not be bool (got {cost_raw!r})")
        cost = float(cost_raw) if isinstance(cost_raw, (int, float)) and math.isfinite(cost_raw) else None
        if ep >= burn_start_ep:
            burn_24h_sessions += 1
            if cost is not None:
                burn_24h_cost += cost
        if anchor_ep <= ep < next_reset_ep:
            win_sessions += 1
            win_last_ep = ep if win_last_ep is None else max(win_last_ep, ep)
            bk = row.get("buckets") or {}
            uncached_in += int(bk.get("uncached_input") or 0)
            cache_write += int(bk.get("cache_write") or 0)
            cache_read += int(bk.get("cached_read") if bk.get("cached_read") is not None else (bk.get("cache_read") or 0))
            if bk.get("generated_output") is not None:
                gen_out += int(bk.get("generated_output") or 0)
            else:
                gen_out += int(bk.get("visible_output") or 0) + int(bk.get("reasoning_output") or 0)
            if cost is not None:
                priced_sessions += 1
                win_cost += cost
            else:
                unpriced_sessions += 1

    win_usd: Optional[float]
    if priced_sessions > 0:
        win_usd = win_cost
    elif win_sessions == 0:
        win_usd = 0.0
    else:
        win_usd = None

    est_100_usd: Optional[float] = None
    eff_usd_per_1pct: Optional[float] = None
    eff_used_pct: Optional[float] = pct_in
    rem_pct: Optional[float] = None
    rem_usd: Optional[float] = None
    status = "UNCALIBRATED"
    uncalibrated_reason: Optional[str] = None

    if rate_in is not None:
        eff_usd_per_1pct = rate_in
        est_100_usd = rate_in * 100.0
        if pct_in is not None:
            eff_used_pct = pct_in
            rem_pct = max(0.0, 100.0 - eff_used_pct)
            rem_usd = rem_pct * eff_usd_per_1pct
            status = "CALIBRATED"
        elif win_usd is not None:
            eff_used_pct = win_usd / eff_usd_per_1pct
            rem_pct = max(0.0, 100.0 - eff_used_pct)
            rem_usd = max(0.0, est_100_usd - win_usd)
            status = "CALIBRATED"
        else:
            uncalibrated_reason = "window sessions are all unpriced"
    elif withhold_usd:
        rem_pct = max(0.0, 100.0 - pct_in) if pct_in is not None else None
        uncalibrated_reason = withhold_usd
    else:
        if pct_in is None or pct_in == 0.0:
            rem_pct = 100.0 if pct_in == 0.0 else None
            uncalibrated_reason = "used_pct is 0 without --usd-per-pct" if pct_in == 0.0 else "missing --used-pct or --usd-per-pct"
        elif win_usd is None or win_usd <= 0.0:
            rem_pct = max(0.0, 100.0 - pct_in)
            uncalibrated_reason = "no priced 4-bucket spend in window"
        else:
            est_100_usd = win_usd / (pct_in / 100.0)
            eff_usd_per_1pct = est_100_usd / 100.0
            rem_pct = max(0.0, 100.0 - pct_in)
            rem_usd = max(0.0, est_100_usd - win_usd)
            status = "CALIBRATED"

    est_100_out: Optional[int] = None
    rem_out: Optional[int] = None
    if eff_used_pct is not None and eff_used_pct > 0.0 and gen_out > 0 and not (withhold_usd and rate_in is None):
        est_100_out = int(round(gen_out / (eff_used_pct / 100.0)))
        rem_out = max(0, est_100_out - gen_out)

    burn_rate_24h = burn_24h_cost / 24.0
    hours_to_reset = max(0.0, (next_reset_ep - as_of_ep) / 3600.0)
    runway_hours: Optional[float] = None
    projected_exhaustion_at: Optional[str] = None
    runway_status = "UNCALIBRATED"

    if status == "CALIBRATED" and rem_usd is not None:
        if rem_usd <= 0.0:
            runway_hours = 0.0
            projected_exhaustion_at = as_of_local.isoformat()
            runway_status = "EXHAUSTED"
        elif burn_rate_24h > 0.0:
            runway_hours = rem_usd / burn_rate_24h
            exhaustion_ep = as_of_ep + runway_hours * 3600.0
            if exhaustion_ep >= next_reset_ep:
                projected_exhaustion_at = "CLEARS_RESET"
                runway_status = "CLEARS_RESET"
            else:
                exhaustion_dt = dt.datetime.fromtimestamp(exhaustion_ep, tz=dt.timezone.utc).astimezone(anchor_dt.tzinfo)
                projected_exhaustion_at = exhaustion_dt.isoformat()
                runway_status = "EXHAUSTS_BEFORE_RESET"
        else:
            projected_exhaustion_at = "CLEARS_RESET"
            runway_status = "CLEARS_RESET"

    return {
        "schema": "tokenblame-quota/1.0",
        "status": status,
        "uncalibrated_reason": uncalibrated_reason,
        "plan": plan,
        "filters": {"provider": prov_f, "model": model_f},
        "reset_anchor": reset_anchor,
        "window_start": anchor_dt.isoformat(),
        "as_of": as_of_local.isoformat(),
        "next_reset": next_reset_dt.isoformat(),
        "hours_to_reset": round(hours_to_reset, 2),
        "window_sessions": win_sessions,
        "priced_sessions": priced_sessions,
        "unpriced_sessions": unpriced_sessions,
        "window_buckets": {
            "uncached_input": uncached_in,
            "cache_write": cache_write,
            "cache_read": cache_read,
            "generated_output": gen_out,
        },
        "window_api_equiv_usd": round(win_usd, 4) if win_usd is not None else None,
        "used_pct": round(eff_used_pct, 4) if eff_used_pct is not None else None,
        "remaining_pct": round(rem_pct, 4) if rem_pct is not None else None,
        "estimated_100pct_usd": round(est_100_usd, 4) if est_100_usd is not None else None,
        "usd_per_1pct": round(eff_usd_per_1pct, 4) if eff_usd_per_1pct is not None else None,
        "remaining_api_equiv_usd": round(rem_usd, 4) if rem_usd is not None else None,
        "estimated_100pct_output_tokens": est_100_out,
        "remaining_output_tokens": rem_out,
        "burn_24h_sessions": burn_24h_sessions,
        "burn_24h_api_equiv_usd": round(burn_24h_cost, 4),
        "burn_rate_24h_usd_per_hour": round(burn_rate_24h, 4),
        "runway_hours": round(runway_hours, 2) if runway_hours is not None else None,
        "projected_exhaustion_at": projected_exhaustion_at,
        "runway_status": runway_status,
        "lower_bound_note": ESTIMATE_NOTE if (pct_in is None and eff_used_pct is not None) else (
            "Local 4-bucket telemetry only; unindexed remote hosts and web-chat sessions are excluded."
        ),
        "used_pct_estimated": pct_in is None and eff_used_pct is not None,
        "window_spend_end": (dt.datetime.fromtimestamp(win_last_ep, tz=dt.timezone.utc).isoformat()
                             if win_last_ep is not None else None),
        **({"rate_origin": rate_origin} if rate_origin else {}),
        **({"rate_warning": STALE_RATE} if stale_rate else {"cache_write_rates": WRITE_RATES}),
    }


def _rate_window(w: Any) -> Optional[dict[str, Any]]:
    if not isinstance(w, dict) or isinstance(w.get("used_percent"), bool):
        return None
    used, mins, resets = w.get("used_percent"), w.get("window_minutes"), w.get("resets_at")
    if not isinstance(used, (int, float)) or not isinstance(mins, (int, float)) or not isinstance(resets, (int, float)):
        return None
    if isinstance(mins, bool) or isinstance(resets, bool) or not abs(mins) < _FAR or mins != int(mins) or mins <= 0:
        return None  # a fractional / non-positive length is not a provider window (checked before int())
    if not abs(used) < _FAR or not mins * 60 <= resets < _FAR:
        return None
    iso = lambda ep: dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    start = int(resets) - int(mins) * 60
    return {"used_percent": float(used), "window_minutes": int(mins), "resets_at": int(resets),
            "resets_at_iso": iso(resets), "window_start_epoch": start, "window_start_iso": iso(start)}


CODEX_WEEK_MIN = 10_080
_FAR = 32_503_680_000  # the year 3000, in seconds since 1970


def codex_window(snap: Optional[dict[str, Any]], minutes: int = CODEX_WEEK_MIN,
                 at: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The `minutes`-long window (primary or secondary) of a `latest_codex_rate_limits` snapshot, or None. With
    `at`, only a window that has not reset by `at` (`at < resets_at`)."""
    if not isinstance(snap, dict):
        return None
    for name in ("primary", "secondary"):
        w = snap.get(name)
        if isinstance(w, dict) and w.get("window_minutes") == minutes and (at is None or at < w["resets_at"]):
            return w
    return None


def latest_codex_rate_limits(codex_root: Optional[Path] = None, max_files: int = 40,
                             at_or_before: Optional[float] = None,
                             window_minutes: Optional[int] = None) -> Optional[dict[str, Any]]:
    """Newest `rate_limits` snapshot Codex wrote into its rollouts (token_count events), or None.

    Read-only; only `<codex_root>/sessions/**/rollout-*.jsonl` is opened (never auth files). The snapshot is the
    provider's own used_percent/resets_at, so it anchors `--used-pct` and `--reset-anchor` for the Codex window.
    With `at_or_before` (epoch), only snapshots observed at or before that time count. With `window_minutes`, only
    snapshots carrying a window of that length count, and (with `at_or_before`) only when that window has not
    reset by then: observed_at <= at_or_before < resets_at."""
    root = (codex_root or Path.home() / ".codex") / "sessions"
    if not root.is_dir():
        return None
    try:
        by_mtime = sorted(((p.stat().st_mtime, p) for p in root.rglob("rollout-*.jsonl")), reverse=True)
    except OSError:
        return None
    best: Optional[tuple[float, dict[str, Any]]] = None
    scanned_before = 0
    for m, p in by_mtime:
        # Files written after the reference time may still hold earlier readings, so they are always read. Below
        # it, a file holds no reading newer than its mtime: stop once one older than the best reading comes up, or
        # after `max_files` such files without any reading.
        if at_or_before is None or m < at_or_before:
            if best is not None and m < best[0] - 60.0:
                break
            scanned_before += 1
            if scanned_before > max_files and (best is None or at_or_before is None):
                break
        try:
            with io.TextIOWrapper(open_log(p), encoding="utf-8", errors="replace", newline="\n") as f:
                for line in f:
                    if '"rate_limits"' not in line:
                        continue
                    try:
                        d = log_format.loads(line)
                    except ValueError:
                        continue
                    pl = d.get("payload") if isinstance(d, dict) else None
                    rl = pl.get("rate_limits") if isinstance(pl, dict) else None
                    if not isinstance(rl, dict):
                        continue
                    try:
                        ts = parse_iso_dt(str(d.get("timestamp"))).timestamp()
                    except (ValueError, TypeError, OverflowError):
                        continue
                    prim, sec = _rate_window(rl.get("primary")), _rate_window(rl.get("secondary"))
                    if prim is None and sec is None:
                        continue
                    if at_or_before is not None and ts > at_or_before:
                        continue
                    if window_minutes is not None:
                        w = next((x for x in (prim, sec) if x and x["window_minutes"] == window_minutes
                                  and (at_or_before is None or at_or_before < x["resets_at"])), None)
                        if w is None:
                            continue
                    if best is None or ts >= best[0]:
                        snap: dict[str, Any] = {"observed_at": d.get("timestamp"), "plan_type": rl.get("plan_type")}
                        if prim:
                            snap["primary"] = prim
                        if sec:
                            snap["secondary"] = sec
                        best = (ts, snap)
        except OSError:
            continue
    return best[1] if best else None


CLAUDE_WEEK_SEC = 7 * 86_400


def latest_claude_weekly_limit(claude_root: Optional[Path] = None, max_age_days: float = 35.0) -> Optional[dict[str, Any]]:
    """Claude Code `seven_day` rate-limit record (`quotaLimits` / `rate_limit_info`) with the newest `resetsAt`
    among those that include a refusal (`status: rejected`), or None.

    Claude Code logs no used % locally. A record without a refusal (e.g. `status: allowed`) is not used. For the
    chosen resetsAt this returns the first refusal time, the point the weekly quota is inferred to have stood at
    100%. Read-only; only `<claude_root>/**/*.jsonl` transcripts are opened (never credential files); files not
    written within `max_age_days` are skipped."""
    root = claude_root or Path.home() / ".claude" / "projects"
    if not root.is_dir():
        return None
    cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - max_age_days * 86_400
    by_reset: dict[int, dict[str, Any]] = {}
    try:
        files = [p for p in root.rglob("*.jsonl") if p.stat().st_mtime >= cutoff]
    except OSError:
        return None
    for p in files:
        try:
            with io.TextIOWrapper(open_log(p), encoding="utf-8", errors="replace", newline="\n") as f:
                for line in f:
                    if '"rateLimitType"' not in line:
                        continue
                    try:
                        d = log_format.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(d, dict):
                        continue
                    aep = d.get("apiErrorParams")
                    info = d.get("quotaLimits") or (aep.get("rate_limit_info") if isinstance(aep, dict) else None)
                    if not isinstance(info, dict) or info.get("rateLimitType") != "seven_day":
                        continue
                    resets = info.get("resetsAt")
                    if isinstance(resets, bool) or not isinstance(resets, (int, float)) or not 0 <= resets < _FAR:
                        continue
                    try:
                        ts = parse_iso_dt(str(d.get("timestamp")), default_tz=dt.timezone.utc).timestamp()
                    except (ValueError, TypeError, OverflowError):
                        continue
                    e = by_reset.setdefault(int(resets), {"first_rej": None, "last": None})
                    if info.get("status") == "rejected" and (e["first_rej"] is None or ts < e["first_rej"][0]):
                        e["first_rej"] = (ts, d.get("timestamp"))
                    if e["last"] is None or ts > e["last"][0]:
                        e["last"] = (ts, d.get("timestamp"), info.get("status"))
        except OSError:
            continue
    refused = [r for r, e in by_reset.items() if e["first_rej"] is not None]
    if not refused:
        return None
    resets = max(refused)
    e = by_reset[resets]
    iso = lambda ep: dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {
        "rate_limit_type": "seven_day",
        "resets_at": resets,
        "resets_at_iso": iso(resets),
        "window_minutes": CLAUDE_WEEK_SEC // 60,
        "first_rejected_at": e["first_rej"][1] if e["first_rej"] else None,
        "observed_at": e["last"][1],
        "status": e["last"][2],
    }


def load_quota_file(path: Path) -> dict[str, Any]:
    """Read a saved quota calibration JSON file; raise ValueError on malformed input."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"cannot read quota file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"quota file {path} must be a JSON object")
    filters = data.get("filters") if isinstance(data.get("filters"), dict) else {}
    odd = [k for k in ("reset_anchor", "next_reset", "plan", "used_pct", "usd_per_pct", "usd_per_1pct")
           if isinstance(data.get(k), (dict, list))]
    odd += [k for k in ("provider", "model") if not isinstance(filters.get(k, ""), (str, type(None)))]
    if odd:
        raise ValueError(f"quota file {path}: not a usable value for {', '.join(odd)}")
    return data


def save_quota_file(path: Path, payload: dict[str, Any]) -> None:
    """Atomically/privately write quota calibration JSON with 0600 permissions."""
    raw = (json.dumps(payload, indent=2, allow_nan=False) + "\n").encode("utf-8")
    fd = open_private_file(Path(path), os.O_RDWR | os.O_TRUNC)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def _fmt_usd(v: Optional[float]) -> str:
    return "UNMEASURED" if v is None else f"${v:,.2f}"


def _fmt_pct(v: Optional[float]) -> str:
    return "UNMEASURED" if v is None else f"{v:.1f}%"


def format_quota_table(q: dict[str, Any]) -> str:
    """Human-readable summary table for `tokenblame quota`."""
    bk = q.get("window_buckets") or {}
    plan_s = f" [{q['plan']}]" if q.get("plan") else ""
    if q.get("projected_exhaustion_at") == "CLEARS_RESET":
        runway_s = f"CLEARS_RESET ({q.get('hours_to_reset', 0):.1f}h to reset)"
    elif q.get("projected_exhaustion_at"):
        rh = q.get("runway_hours")
        rh_s = f"{rh:.1f}h -> " if rh is not None else ""
        runway_s = f"{rh_s}{q['projected_exhaustion_at']}"
    else:
        runway_s = "UNCALIBRATED"
    src = q.get("anchor_source")
    basis = src.get("used_pct_basis") if isinstance(src, dict) else None
    used_s = _fmt_pct(q.get("used_pct")) + (" (estimate)" if basis == "estimate" else "")
    lines = [
        f"# TokenBlame Subscription Quota{plan_s} ({q['status']})",
        f"- Window: {q['window_start']} -> {q['next_reset']} (as of {q['as_of']})",
        f"- Window 4-Bucket ({q['window_sessions']} sess, {q['priced_sessions']} priced): "
        f"in={int(bk.get('uncached_input') or 0):,} | cw={int(bk.get('cache_write') or 0):,} | "
        f"cr={int(bk.get('cache_read') or 0):,} | out={int(bk.get('generated_output') or 0):,}",
        f"- Window API-Equiv: {_fmt_usd(q.get('window_api_equiv_usd'))} | "
        f"Used: {used_s} | Remaining: {_fmt_pct(q.get('remaining_pct'))}",
        f"- Calibrated 100%: {_fmt_usd(q.get('estimated_100pct_usd'))} "
        f"({_fmt_usd(q.get('usd_per_1pct'))}/1%) | Remaining Budget: {_fmt_usd(q.get('remaining_api_equiv_usd'))}",
        f"- 24h Burn Rate: {_fmt_usd(q.get('burn_rate_24h_usd_per_hour'))}/hr | Runway: {runway_s}",
    ]
    if q.get("rate_warning"):
        lines.append(f"- WARNING: {q['rate_warning']}")
    if q.get("uncalibrated_reason"):
        lines.append(f"- Note: {q['uncalibrated_reason']}")
    if isinstance(src, dict):
        used_lbl = src.get("used_pct") or ("estimate" if basis == "estimate" else "-")
        rate_lbl = src.get("usd_per_pct") or ("derived" if q.get("usd_per_1pct") is not None else "-")
        lines.append(f"- Source: reset_anchor={src.get('reset_anchor')} | used_pct={used_lbl} | usd_per_pct={rate_lbl}")
        if src.get("calibration_window"):
            cw = src["calibration_window"]
            via = " (via the saved calibration file)" if src.get("saved_rate_source") else ""
            lines.append(f"- 100% point: inferred from the first refusal (Claude 429) at {cw[1]}{via}, after "
                         f"{_fmt_usd(src.get('calibration_window_usd'))} local API-equiv since {cw[0]} "
                         f"({src.get('calibration_window_sessions')} sess)")
        if src.get("data_as_of"):
            extra = ""
            if src.get("rate_used_pct_observed_at"):
                extra = (f"; $/1% calibrated from the {src.get('rate_used_pct')}% reading at "
                         f"{src['rate_used_pct_observed_at']}, the same millisecond")
            lines.append(f"- Spend data ends: {src['data_as_of']} (requests after it are not counted){extra}")
        if src.get("pace_pp_per_hour") is not None:
            pb = src.get("pace_between") or ["?", "?"]
            lines.append(f"- Provider pace (two rate_limits readings): +{src['pace_pp_per_hour']:.3f} pp/h between "
                         f"{pb[0]} and {pb[1]} "
                         f"-> 100% at {src['pace_exhaustion_at']} ({src['pace_status']}); the $ burn rate and runway "
                         f"above use stored spend only")
        if src.get("note"):
            lines.append(f"- Note: {src['note']}")
        if src.get("assumption"):
            lines.append(f"- Assumption: {src['assumption']}")
    cl = q.get("claude_rate_limit")
    if isinstance(cl, dict):
        lines.append(f"- Claude seven_day record: resetsAt {cl['resets_at_iso']}, first 429 {cl.get('first_rejected_at')}, "
                     f"last seen {cl.get('observed_at')} ({cl.get('status')})")
    rl = q.get("codex_rate_limits")
    if isinstance(rl, dict):
        src_d = src if isinstance(src, dict) else {}
        member = src_d.get("window_member")
        for name in ("primary", "secondary"):
            w = rl.get(name)
            if isinstance(w, dict):
                if member:  # the reading the calculation selected: same member and same reset
                    use = name == member and w.get("resets_at_iso") == src_d.get("window_resets_at")
                else:  # no selection recorded (older payload): the first default weekly window only
                    use = codex_window(rl) is w
                hint = (f"(anchor: --reset-anchor {w['window_start_iso']} --used-pct {w['used_percent']:.1f})"
                        if use else "(not used)")
                lines.append(
                    f"- Codex rate_limits {name} (observed {rl.get('observed_at')}): used {w['used_percent']:.1f}% of "
                    f"{w['window_minutes']}min window, resets {w['resets_at_iso']} {hint}"
                )
    lines.append(f"- Caveat: {q['lower_bound_note']}")
    return "\n".join(lines)
