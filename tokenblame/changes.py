"""What changed since the previous build: a small owner-only snapshot beside the store.

Each `build` writes `last_build.json` = {"previous": <snapshot>, "current": <snapshot>, "delta": ...};
`summary` and `open` read it back. A cost delta is null whenever either side has no priced session.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from tokenblame.fsutil import write_private_text

SNAPSHOT_NAME = "last_build.json"
_COUNTERS = ("sessions", "generated_output", "commits", "verified_sessions", "high_burn_sessions",
             "repos", "provenance_receipts")


def snapshot(ir: dict[str, Any]) -> dict[str, Any]:
    t = ir.get("totals") or {}
    ab = t.get("attribution_breakdown") or {}
    return {
        "generated_at": ir.get("generated_at"),
        "sessions": int(t.get("measured_4bucket_sessions") or 0),
        "generated_output": int((t.get("measured_buckets") or {}).get("generated_output") or 0),
        "api_equiv_cost_usd": t.get("api_equiv_cost_usd"),
        "commits": int(t.get("commits") or 0),
        "verified_sessions": int((ab.get("VERIFIED_OUTCOME") or {}).get("sessions") or 0),
        "high_burn_sessions": int((ab.get("HIGH_BURN_NO_COMMIT") or {}).get("sessions") or 0),
        "repos": int(ir.get("discovered_repos_count") or 0),
        "provenance_receipts": int((t.get("causality_breakdown") or {}).get("provenance_receipts_count") or 0),
        # review r3: so `doctor` can say whether the last build was complete (it does not load the IR)
        "author_filter_status": (t.get("author_filter") or {}).get("status"),
        "author_filter_warning": (t.get("author_filter") or {}).get("warning"),
        "enumeration_failed_repos": int((t.get("author_filter") or {}).get("enumeration_failed_repos") or 0),
    }


def _delta(prev: dict[str, Any], cur: dict[str, Any]) -> dict[str, Any]:
    d: dict[str, Any] = {k: int(cur.get(k) or 0) - int(prev.get(k) or 0) for k in _COUNTERS}
    pc, cc = prev.get("api_equiv_cost_usd"), cur.get("api_equiv_cost_usd")
    d["api_equiv_cost_usd"] = round(float(cc) - float(pc), 2) if pc is not None and cc is not None else None
    return d


def load_changes(out_dir: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads((Path(out_dir) / SNAPSHOT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("current"), dict) else None


def record_build(out_dir: Path, ir: dict[str, Any]) -> dict[str, Any]:
    """Write this build's snapshot (0600) and return {"previous", "current", "delta"}; delta None on a first build."""
    old = load_changes(out_dir)
    prev = old["current"] if old else None
    cur = snapshot(ir)
    rec = {"previous": prev, "current": cur, "delta": _delta(prev, cur) if prev else None}
    path = Path(out_dir) / SNAPSHOT_NAME
    write_private_text(path, json.dumps(rec, indent=2))
    return rec


def _tok(n: int) -> str:
    a = abs(n)
    s = f"{a / 1e9:.2f}B" if a >= 1e9 else f"{a / 1e6:.2f}M" if a >= 1e6 else f"{a / 1e3:.1f}K" if a >= 1e3 else str(a)
    return ("-" if n < 0 else "+") + s


def changes_line(ch: Optional[dict[str, Any]]) -> Optional[str]:
    """One line for build / summary / open, or None when no build has been recorded yet."""
    if not ch:
        return None
    d = ch.get("delta")
    if not d:
        return "First build recorded; the next build will show what changed since this one."
    when = (ch.get("previous") or {}).get("generated_at") or "?"
    parts = [f"{d['sessions']:+,} sessions", f"{_tok(int(d['generated_output']))} output"]
    c = d.get("api_equiv_cost_usd")
    parts.append("est. UNMEASURED" if c is None else f"{'-' if c < 0 else '+'}${abs(c):,.2f} est.")
    for key, label in (("commits", "commits"), ("verified_sessions", "verified"), ("high_burn_sessions", "high-burn"),
                       ("repos", "repos"), ("provenance_receipts", "receipts")):
        if key == "commits" or int(d.get(key) or 0):
            parts.append(f"{int(d.get(key) or 0):+,} {label}")
    return f"Since previous build ({when}): " + " · ".join(parts)
