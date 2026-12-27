"""Notices when an agent's log no longer has the token fields we read, so that a total never drops without a word.

A request whose token fields are missing or are not whole numbers makes its record (session, model, day) `NOT_READ`:
it is left out of every total and named in `totals.format_warnings`. An unknown record type that carries token counts
is named too; the requests that could be read stay measured, because vendors add such records beside the old ones."""
from __future__ import annotations

from collections import Counter
import json
import re
from typing import Any, Iterable, Optional

from tokenblame.schema import SessionRecord, TokenBuckets

NOT_READ = "FORMAT_NOT_READ"
MISSING, NOT_A_NUMBER, UNKNOWN_TYPE = "missing", "not a number", "unknown record type"
NOTHING_KNOWN = "nothing recognised"  # a whole log with something in it, but no row of a kind that we know
_KEEP_MEASURED = frozenset((UNKNOWN_TYPE, NOTHING_KNOWN))
PROBLEMS = _KEEP_MEASURED | {MISSING, NOT_A_NUMBER}
HIDDEN = "(name not shown)"
LOG_FILE = "log"  # the field name that stands for a whole log file

# Record types seen in today's logs beside the ones we read. Those with token counts repeat requests we already count,
# except `cost-state`, Claude Code's own sum: in the newest 400 sessions the requests came to 4.5 % less than it says.
# Compactions, helper calls and a small request after a turn are only in that sum: see `background_requests`.
CLAUDE_TYPES = frozenset((
    "assistant user system summary attachment data-flow-records data-flow-incomplete api-request api-request-route "
    "api-request-blob api-request-shape last-prompt atis-latch session-owner ai-title call-started mode custom-title "
    "agent-name queue-operation tools-used cost-state permission-mode derived-from file-history-snapshot "
    "file-history-delta started result launched failed progress").split())
CODEX_TYPES = frozenset("session_meta turn_context response_item compacted world_state token_usage_record "
                        "inter_agent_communication_metadata".split())
CODEX_EVENTS = frozenset("token_count raw_response_completed item_completed".split())
_KNOWN_ROWS = {"claude": CLAUDE_TYPES, "codex": CODEX_TYPES | {
    "event_msg", "message", "reasoning", "function_call", "function_call_output"}}  # the last four: logs of early 2025
_TOKEN_KEY = re.compile(r"tokens?$", re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,39}")
_VERSION = re.compile(r"\d[A-Za-z0-9.+-]{0,30}")


def token_problems(usage: dict[str, Any], fields: Iterable[str], optional: Iterable[str] = ()) -> list[tuple[str, str]]:
    """[(field, problem)] for the fields a request must have as whole numbers, and those it may leave out."""
    return ([(k, MISSING if usage.get(k) is None else NOT_A_NUMBER) for k in fields if type(usage.get(k)) is not int]
            + [(k, NOT_A_NUMBER) for k in optional if type(usage.get(k, 0)) not in (int, type(None))])


def has_token_counts(obj: Any, depth: int = 4, inside: bool = False) -> bool:
    """Is there a positive number under a key such as `output_tokens`, or anywhere below `tokens`?"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            named = inside or (bool(_TOKEN_KEY.search(k)) and "max" not in k.lower())
            if (named and type(v) is int and v > 0) or (depth > 0 and has_token_counts(v, depth - 1, named)):
                return True
        return False
    return isinstance(obj, list) and depth > 0 and any(has_token_counts(v, depth - 1, inside) for v in obj[:50])


def nothing_known(agent: str, lines: Iterable[str]) -> bool:
    """Are there objects in these lines of a log, but not one of a kind that a log of `agent` has? An unknown type with
    token counts is named by the reader itself."""
    seen = False
    for line in lines:
        try:
            d = json.loads(line)
        except (ValueError, RecursionError):
            continue  # an empty or a damaged line
        if isinstance(d, dict):
            seen, kind = True, d.get("type")
            if agent == "antigravity":
                known = "step_index" in d
            else:
                known = "record_type" in d or not isinstance(kind, (str, type(None))) or kind in _KNOWN_ROWS[agent]
            if known or (kind is not None and has_token_counts(d)):
                return False
    return seen


def note(issues: dict[str, int], version: Any, field: Any, problem: str) -> None:
    ver = version if isinstance(version, str) and _VERSION.fullmatch(version) else ""
    name = field if isinstance(field, str) and _NAME.fullmatch(field) else HIDDEN
    key = f"{ver}|{name}|{problem}"
    issues[key] = issues.get(key, 0) + 1


def finish(records: list[SessionRecord], unread: Optional[dict[str, int]] = None,
           **blank: Any) -> list[SessionRecord]:
    """Attach the unknown record types and take unreadable records out of the measured ones. `blank` describes the
    record that stands for a transcript in which nothing else could be read."""
    if unread:
        if not records:
            records = [SessionRecord(status=NOT_READ, bucket_fidelity="unexposed", **blank)]
        for k, n in unread.items():
            records[-1].format_issues[k] = records[-1].format_issues.get(k, 0) + n
    for r in records:
        if any(k.rsplit("|", 1)[-1] not in _KEEP_MEASURED for k in r.format_issues):
            r.status, r.bucket_fidelity = NOT_READ, "unexposed"
    return records


def format_warnings(sessions: Iterable[SessionRecord]) -> list[dict[str, Any]]:
    records: Counter[tuple[str, str]] = Counter()
    lost: dict[tuple[str, str], set[str]] = {}
    for s in sessions:
        for k, n in s.format_issues.items():
            records[s.provider, k] += n
            lost.setdefault((s.provider, k), set()).update([s.session_id] if s.status != "MEASURED" else [])
    out = []
    for (agent, k), n in sorted(records.items()):
        version, field, problem = k.split("|")
        out.append({"agent": agent, "version": version or None, "field": field, "problem": problem, "records": n,
                    "sessions_not_measured": len(lost[agent, k])})
    return out


def background_requests(sessions: Iterable[SessionRecord]) -> Optional[dict[str, Any]]:
    """What Claude Code's own sum has beyond the requests in the logs, up to the last sum of each session. It is kept
    apart from the totals. A sub-agent's log has the session id of its parent, and its requests are in that sum too."""
    logs: dict[str, list[SessionRecord]] = {}
    for s in sessions:
        if s.provider == "claude" and s.host_tag is None:
            logs.setdefault(s.session_id, []).append(s)
    if not logs:
        return None
    by_model: dict[str, list[int]] = {}
    known = unknown = after = 0
    for recs in logs.values():
        sums = [r.own_sum for r in recs if r.own_sum]
        subs = [r for r in recs if r.is_sidechain]
        if (len(sums) != 1 or sums[0]["rest"] is None or any(r.status != "MEASURED" for r in recs)
                or any(r.first_request_epoch <= sums[0]["at"] < r.epoch_sec for r in subs)):
            unknown += 1
            continue
        known += 1
        after += sums[0]["after"]
        rest = {m: list(row) for m, row in sums[0]["rest"].items()}
        for r in subs:
            if r.epoch_sec > sums[0]["at"]:
                after += r.request_count
                continue
            b, row = r.buckets, rest.setdefault(r.model.split("[")[0], [0] * 4)
            row[:] = [a - n for a, n in zip(row, (b.uncached_input, b.cache_write, b.cached_read, b.generated_output))]
        for m, row in rest.items():
            by_model[m] = [a + max(0, n) for a, n in zip(by_model.get(m, [0] * 4), row)]
    by_model = {m: row for m, row in sorted(by_model.items()) if any(row)}
    costs = [c for c in (TokenBuckets(*row).estimate_cost_usd(m) for m, row in by_model.items()) if c is not None]
    return {"basis": "claude_code_own_sum_minus_requests", "sessions": known, "sessions_unknown": unknown,
            "requests_after": after, "tokens": sum(map(sum, by_model.values())),
            "est_cost_usd": round(sum(costs), 2) if costs else None,
            "by_model": {m: dict(zip(("uncached_input", "cache_write", "cached_read", "generated_output"), row))
                         for m, row in by_model.items()}}


def background_text(b: dict[str, Any]) -> str:
    def n(count: int, word: str) -> str:
        return f"{count:,} {word}{'' if count == 1 else 's'}"
    cost = "" if b["est_cost_usd"] is None else f", est. ${b['est_cost_usd']:,.2f}"
    return (f"Claude background requests, from Claude Code's own sum: {b['tokens']:,} tokens{cost}"
            f" in {n(b['sessions'], 'session')}; not in the totals; unknown for {n(b['sessions_unknown'], 'session')}"
            f" without a usable sum and for {n(b['requests_after'], 'request')} after the last one")


def unsplit_text(buckets: dict[str, Any]) -> str:
    n = buckets.get("cache_write_unsplit")
    return f"Claude cache writes without a duration in the log: {n:,} tokens, priced at the 5-minute rate" if n else ""


def warning_text(w: dict[str, Any]) -> str:
    who = f"{w['agent']} {w['version'] or '(version unknown)'}"
    lost = f"{w['sessions_not_measured']:,} sessions not measured and left out of all totals"
    if w["problem"] == UNKNOWN_TYPE:
        what = f"record type {w['field']} has token counts and is not read ({w['records']:,} records)"
        return f"{who}: {what}; " + (lost if w["sessions_not_measured"] else "totals may be too low")
    if w["problem"] == NOTHING_KNOWN:
        n = f"{w['records']:,}"
        return (f"{who}: {n} log file{'' if n == '1' else 's'} with no record of a kind that this version knows, probably a new "
                "format; what was used there is missing from all totals. A newer TokenBlame may read it")
    return f"{who}: token field {w['field']} is {w['problem']} in {w['records']:,} records; {lost}"
