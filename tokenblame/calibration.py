"""Calibration of Claude Code's own `~/.claude/stats-cache.json` against deduplicated transcripts.

`stats-cache.json` keeps per-day token totals (`dailyModelTokens`) long after the transcripts are gone, which
makes it tempting to add to the measured totals for the missing months. It counts streaming chunks as they
arrive, so on days where both sources exist it is larger than the requestId-deduplicated transcript total. This
module states that ratio on the overlap days; TokenBlame never adds stats-cache tokens to any total.

Read-only; an absent or malformed file gives `status: UNMEASURED`.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Optional

from tokenblame.schema import SessionRecord


def _day_tokens_from_stats_cache(path: Path) -> Optional[dict[str, int]]:
    try:
        with path.open("r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    rows = d.get("dailyModelTokens") if isinstance(d, dict) else None
    if not isinstance(rows, list):
        return None
    out: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        day = row.get("date")
        by_model = row.get("tokensByModel")
        if not isinstance(day, str) or len(day) != 10 or not isinstance(by_model, dict):
            continue
        n = sum(int(v) for v in by_model.values() if isinstance(v, int) and not isinstance(v, bool) and v > 0)
        out[day] = out.get(day, 0) + n
    return out


def _ratio(a: int, b: int) -> Optional[float]:
    return round(a / b, 3) if b > 0 else None


def stats_cache_calibration(path: Optional[Path], sessions: Iterable[SessionRecord]) -> dict[str, Any]:
    """{status, overlap_days, stats_cache_tokens, transcript_tokens, ratio, stats_cache_only_days, by_month}.

    Overlap days are days with a positive total in BOTH sources; the transcript side is every measured
    4-bucket Claude record of that day (all four buckets). `stats_cache_only_days` counts days whose
    transcripts are gone (the days a naive add would fill)."""
    sc = _day_tokens_from_stats_cache(path) if path else None
    if not sc:
        return {"status": "UNMEASURED", "reason": "stats-cache.json absent or unreadable"}
    tb: dict[str, int] = {}
    for s in sessions:
        if s.provider != "claude" or s.status != "MEASURED" or s.bucket_fidelity != "4_bucket":
            continue
        tb[s.day] = tb.get(s.day, 0) + int(s.buckets.total_measured_tokens)
    overlap = sorted(d for d, n in sc.items() if n > 0 and tb.get(d, 0) > 0)
    if not overlap:
        return {"status": "UNMEASURED", "reason": "no day with tokens in both sources",
                "stats_cache_only_days": sum(1 for d, n in sc.items() if n > 0)}
    by_month: dict[str, dict[str, Any]] = {}
    for d in overlap:
        m = by_month.setdefault(d[:7], {"days": 0, "stats_cache_tokens": 0, "transcript_tokens": 0})
        m["days"] += 1
        m["stats_cache_tokens"] += sc[d]
        m["transcript_tokens"] += tb[d]
    for m in by_month.values():
        m["ratio"] = _ratio(m["stats_cache_tokens"], m["transcript_tokens"])
    sc_sum = sum(sc[d] for d in overlap)
    tb_sum = sum(tb[d] for d in overlap)
    return {
        "status": "MEASURED",
        "overlap_days": len(overlap),
        "stats_cache_tokens": sc_sum,
        "transcript_tokens": tb_sum,
        "ratio": _ratio(sc_sum, tb_sum),
        "stats_cache_only_days": sum(1 for d, n in sc.items() if n > 0 and tb.get(d, 0) <= 0),
        "by_month": dict(sorted(by_month.items())),
        "note": "stats-cache.json counts streaming chunks; never added to TokenBlame totals",
    }
