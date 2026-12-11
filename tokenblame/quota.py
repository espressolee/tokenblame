"""Subscription quota calibration & runway projection from 4-bucket telemetry."""
# does: calibrate 100% subscription capacity in API-equivalent USD/tokens and project runway to reset
# inputs: observatory session rows, --reset-anchor, --used-pct or --usd-per-pct, optional --next-reset
# outputs: quota calibration JSON/text report and opt-in dashboard quota card payload
# test: python3 -I -B -m unittest tests/test_quota.py
# cadence: on-demand CLI (`tokenblame quota`) or opt-in build (`tokenblame build --quota-file`)
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Iterable, Optional

from tokenblame.fsutil import open_private_file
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
) -> dict[str, Any]:
    """Calibrate subscription 100% capacity in API-equivalent USD/tokens and project runway."""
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
        if ep >= anchor_ep:
            win_sessions += 1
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
    if eff_used_pct is not None and eff_used_pct > 0.0 and gen_out > 0:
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
        "lower_bound_note": (
            "Local 4-bucket telemetry only; unindexed remote hosts and web-chat sessions are excluded."
        ),
    }


def load_quota_file(path: Path) -> dict[str, Any]:
    """Read a saved quota calibration JSON file; raise ValueError on malformed input."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read quota file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"quota file {path} must be a JSON object")
    return data


def save_quota_file(path: Path, payload: dict[str, Any]) -> None:
    """Atomically/privately write quota calibration JSON with 0600 permissions."""
    fd = open_private_file(Path(path), os.O_RDWR | os.O_TRUNC)
    try:
        raw = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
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
    lines = [
        f"# TokenBlame Subscription Quota{plan_s} ({q['status']})",
        f"- Window: {q['window_start']} -> {q['next_reset']} (as of {q['as_of']})",
        f"- Window 4-Bucket ({q['window_sessions']} sess, {q['priced_sessions']} priced): "
        f"in={int(bk.get('uncached_input') or 0):,} | cw={int(bk.get('cache_write') or 0):,} | "
        f"cr={int(bk.get('cache_read') or 0):,} | out={int(bk.get('generated_output') or 0):,}",
        f"- Window API-Equiv: {_fmt_usd(q.get('window_api_equiv_usd'))} | "
        f"Used: {_fmt_pct(q.get('used_pct'))} | Remaining: {_fmt_pct(q.get('remaining_pct'))}",
        f"- Calibrated 100%: {_fmt_usd(q.get('estimated_100pct_usd'))} "
        f"({_fmt_usd(q.get('usd_per_1pct'))}/1%) | Remaining Budget: {_fmt_usd(q.get('remaining_api_equiv_usd'))}",
        f"- 24h Burn Rate: {_fmt_usd(q.get('burn_rate_24h_usd_per_hour'))}/hr | Runway: {runway_s}",
    ]
    if q.get("uncalibrated_reason"):
        lines.append(f"- Note: {q['uncalibrated_reason']}")
    lines.append(f"- Caveat: {q['lower_bound_note']}")
    return "\n".join(lines)
