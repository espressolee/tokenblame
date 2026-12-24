"""Context-Bloat Tax & Optimal `new-chat` Break-Even Calculator."""
# does: estimate cold-start seed tokens, restart cost, cache-read break-even turn, and recoverable bloat tax
# inputs: measured 4-bucket session rows (with optional per-turn trajectories) and model pricing rates
# outputs: per-session and aggregate context-bloat break-even analysis JSON and human-readable table
# test: python3 -I -B tests/test_v26_features.py
# cadence: on-demand CLI (`tokenblame bloat`) and automatic observatory IR/dashboard summary
from __future__ import annotations

import math
from typing import Any, Iterable, Optional

from tokenblame.schema import SessionRecord, mean_write_rate, resolve_model_pricing

BLOAT_SCHEMA_VERSION = "tokenblame-bloat/1.0"
# Same bound as the ledger importer: larger counters are refused instead of overflowing float math.
_MAX_COUNTER = 2**53 - 1


def _validate_nonneg_int(val: Optional[int], name: str) -> Optional[int]:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{name} must be a non-negative integer (got {val!r})")
    return val


def _validate_pos_int(val: int, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValueError(f"{name} must be a positive integer (got {val!r})")
    return val


def _extract_turn_trajectory(row: dict[str, Any]) -> list[tuple[int, int]]:
    """Extract optional per-turn (cache_write, cached_read) trajectory if present."""
    raw = row.get("turn_trajectory") or row.get("turns_usage")
    if not isinstance(raw, list) or not raw:
        return []
    out: list[tuple[int, int]] = []
    for item in raw:
        if isinstance(item, dict):
            cw = int(item.get("cache_write") or 0)
            cr = int(item.get("cached_read") if item.get("cached_read") is not None else (item.get("cache_read") or 0))
            out.append((max(0, cw), max(0, cr)))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            out.append((max(0, int(item[0] or 0)), max(0, int(item[1] or 0))))
    return out


def estimate_seed_tokens(
    *,
    turn_count: int,
    cached_read: int,
    cache_write: int,
    uncached_input: int,
    early_turns: Optional[dict[str, Any]] = None,
    trajectory: Optional[list[tuple[int, int]]] = None,
    seed_tokens_override: Optional[int] = None,
) -> tuple[int, str]:
    """Estimate cold-start context seed tokens with guards when cache_write == 0."""
    if seed_tokens_override is not None:
        return (int(seed_tokens_override), "override")

    if trajectory:
        for cw, _cr in trajectory:
            if cw > 0:
                return (cw, "trajectory")

    mean_cr = (cached_read / turn_count) if turn_count > 0 else 0.0
    if cache_write > 0:
        if isinstance(early_turns, dict) and int(early_turns.get("fresh_input") or 0) > 0:
            n_early = max(1, int(early_turns.get("n") or 1))
            est = int(round(int(early_turns["fresh_input"]) / n_early))
            est = min(cache_write, max(1, est))
            return (est, "early_turns")
        avg_cw = cache_write / max(1, turn_count)
        if mean_cr > 0:
            est = int(round(max(avg_cw, min(float(cache_write), mean_cr * 0.25))))
        else:
            est = int(round(avg_cw))
        return (max(1, est), "cache_write_est")

    # cache_write == 0 (e.g. Gemini implicit caching or OpenAI/Codex logs without cache_write)
    if cached_read <= 0:
        return (0, "no_cache_read")
    if isinstance(early_turns, dict) and int(early_turns.get("fresh_input") or 0) > 0:
        n_early = max(1, int(early_turns.get("n") or 1))
        est = int(round(int(early_turns["fresh_input"]) / n_early))
        if mean_cr > 0:
            est = min(est, max(1, int(round(mean_cr))))
        return (max(0, est), "early_turns_no_cw")
    if uncached_input > 0:
        avg_in = uncached_input / max(1, turn_count)
        est = int(round(min(float(uncached_input), max(avg_in, mean_cr * 0.25 if mean_cr > 0 else avg_in))))
        return (max(0, est), "uncached_fallback")
    if mean_cr > 0:
        return (max(1, int(round(mean_cr * 0.25))), "cached_read_fallback")
    return (0, "zero")


def _optimal_rotation_savings(bloat_tax_usd: float, restart_cost_usd: float) -> tuple[int, float]:
    """Find integer k >= 0 rotations minimizing bloat_tax/(k+1) + k*restart_cost."""
    if bloat_tax_usd <= 0.0 or restart_cost_usd <= 0.0:
        return (0, 0.0)
    best_k = 0
    best_cost = bloat_tax_usd
    ideal = math.sqrt(bloat_tax_usd / restart_cost_usd) - 1.0
    candidates = {0, 1}
    for base in (int(math.floor(ideal)), int(math.ceil(ideal))):
        for delta in (-1, 0, 1):
            if base + delta >= 0:
                candidates.add(base + delta)
    for k in sorted(candidates):
        total_k = (bloat_tax_usd / (k + 1)) + (k * restart_cost_usd)
        if total_k + 1e-12 < best_cost:
            best_cost = total_k
            best_k = k
    return (best_k, max(0.0, bloat_tax_usd - best_cost))


def analyze_session_bloat(
    item: SessionRecord | dict[str, Any],
    *,
    seed_tokens: Optional[int] = None,
) -> dict[str, Any]:
    """Compute context-bloat tax and optimal new-chat break-even metrics for one session."""
    override = _validate_nonneg_int(seed_tokens, "seed_tokens")
    if isinstance(item, SessionRecord):
        d = item.to_dict()
        d["speed_tier"] = item.speed_tier
    elif isinstance(item, dict):
        d = item
    else:
        raise ValueError(f"session item must be SessionRecord or dict (got {type(item).__name__})")

    bk = d.get("buckets") if isinstance(d.get("buckets"), dict) else d
    u_in = max(0, int(bk.get("uncached_input") or 0))
    c_wr = max(0, int(bk.get("cache_write") or 0))
    c_rd = max(0, int(bk.get("cached_read") if bk.get("cached_read") is not None else (bk.get("cache_read") or 0)))
    for name, val in (("uncached_input", u_in), ("cache_write", c_wr), ("cached_read", c_rd)):
        if val > _MAX_COUNTER:
            raise ValueError(f"{name} exceeds 2**53-1; refusing a counter that cannot be priced exactly")

    fx = d.get("forensics") if isinstance(d.get("forensics"), dict) else {}
    trajectory = _extract_turn_trajectory(d)
    turn_count = len(trajectory) if trajectory else int(d.get("turn_count") or d.get("request_count") or fx.get("turns") or 0)
    turn_count = max(0, turn_count)

    model = str(d.get("model") or "")
    speed_tier = str(d.get("speed_tier") or "standard")
    rates, pricing_source = resolve_model_pricing(model, speed_tier=speed_tier)

    eff_seed, seed_source = estimate_seed_tokens(
        turn_count=turn_count,
        cached_read=c_rd,
        cache_write=c_wr,
        uncached_input=u_in,
        early_turns=fx.get("early_turns") if isinstance(fx, dict) else None,
        trajectory=trajectory,
        seed_tokens_override=override,
    )

    if rates is None:
        return {
            "session_id": str(d.get("session_id") or ""),
            "provider": str(d.get("provider") or ""),
            "model": model,
            "day": str(d.get("day") or ""),
            "repo_name": d.get("repo_name"),
            "lane": d.get("lane"),
            "host_tag": d.get("host_tag"),
            "status": "UNPRICED",
            "pricing_source": pricing_source,
            "turn_count": turn_count,
            "cached_read": c_rd,
            "cache_write": c_wr,
            "uncached_input": u_in,
            "seed_tokens": eff_seed,
            "seed_source": seed_source,
            "r_cw": None,
            "r_cr": None,
            "restart_cost_usd": None,
            "break_even_cache_read_tokens": None,
            "break_even_turn": None,
            "excess_cache_read_tokens": 0,
            "context_bloat_tax_usd": None,
            "recommended_rotations": 0,
            "estimated_rotations_recoverable_usd": None,
            "should_rotate": False,
        }

    r_cr = rates[2]
    r_cw = mean_write_rate(model, speed_tier, c_wr, bk.get("cache_write_1h")) or 0.0
    restart_cost = (eff_seed * r_cw) / 1_000_000.0
    break_even_cr: Optional[float] = (eff_seed * (r_cw / r_cr)) if r_cr > 0.0 else None

    break_even_turn: Optional[int] = None
    if trajectory:
        cum_excess = 0
        excess_total = 0
        for idx, (_t_cw, t_cr) in enumerate(trajectory, start=1):
            ex = max(0, t_cr - eff_seed)
            excess_total += ex
            cum_excess += ex
            if break_even_turn is None and break_even_cr is not None and eff_seed > 0 and cum_excess >= break_even_cr:
                break_even_turn = idx
    else:
        baseline_cr = eff_seed * max(0, turn_count - 1) if turn_count > 1 else eff_seed
        excess_total = max(0, c_rd - baseline_cr)
        if (
            turn_count >= 2
            and eff_seed > 0
            and break_even_cr is not None
            and break_even_cr > 0.0
            and excess_total >= break_even_cr
        ):
            # Under linear context growth: sum_{t=1..k}(t-1)*delta = k*(k-1)/2 * delta
            ratio_k = float(turn_count) * float(turn_count - 1) * (break_even_cr / float(excess_total))
            t_est = int(math.ceil(0.5 * (1.0 + math.sqrt(1.0 + 4.0 * ratio_k))))
            if 1 <= t_est <= turn_count:
                break_even_turn = t_est

    bloat_tax_usd = (excess_total * r_cr) / 1_000_000.0
    rec_rotations, recoverable_usd = _optimal_rotation_savings(bloat_tax_usd, restart_cost)
    should_rotate = bool(
        (break_even_turn is not None and eff_seed > 0)
        or (restart_cost > 0.0 and bloat_tax_usd > restart_cost)
    )

    return {
        "session_id": str(d.get("session_id") or ""),
        "provider": str(d.get("provider") or ""),
        "model": model,
        "day": str(d.get("day") or ""),
        "repo_name": d.get("repo_name"),
        "lane": d.get("lane"),
        "host_tag": d.get("host_tag"),
        "status": "MEASURED",
        "pricing_source": pricing_source,
        "turn_count": turn_count,
        "cached_read": c_rd,
        "cache_write": c_wr,
        "uncached_input": u_in,
        "seed_tokens": eff_seed,
        "seed_source": seed_source,
        "r_cw": r_cw,
        "r_cr": r_cr,
        "restart_cost_usd": round(restart_cost, 6),
        "break_even_cache_read_tokens": round(break_even_cr, 2) if break_even_cr is not None else None,
        "break_even_turn": break_even_turn,
        "excess_cache_read_tokens": excess_total,
        "context_bloat_tax_usd": round(bloat_tax_usd, 4),
        "recommended_rotations": rec_rotations,
        "estimated_rotations_recoverable_usd": round(recoverable_usd, 4),
        "should_rotate": should_rotate,
    }


def analyze_bloat(
    rows: Iterable[SessionRecord | dict[str, Any]],
    *,
    top: int = 10,
    min_turns: int = 2,
    seed_tokens: Optional[int] = None,
) -> dict[str, Any]:
    """Aggregate context-bloat tax and break-even rotation recommendations across sessions."""
    top_n = _validate_pos_int(top, "--top")
    min_t = _validate_pos_int(min_turns, "--min-turns")
    seed_ovr = _validate_nonneg_int(seed_tokens, "--seed-tokens")

    evaluated: list[dict[str, Any]] = []
    for raw in rows or ():
        if isinstance(raw, SessionRecord):
            if raw.status != "MEASURED" or raw.bucket_fidelity != "4_bucket":
                continue
        elif isinstance(raw, dict):
            if raw.get("status") != "MEASURED" or raw.get("bucket_fidelity") != "4_bucket":
                continue
        else:
            continue
        res = analyze_session_bloat(raw, seed_tokens=seed_ovr)
        if res["turn_count"] < min_t:
            continue
        evaluated.append(res)

    priced = [r for r in evaluated if r["status"] == "MEASURED"]
    unpriced_n = len(evaluated) - len(priced)
    past_be = sum(1 for r in priced if r["should_rotate"])
    tot_cr = sum(int(r["cached_read"]) for r in evaluated)
    tot_excess = sum(int(r["excess_cache_read_tokens"]) for r in evaluated)
    tot_tax = round(sum(float(r["context_bloat_tax_usd"] or 0.0) for r in priced), 4) if priced else None
    tot_rec = round(sum(float(r["estimated_rotations_recoverable_usd"] or 0.0) for r in priced), 4) if priced else None

    ranked = sorted(
        evaluated,
        key=lambda r: (
            float(r["context_bloat_tax_usd"] or 0.0),
            int(r["excess_cache_read_tokens"]),
            int(r["cached_read"]),
        ),
        reverse=True,
    )

    return {
        "schema": BLOAT_SCHEMA_VERSION,
        "min_turns": min_t,
        "seed_tokens_override": seed_ovr,
        "evaluated_sessions": len(evaluated),
        "priced_sessions": len(priced),
        "unpriced_sessions": unpriced_n,
        "sessions_past_break_even": past_be,
        "total_cached_read_tokens": tot_cr,
        "total_excess_cache_read_tokens": tot_excess,
        "total_context_bloat_tax_usd": tot_tax,
        "total_estimated_rotations_recoverable_usd": tot_rec,
        "top_sessions": ranked[:top_n],
    }


def _fmt_usd(v: Optional[float]) -> str:
    return "UNMEASURED" if v is None else f"${v:,.2f}"


def format_bloat_table(report: dict[str, Any]) -> str:
    """Human-readable summary for `tokenblame bloat`."""
    lines = [
        f"# TokenBlame Context-Bloat & Rotation Break-Even (min_turns={report['min_turns']})",
        f"- Evaluated Sessions: {report['evaluated_sessions']:,} ({report['priced_sessions']:,} priced, "
        f"{report['unpriced_sessions']:,} unpriced) | Past Break-Even: {report['sessions_past_break_even']:,}",
        f"- Excess Cache Read: {int(report.get('total_excess_cache_read_tokens') or 0):,} / "
        f"{int(report.get('total_cached_read_tokens') or 0):,} tokens",
        f"- Total Context Bloat Tax: {_fmt_usd(report.get('total_context_bloat_tax_usd'))} | "
        f"Recoverable via Rotations: {_fmt_usd(report.get('total_estimated_rotations_recoverable_usd'))}",
    ]
    top_rows = report.get("top_sessions") or []
    if top_rows:
        lines.append("\n## Top Context-Bloated Sessions")
        for r in top_rows:
            be_t = f"turn {r['break_even_turn']}" if r.get("break_even_turn") is not None else "below break-even"
            lines.append(
                f"- {r['model']} #{str(r['session_id'])[:8]} ({r['turn_count']} turns, seed={r['seed_tokens']:,}): "
                f"bloat={_fmt_usd(r.get('context_bloat_tax_usd'))} | "
                f"recoverable={_fmt_usd(r.get('estimated_rotations_recoverable_usd'))} "
                f"(k={r['recommended_rotations']}, {be_t})"
            )
    return "\n".join(lines)
