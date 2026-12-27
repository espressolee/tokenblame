"""Notices when an agent's log no longer has the token fields we read, so that a total never drops without a word.

A request whose token fields are missing or are not whole numbers makes its record (session, model, day) `NOT_READ`:
it is left out of every total and named in `totals.format_warnings`. An unknown record type that carries token counts
is named too; the requests that could be read stay measured, because vendors add such records beside the old ones.

One odd value never stops a build: every reader takes a line through `loads` and checks the fields it uses with
`unusable`. A line with a value that cannot be what the field is for is left out, counted and named."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import json
import re
from typing import Any, Iterable, Optional

from tokenblame.schema import SessionRecord, TokenBuckets

NOT_READ = "FORMAT_NOT_READ"
MISSING, NOT_A_NUMBER, UNKNOWN_TYPE = "missing", "not a number", "unknown record type"
NEGATIVE, TOO_LARGE, ODD = "negative", "too large", "not usable"
UNREADABLE, SOURCE_MISMATCH = "unreadable", "differs from database"
INCOMPLETE_CHAIN, OUTSIDE_LINK, READ_ERROR = "incomplete chain", "link outside session folder", "could not be read"
SPLIT_UNKNOWN, ELSEWHERE, TOTAL_LARGER = "cache split unknown", "may be in another log", "larger than its parts"
NOTHING_KNOWN = "nothing recognised"  # a whole log with something in it, but no row of a kind that we know
_KEEP_MEASURED = frozenset((UNKNOWN_TYPE, SOURCE_MISMATCH, INCOMPLETE_CHAIN, OUTSIDE_LINK, READ_ERROR, TOTAL_LARGER, ODD,
                            NOTHING_KNOWN))
_NAMES_TOKENS = frozenset((SPLIT_UNKNOWN, ELSEWHERE))  # readable counts, left out for another reason: say how many
PROBLEMS = _KEEP_MEASURED | _NAMES_TOKENS | {MISSING, NOT_A_NUMBER, NEGATIVE, TOO_LARGE, UNREADABLE}
HIDDEN = "(name not shown)"
LOG_FILE, WHOLE_LINE = "log", "line"  # the field names that stand for a whole log file and for a whole line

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
COPILOT_TYPES = frozenset((
    "session.start session.shutdown session.usage_record session.usage_checkpoint session.context_changed "
    "session.model_change session.info session.error session.auto_mode_resolved session.tool_baseline "
    "session.permissions_changed session.journal_link session.compaction_start session.compaction_complete "
    "session.resume session.task_complete assistant.message assistant.turn_start assistant.turn_end "
    "assistant.usage assistant.reasoning user.message system.message tool.execution_start "
    "tool.execution_complete tool.execution_progress hook.start hook.end instruction.update "
    "permission.requested permission.completed abort").split())
OPENCODE_PART_TYPES = frozenset((
    "text reasoning tool step-start step-finish file snapshot patch agent retry compaction subtask").split())
QWEN_CHAT_TYPES = frozenset(("user", "assistant", "tool_result", "system"))
_KNOWN_ROWS = {"claude": CLAUDE_TYPES, "copilot": COPILOT_TYPES, "qwen": QWEN_CHAT_TYPES, "codex": CODEX_TYPES | {
    "event_msg", "message", "reasoning", "function_call", "function_call_output"}}  # the last four: logs of early 2025
UNRECORDED_BUCKETS_BY_PROVIDER: dict[str, tuple[tuple[str, str], ...]] = {
    "qwen": (("cache_write", "Qwen Code logs do not record cache writes (on Anthropic paths they are folded into uncached input)"),),
    "goose": (("reasoning_output", "it is meant to be part of the output, which is counted"),),
    "cline": (("reasoning_output", "part of the counted output up to CLI 3.0.65, missing from it in later versions"),),
}
_TOKEN_KEY = re.compile(r"tokens?$", re.IGNORECASE)
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_VERSION = re.compile(r"\d[A-Za-z0-9.+-]{0,30}")


MAX_COUNT = 2**40  # tokens of one request or session; thousands of them still add up to less than 2**53
MAX_TEXT = 4096    # characters of an id, a model name or a path
MAX_DEPTH = 200    # levels of one line; what reads it further on is recursive
HALF_CHARACTER = "\ufffe"  # stands for half an emoji: it is no character, but unlike the half it can be written to a file
_HALF = re.compile("[\ud800-\udfff]")
_BAD_TEXT = re.compile("[\0\ufffe\ud800-\udfff]")
_LAST_TIME = 32503680000.0  # the year 3000


class OddLine(ValueError):
    """Damaged, nested too deeply or with a number of thousands of digits."""


class LastLine(str):
    """What stands after the last line end of a log: often the first part of a line that is still being written."""


def loads_line(line: str) -> Any:
    """`loads` for a whole line of a log. One that is not JSON is a damaged one, unless it is the last or empty."""
    try:
        return loads(line)
    except json.JSONDecodeError:
        if isinstance(line, LastLine) or not line.strip():
            raise
        raise OddLine("not JSON") from None


def loads(text: str) -> Any:
    """`json.loads` for every text from a log. What is no JSON raises JSONDecodeError, as always; what Python or a later
    step could not take raises OddLine."""
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        raise
    except (RecursionError, ValueError) as exc:
        raise OddLine(type(exc).__name__) from None
    if text.count("[") + text.count("{") > MAX_DEPTH:
        level = [obj]
        for _ in range(MAX_DEPTH):
            level = [v for x in level for v in (x.values() if isinstance(x, dict) else x if isinstance(x, list) else ())
                     if isinstance(v, (dict, list))]
            if not level:
                break
        else:
            raise OddLine("nested too deeply")
    return _whole_text(obj) if "\\ud" in text or "\\uD" in text else obj


def _whole_text(v: Any) -> Any:
    if isinstance(v, str):
        return _HALF.sub(HALF_CHARACTER, v)
    if isinstance(v, list):
        return [_whole_text(x) for x in v]
    return {_whole_text(k): _whole_text(x) for k, x in v.items()} if isinstance(v, dict) else v


def moment(ts: Any) -> Optional[dt.datetime]:
    """The time in UTC of an ISO text (without a zone: UTC) or of a number of seconds or milliseconds since 1970; None
    for anything else and for a time before 1970 or after the year 3000."""
    try:
        if isinstance(ts, str):
            s = ts.strip()
            d = dt.datetime.fromisoformat(s[:-1] + "+00:00" if s.endswith("Z") else s)
            d = d.replace(tzinfo=dt.timezone.utc) if d.tzinfo is None else d
        elif type(ts) in (int, float):
            d = dt.datetime.fromtimestamp(ts / 1000.0 if ts > 1e12 else float(ts), tz=dt.timezone.utc)
        else:
            return None
        return d if 0 <= d.timestamp() < _LAST_TIME else None
    except (ValueError, OverflowError, OSError):
        return None


def count_problem(v: Any) -> Optional[str]:
    return NOT_A_NUMBER if type(v) is not int else NEGATIVE if v < 0 else TOO_LARGE if v > MAX_COUNT else None


def token_problems(usage: dict[str, Any], fields: Iterable[str], optional: Iterable[str] = ()) -> list[tuple[str, str]]:
    """[(field, problem)] for the fields a request must have as whole numbers, and those it may leave out."""
    out = [(k, MISSING if usage.get(k) is None else count_problem(usage[k])) for k in fields]
    out += [(k, count_problem(usage[k])) for k in optional if usage.get(k) is not None]
    return [(k, p) for k, p in out if p]


# What a reader expects of a field: a name (id, model, folder), any text, a name or whole number, a time, a token count
# or yes/no. A dict is an object with such fields ("*": all of them); a list holds one shape for each object in a list;
# ANY after it allows a text instead.
NAME, TEXT, KEY, TIME, COUNT, FLAG, ANY = "name", "text", "key", "time", "count", "flag", "any"


def odd_field(obj: dict[str, Any], shape: dict[str, Any], above: str = "") -> Optional[str]:
    """The first field of `shape` in `obj` whose value cannot be used; None when all can. One that is missing or null, or
    an empty name, text or time, is no problem here: optional fields often are."""
    anything = shape.get("*")
    for key, kind in shape.items() if anything is None else [(k, anything) for k in obj]:
        if anything is not None and _bad_name(key):
            return above[:-1]
        v = obj.get(key)
        if v is None or (v == "" and kind in (NAME, TEXT, KEY, TIME)):
            continue
        name = above + key if anything is None else above[:-1]
        if kind is NAME:
            bad = _bad_name(v)
        elif kind is TEXT:
            bad = type(v) is not str
        elif kind is KEY:
            bad = type(v) is not int and _bad_name(v)
        elif kind is TIME:
            bad = moment(v) is None
        elif kind is COUNT:
            bad = count_problem(v) is not None
        elif kind is FLAG:
            bad = type(v) not in (bool, int)
        elif isinstance(kind, dict):
            deeper = odd_field(v, kind, name + ".") if isinstance(v, dict) else name
            if deeper:
                return deeper
            continue
        else:
            if isinstance(v, list):
                deeper = next((f for x in v if isinstance(x, dict) and (f := odd_field(x, kind[0], name + "."))), None)
                if deeper:
                    return deeper
            bad = not isinstance(v, list) and not (ANY in kind and isinstance(v, str))
        if bad:
            return name
    return None


def _bad_name(v: Any) -> bool:
    return type(v) is not str or len(v) > MAX_TEXT or bool(_BAD_TEXT.search(v))


def unusable(obj: dict[str, Any], shape: dict[str, Any], issues: dict[str, int], version: Any = None) -> bool:
    """Is there a value in `obj` that cannot be used? Then it is noted, and the caller leaves the record out."""
    field = odd_field(obj, shape)
    if field:
        note(issues, version, field, ODD)
    return field is not None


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
    """Are there objects in these lines of a log, but not one of a kind that a log of `agent` has? An odd type and an
    unknown one with token counts are named by the reader itself."""
    seen = False
    for line in lines:
        try:
            d = loads(line)
        except ValueError:
            continue  # an empty or a damaged line; the reader names those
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
    tokens: Counter[tuple[str, str]] = Counter()
    for s in sessions:
        for k, n in s.format_issues.items():
            records[s.provider, k] += n
            tokens[s.provider, k] += s.buckets.total_measured_tokens
            lost.setdefault((s.provider, k), set()).update([s.session_id] if s.status != "MEASURED" else [])
    out = []
    for (agent, k), n in sorted(records.items()):
        version, field, problem = k.split("|")
        out.append({"agent": agent, "version": version or None, "field": field, "problem": problem, "records": n,
                    "sessions_not_measured": len(lost[agent, k]),
                    **({"tokens": tokens[agent, k]} if problem in _NAMES_TOKENS else {})})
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


def unrecorded_buckets(sessions: Iterable[SessionRecord]) -> list[dict[str, Any]]:
    """Buckets a provider never records in its logs, so reports state 'not recorded' instead of measured 0."""
    by_prov: dict[str, set[str]] = {}
    for s in sessions:
        if s.status == "MEASURED" and s.provider in UNRECORDED_BUCKETS_BY_PROVIDER:
            by_prov.setdefault(s.provider, set()).add(s.session_id)
    out = []
    for prov, sids in sorted(by_prov.items()):
        for bucket, note_s in UNRECORDED_BUCKETS_BY_PROVIDER[prov]:
            out.append({"agent": prov, "bucket": bucket, "sessions": len(sids), "note": note_s})
    return out


def unrecorded_text(u: dict[str, Any]) -> str:
    n = int(u.get("sessions") or 0)
    if u["bucket"] == "reasoning_output":
        return f"{u['agent']}: {u['bucket']} is not recorded in its logs ({n:,} session{'' if n == 1 else 's'}); {u['note']}"
    return (f"{u['agent']}: {u['bucket']} is not recorded in its logs ({n:,} "
            f"session{'' if n == 1 else 's'}); counted as 0 in totals and in exported ledger files, not measured")


_LIMITS = "see 'Known limits of the newer readers' in docs/advanced.md"


def warning_text(w: dict[str, Any]) -> str:
    who, field, n = f"{w['agent']} {w['version'] or '(version unknown)'}", w["field"], f"{w['records']:,}"
    lost = f"{w['sessions_not_measured']:,} sessions not measured and left out of all totals"
    if w["problem"] == UNKNOWN_TYPE:
        what = f"record type {field} has token counts and is not read ({n} records)"
        return f"changed log format, {who}: {what}; " + (lost if w["sessions_not_measured"] else "totals may be too low")
    if w["problem"] == UNREADABLE:
        return (f"{who}: the store ({field}) or a folder above it could not be read, for example no permission, locked or "
                f"damaged; sessions and calls that are only there are missing from all totals. Check it and build again, or ignore "
                f"this if you do not use {w['agent']}")
    if w["problem"] == SOURCE_MISMATCH:
        if w["sessions_not_measured"]:
            return f"{who}: {field} and the other records of a session do not agree (sessions: {n}); {lost}"
        kept = ("the shutdown summary and the single calls do not agree", "the calls count, and a summary is added only "
                "where the database seems to hold none of its calls") if field == "session.shutdown" else (
                "the event files and the database do not agree", "calls in both count once and calls in one of them are "
                "added, but where each has calls that the other lacks only the larger one counts")
        return f"{who}: {kept[0]} ({field}; sessions: {n}); {kept[1]}. The total can be right, too low or too high: {_LIMITS}"
    if w["problem"] == INCOMPLETE_CHAIN:
        return (f"{who}: event files are incomplete, an older one named in {field} is missing or cannot be opened "
                f"(sessions: {n}); calls that are only there are missing from all totals") + (
                f"; {lost}" if w["sessions_not_measured"] else "")
    if w["problem"] == OUTSIDE_LINK:
        return (f"{who}: an event file lies outside its session folder, through a link or {field}, and is not read "
                f"(sessions: {n}); calls that are only there are missing from all totals") + (
                f"; {lost}" if w["sessions_not_measured"] else "")
    if w["problem"] == ODD:
        cause = ("a line is damaged, nested too deeply or has a number that is too long" if field == WHOLE_LINE else
                 f"the value of {field} cannot be used (wrong type, damaged or out of range)")
        return (f"{who}: {n} unreadable record{'' if n == '1' else 's'} left out, because {cause}; the tokens in "
                f"{'it' if n == '1' else 'them'} are missing from all totals")
    if w["problem"] == NOTHING_KNOWN:
        return (f"{who}: {n} log file{'' if n == '1' else 's'} with no record of a kind that this version knows, probably a new "
                "format; what was used there is missing from all totals. A newer TokenBlame may read it")
    if w["problem"] == READ_ERROR and field == LOG_FILE:
        return (f"{who}: {n} log file{'' if n == '1' else 's'} could not be read (no permission, damaged, or not a regular file); calls that are only "
                "there are missing from all totals. Check them and build again")
    if w["problem"] == READ_ERROR:
        return (f"{who}: {field} or an older part of it could not be read (sessions: {n}); calls that are only there are "
                "missing from all totals. Check the permissions and build again") + (
                f"; {lost}" if w["sessions_not_measured"] else "")
    if w["problem"] == SPLIT_UNKNOWN:
        return (f"{who}: {n} records with at least {w['tokens']:,} tokens are left out of all totals, because it is not "
                f"known how much of their input came from the cache ({field}; sessions: {w['sessions_not_measured']:,}): {_LIMITS}")
    if w["problem"] == ELSEWHERE:
        why = ("the session was or may have been imported" if field == "import" else
               "the session's provider starts another command-line agent")
        return (f"{who}: {n} records with at least {w['tokens']:,} tokens may already be counted from the log of "
                f"another agent, because {why} (sessions: {w['sessions_not_measured']:,}); they are left out of all totals: {_LIMITS}")
    if w["problem"] == TOTAL_LARGER:
        return (f"{who}: {field} is larger than input plus output in {n} records; input and output are counted, so the total "
                f"may be too low by the difference: {_LIMITS}")
    return (f"changed log format or empty database, {who}: field or table {field} is {w['problem']} in {n} records; {lost} "
            "(a whole database counts as 1). A newer TokenBlame may read it")
