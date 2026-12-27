"""Rank potential savings and infer local repo candidates from already harvested paths.

No discovery, command parsing, store access or attribution changes. The input rows
are the caller's rolling window. Each row represents a single model segment.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
import os
import posixpath
from statistics import median

from tokenblame import bloat, columns, schema
from tokenblame.config import is_windows_path, path_key

_MAX = 2**53 - 1
_PROVIDERS = {"claude", "codex", "opencode", "gemini_cli", "antigravity", "copilot", "kilo", "qwen",
              "goose", "cline"}
_BASE = "PROMPT_MCP_BASE_TAX"
_ROTATE = "UNROTATED_SESSION_TAX"
_TTL = "TTL_CLIFF_REWRITE_TAX"
_TRIM = "Trim always-on MCP schemas and load heavy system prompt rules on demand."
_BATCH = "Batch related requests within 5 minutes to keep the cache warm."


def _restart(turn):
    return f"Start a new chat after turn {turn} and carry over a short summary."


def _provider(value):
    return value if type(value) is str and value in _PROVIDERS else "other"


def _count(x, minimum=0):
    return type(x) is int and minimum <= x <= _MAX


def _positive(x):
    return type(x) in (int, float) and 0 < x <= _MAX


def _row(raw):
    if isinstance(raw, schema.SessionRecord):
        try:
            raw = raw.to_dict()
        except (TypeError, ValueError, ArithmeticError, AttributeError):
            return None
    if not isinstance(raw, dict) or raw.get("status") != "MEASURED" or raw.get("bucket_fidelity") != "4_bucket":
        return None
    buckets = raw.get("buckets", raw)
    if not isinstance(buckets, dict):
        return None
    values = (buckets.get("uncached_input"), buckets.get("cache_write"),
              buckets.get("cached_read", buckets.get("cache_read")))
    if not all(_count(x) for x in values):
        return None
    model = raw.get("model")
    speed = raw.get("speed_tier", "standard")
    return dict(raw, model=model if isinstance(model, str) else "",
                speed_tier=speed if isinstance(speed, str) else "",
                buckets=dict(uncached_input=values[0], cache_write=values[1], cached_read=values[2],
                             cache_write_1h=buckets.get("cache_write_1h")),
                forensics=raw["forensics"] if isinstance(raw.get("forensics"), dict) else {})


def _analysis(row):
    """Validate before bloat's permissive int conversions and fallback counters."""
    fx = row["forensics"]
    turns = row.get("turn_count", row.get("request_count", fx.get("turns")))
    trajectory = row.get("turn_trajectory", row.get("turns_usage", []))
    if not isinstance(trajectory, list):
        return None
    if turns is None and trajectory and "turn_count" not in row and "request_count" not in row:
        turns = len(trajectory)
    if not _count(turns, 1) or (trajectory and len(trajectory) != turns):
        return None
    early = fx.get("early_turns")
    if early is not None and (not isinstance(early, dict) or not _count(early.get("n"), 1)
                              or early["n"] > turns or not _count(early.get("fresh_input"))):
        return None
    pairs = []
    for turn in trajectory:
        if isinstance(turn, dict):
            turn = (turn.get("cache_write"), turn.get("cached_read", turn.get("cache_read")))
        if not isinstance(turn, (tuple, list)) or len(turn) != 2 or not all(_count(x) for x in turn):
            return None
        pairs.append(tuple(turn))
    if pairs and (sum(w for w, _ in pairs) != row["buckets"]["cache_write"]
                  or sum(r for _, r in pairs) != row["buckets"]["cached_read"]):
        return None
    clean = dict(row, turn_count=turns, turn_trajectory=pairs, turns_usage=None)
    try:
        analysis = bloat.analyze_session_bloat(clean)
    except (ArithmeticError, ValueError, TypeError):
        return None
    return analysis, pairs


def _ttl_tokens(row):
    data = row["forensics"].get("ttl")
    if not isinstance(data, dict):
        return None
    total = data.get("cache_write_total")
    spike = data.get("spike_cache_write_after_gap")
    gaps = data.get("gaps_gt_300s")
    requests = row.get("request_count", row.get("turn_count", row["forensics"].get("turns")))
    if requests is not None and (not _count(requests, 1) or not _count(gaps) or gaps >= requests):
        return None
    if (not _count(total, 1) or total != row["buckets"]["cache_write"]
            or not _count(spike) or spike > total or not _count(gaps) or (spike and not gaps)):
        return None
    # Only forward the three validated inputs needed for the >300 second metric.
    ttl = dict(cache_write_total=total, spike_cache_write_after_gap=spike, gaps_gt_300s=gaps)
    cliff = columns.ttl_cliff([dict(row, forensics={"ttl": ttl})])
    return cliff["spike_cache_write_after_gap"]


def _rates(row):
    # A short-context reference tuple cannot price a request-dependent split.
    if row["model"] == getattr(schema, "ASTRA63", "gpt-6.3-astra") or row["speed_tier"] not in (
            "standard", "fast", "priority"):
        return None
    rates, _ = schema.resolve_model_pricing(row["model"], speed_tier=row["speed_tier"])
    if not rates or not all(_positive(x) for x in rates[:3]):
        return None
    b = row["buckets"]
    return (rates[0], schema.mean_write_rate(row["model"], row["speed_tier"], b["cache_write"], b["cache_write_1h"]),
            *rates[2:])


def _usd(tokens, rate):
    value = tokens * rate / 1_000_000 if rate is not None else None
    return value if _positive(value) else None


def _total(values):
    if not values or not all(_positive(x) for x in values):
        return None
    value = math.fsum(values)
    return value if _positive(value) else None


def _share(usd, cost):
    if _positive(usd) and _positive(cost) and usd <= cost:
        return 100 * usd / cost
    return None


def _rotation(metrics, pairs):
    turn = metrics["break_even_turn"]
    seed = metrics["seed_tokens"]
    n = metrics["turn_count"]
    if turn is None or turn >= n:
        return None
    if pairs:
        excess = sum(max(0, r - seed) for _, r in pairs[turn:] if r >= 250_000)
        basis = "TRAJECTORY"
    else:
        # Same linear growth model as bloat. A window mean is only a proxy
        # for turn-level eligibility when individual reads are unavailable.
        if metrics["cached_read"] < 250_000 * n:
            return None
        full = n * (n - 1)
        tail = full - turn * (turn - 1)
        excess = metrics["excess_cache_read_tokens"] * tail // full
        basis = "LINEAR_ESTIMATE"
    if not _count(excess, 1):
        return None
    return dict(kind=_ROTATE, tokens=excess, usd=_usd(excess, metrics["r_cr"]),
                break_even_turn=turn, basis=basis,
                action=_restart(turn))


def build_prescriptions(rows, *, seed_threshold=35_000, baseline=10_000, episodes=None, shareable=False):
    """Return a JSON-safe report. Only public provider categories survive either mode.

    Dollar amounts are API-equivalent exposure estimates. They overlap and must
    not be summed across kinds. The window denominator requires every input cost.
    """
    if not _count(seed_threshold) or not _count(baseline):
        raise ValueError("seed_threshold and baseline must be bounded nonnegative integers")
    coverage = dict.fromkeys((_BASE, _ROTATE, _TTL), 0)
    report = dict(status="UNMEASURED", sessions=0, prescriptions=[], coverage=coverage,
                  window_usd=None, unrotated_usd=None, unrotated_share_pct=None)
    if episodes is not None and not _count(episodes, 1):
        return report
    costs, items = [], report["prescriptions"]
    groups = defaultdict(list)
    for raw in rows or ():
        row = _row(raw)
        if row is None:
            costs.append(None)
            continue
        rates = _rates(row)
        cost = row.get("api_equiv_cost_usd")
        costs.append(cost if rates else None)
        provider = row.get("provider")
        if not isinstance(provider, str):
            provider = ""
        label = _provider(provider)
        spike = _ttl_tokens(row)
        result = _analysis(row)
        if spike is not None:
            coverage[_TTL] += 1
        if spike is not None or (result and (rates or result[0]["turn_count"] <= 5)):
            report["sessions"] += 1
        if spike:
            usd = _usd(spike, rates[1] if rates else None)
            items.append(dict(kind=_TTL, provider=label, tokens=spike, usd=usd,
                              share_pct=_share(usd, cost), basis="FIRST_WRITE_AFTER_GAP",
                              action=_BATCH))
        if result is None:
            continue
        metrics, pairs = result
        seed = metrics["seed_tokens"]
        if metrics["turn_count"] <= 5 and _count(seed):
            coverage[_BASE] += 1
            rate = rates[1 if metrics["cache_write"] else 0] if rates else None
            groups[provider].append((seed, rate))
        if rates:
            coverage[_ROTATE] += 1
            rotation = _rotation(metrics, pairs)
            if rotation:
                items.append(dict(rotation, provider=label))

    for provider, samples in groups.items():
        middle = median(seed for seed, _ in samples)
        if middle <= seed_threshold:
            continue
        excess = [(seed - baseline, rate) for seed, rate in samples if seed > baseline]
        tokens = sum(n for n, _ in excess)
        if not _count(tokens, 1):
            continue
        items.append(dict(kind=_BASE, provider=_provider(provider),
                          tokens=tokens, usd=_total([_usd(n, rate) for n, rate in excess]),
                          median_seed_tokens=middle, baseline=baseline, short_sessions=len(samples),
                          action=_TRIM))

    if report["sessions"]:
        report["status"] = "MEASURED"
    report["window_usd"] = _total(costs)
    rotations = [i for i in items if i["kind"] == _ROTATE]
    for item in rotations:
        item["share_pct"] = _share(item["usd"], report["window_usd"])
    report["unrotated_usd"] = _total([i["usd"] for i in rotations])
    report["unrotated_share_pct"] = _share(report["unrotated_usd"], report["window_usd"])
    items.sort(key=lambda i: (i["usd"] is None, -(i["usd"] or 0), -i["tokens"], i["kind"], i["provider"]))
    return report


def format_prescriptions(report, *, shareable=False):
    """Render one line per suggestion from a build_prescriptions result."""
    if not report.get("sessions") or report.get("status") != "MEASURED":
        return "UNMEASURED — supply measured sessions with turn or idle-gap data."
    lines = []
    for item in report["prescriptions"]:
        # Rebuild actions from the closed vocabulary even for deserialized reports.
        provider = _provider(item.get("provider"))
        if not _count(item.get("tokens"), 1):
            continue
        usd = item["usd"]
        if not _positive(usd):
            usd = None
        money = "USD UNMEASURED" if usd is None else ("<$0.01" if usd < .01 else f"${usd:,.2f}")
        if item["kind"] == _BASE:
            if (not _count(item.get("baseline")) or not _count(item.get("short_sessions"), 1)
                    or not _positive(item.get("median_seed_tokens"))):
                continue
            action = _TRIM
            chats = "chat" if item["short_sessions"] == 1 else "chats"
            what = (f"MCP/system prompt estimate above {item['baseline']:,} startup tokens "
                    f"(median {item['median_seed_tokens']:,} across {item['short_sessions']} short {chats})")
        elif item["kind"] == _ROTATE:
            if not _count(item.get("break_even_turn"), 1):
                continue
            action = _restart(item["break_even_turn"])
            what = "Extra cached reads past break-even"
            if item["basis"] == "LINEAR_ESTIMATE":
                what += " (linear estimate from average reads)"
        elif item["kind"] == _TTL:
            action = _BATCH
            what = "Possible cache rewrites after gaps over 5 minutes"
        else:
            continue
        if "share_pct" in item:
            scope = "window" if item["kind"] == _ROTATE else "session"
            pct = item["share_pct"]
            if usd is None or not _positive(pct) or pct > 100:
                pct = None
            share = "UNMEASURED" if pct is None else ("<0.01%" if pct < .01 else f"{pct:.2f}%")
            money += f", {share} of {scope} cost"
        lines.append(f"{provider} — {what}, {item['tokens']:,} tokens ({money}). {action}")
    return "\n".join(lines) or "No recommendations at these thresholds for the measured inputs."


# Match the harvester's distinct path and input length limits. Bound raw
# iterators separately so repeated or invalid events cannot prevent termination.
_PATH_LIMIT = 200
_EVENT_LIMIT = 4096
_ROOT_LIMIT = 4096


def _canonical(raw, cwd=None):
    try:
        path = os.fspath(raw)
        if (not isinstance(path, str) or not path.strip() or len(path) > 1024
                or any(c in path for c in "\0\r\n")):
            return None
        if os.path is posixpath and is_windows_path(path):
            return None  # not a relative path: its folder is on another machine
        if not os.path.isabs(path):
            if not cwd:
                return None
            path = os.path.join(cwd, path)
        if hasattr(os.path, "ALLOW_MISSING"):
            return os.path.realpath(path, strict=os.path.ALLOW_MISSING)
        # 3.11: only tolerate missing components. Refuse loops, unreadable
        # ancestors and dangling links instead of accepting unresolved aliases.
        drive, rest = os.path.splitdrive(path)
        current = drive + os.path.sep
        for part in rest.replace(os.altsep or os.path.sep, os.path.sep).split(os.path.sep):
            if part in ("", "."):
                continue
            if part == "..":
                current = os.path.dirname(current)
                continue
            candidate = os.path.join(current, part)
            try:
                current = os.path.realpath(candidate, strict=True)
            except FileNotFoundError:
                if os.path.islink(candidate):
                    return None
                current = candidate
        return current
    except (OSError, TypeError, ValueError, RecursionError):
        return None


def infer_cross_cwd_repos(session_cwd, touched_paths, known_repo_roots, *, shareable=False):
    """Rank canonical roots from a curated local allowlist, without searching disk.

    Accept SessionRecord.tool_path_counts or an iterable of paths or records
    {path, count=1, via='git'|'commit'|...}. A git touch only settles equal
    counts. Shareable mode substitutes report-local ranks for all root names.
    No result here is evidence of a commit or authority to override the joiner.
    """
    empty = dict(inferred_repo_roots=[], primary_inferred_root=None, attribution_basis=None,
                 matched_path_count=0, path_counts={}, tie_broken=False, truncated=False)
    cwd = _canonical(session_cwd)
    if not cwd or isinstance(known_repo_roots, (str, bytes)) or isinstance(touched_paths, (str, bytes)):
        return empty
    roots = {}  # comparison key -> root as given: Windows paths compare without case
    for index, raw in enumerate(known_repo_roots or ()):
        if index >= _ROOT_LIMIT:
            return dict(empty, truncated=True)
        root = _canonical(raw)
        if root and root != os.path.dirname(root):
            roots.setdefault(path_key(root), root)
    if not roots:
        return empty
    events = (dict(path=p, count=n) for p, n in touched_paths.items()) if isinstance(
        touched_paths, dict) else touched_paths
    counts, priority, seen = Counter(), set(), set()
    matched = 0
    for index, event in enumerate(events or ()):
        if index >= _EVENT_LIMIT:
            return dict(empty, truncated=True)
        raw, n, explicit = event, 1, False
        if isinstance(event, dict):
            raw = event.get("path", event.get("file_path"))
            n = event.get("count", 1)
            via = event.get("via", event.get("tool"))
            explicit = ((isinstance(via, str) and via.lower() in ("git", "commit", "git_commit"))
                        or event.get("git_touched") is True or event.get("commit") is True)
        if not _count(n, 1):
            continue
        path = _canonical(raw, cwd)
        if not path:
            continue
        seen.add(path)
        if len(seen) > _PATH_LIMIT:
            return dict(empty, truncated=True)
        # Walk whole ancestors, deepest first. A directory itself can be a git -C target.
        while path_key(path) not in roots and path != os.path.dirname(path):
            path = os.path.dirname(path)
        path = roots.get(path_key(path))
        if path is None:
            continue
        matched += n
        if matched > _MAX:
            return dict(empty, truncated=True)
        counts[path] += n
        if explicit:
            priority.add(path)
    if not counts:
        return empty
    ranked = sorted(counts, key=lambda root: (-counts[root], root not in priority, root))
    names = [f"repo-{i + 1}" for i in range(len(ranked))] if shareable else ranked
    return dict(inferred_repo_roots=names, primary_inferred_root=names[0],
                attribution_basis="CROSS_CWD_TOOL_PATH", matched_path_count=matched,
                path_counts={name: counts[root] for name, root in zip(names, ranked)},
                tie_broken=len(ranked) > 1 and counts[ranked[0]] == counts[ranked[1]],
                truncated=False)
