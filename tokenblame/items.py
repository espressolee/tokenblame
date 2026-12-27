"""Per-work-item token and API-equivalent cost attribution (`tokenblame items`).

# does: split Claude Code / Codex transcripts at worker dispatch preambles and sum each segment per work item
# inputs: ~/.claude/projects/**/*.jsonl, ~/.codex/sessions/**/rollout-*.jsonl, item-list JSON (file or command)
# outputs: `tokenblame items` table / JSON (exact, heuristic and unattributed buckets, with the method per row)
# test: python3 -I -B -m unittest tests/test_items_378.py
# cadence: on-demand CLI (`tokenblame items --days 7`)

Join key (exact): a dispatched worker's own preamble arrives as a *user text* message (never a tool result) that
states `Your <tool> session ID is: <S>` as a plain line (not fenced or quoted) among its opening lines and carries
the worker's own command template `--from <S> ... --task-id task_… --dispatch-id ctx_…`. The transcript's first
such preamble binds it to <S>; later preambles for <S> open follow-up segments, and any other preamble-like
message opens an ambiguous (unattributed) segment. Every request after a preamble, up to the next one, belongs to
that dispatch. Item-list JSON (`--items-json` or `TOKENBLAME_ITEMS_COMMAND`) links dispatch ids (`ref` and the
chain's `latest`) to item numbers; `TOKENBLAME_DISPATCH_PARENT_COMMAND` optionally resolves a dispatch's
`followUpOf` (only). Segment tokens are exact differences of the stock parsers run on file prefixes (`max_lines`),
over the union of keys, so pricing, dedup and fork-replay handling are the same as `tokenblame build`; a request
revised after a later preamble is withheld from every dispatch (`revised_across_boundary`).

Sub-agent transcripts inherit their root session's dispatch: exactly (`parent_link`) when the root has one dispatch,
otherwise by start time (`parent_time`, heuristic, never counted as exact).
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from tokenblame import log_format
from tokenblame.config import control_plane_paths, matches_path_pattern
from tokenblame.harvesters import (
    _CLAUDE_LINE,
    _CODEX_LINE,
    _CODEX_PAYLOAD,
    _FORK_REPLAY_WINDOW_S,
    _codex_rollout_files,
    _iso_epoch,
    iter_jsonl_lines,
    claude_answer_key,
    claude_has_tokens,
    parse_claude_jsonl,
    parse_codex_rollout,
)
from tokenblame.schema import resolve_local_tz

SCHEMA = "tokenblame-items/1.0"
# "Your <one word> session ID is: <S>" as a whole line; "Your coordinator's ... session ID" never matches.
_SID_LINE_RE = re.compile(r"^Your (?:\w+ )?session ID is: (\S{8,96})\s*$")
_SID_ANY_RE = re.compile(r"Your (?:\w+ )?session ID is: (\S{8,96})")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_HARNESS_PREFIXES = ("# AGENTS.md instructions", "<environment_context>", "<user_instructions>",
                     "<permissions instructions>", "<local-command-", "<command-name>")
# A harness block consists wholly of harness elements (an `AGENTS.md` title line may precede its <INSTRUCTIONS>);
# whitespace is the only thing allowed between or around them.
_HARNESS_ELEMENT_RE = re.compile(
    r"<(environment_context|user_instructions|permissions instructions|INSTRUCTIONS|local-command-[\w-]+|"
    r"command-[\w-]+)>.*?</\1>\s*", re.DOTALL)
_AGENTS_TITLE_RE = re.compile(r"# AGENTS\.md instructions[^\n]*\n\s*(?=<INSTRUCTIONS>)")
# A header-shaped opening whose first line is not the dispatch header (a reworded header): it is not a quotation
# mark, markup, list or bracketed note, and only `Your ...` lines follow it up to the session line.
_NOT_PROSE_START_RE = re.compile(r"^\s*(```|~~~|<|>|\||#|\[|[\"'`\u201c\u201d\u2018\u2019\u00ab\u00bb])")
# The dispatch header that opens a worker's prompt, then only "Your ..." lines up to its session-ID line.
_WORKER_HEADER_RE = re.compile(r"^You are working inside [^\n]{1,80}\. You are a dispatched worker\.\s*$")
_HEADER_FIELD_RE = re.compile(r"^Your [^\n]+$")
_TEMPLATE_RE = re.compile(r"--from (\S{8,96}) [^\n]*?--task-id (task_[0-9A-Za-z]+) --dispatch-id (ctx_[0-9A-Za-z]+)")
_HEADER_LINES = 12  # a worker's own session-ID line sits in the preamble's opening lines
AMBIGUOUS = "?ambiguous"  # segment label: a preamble-like message that names several sessions or dispatches
_BUCKETS = ("uncached_input", "cache_write", "cache_read", "generated_output")
COVERED_PROVIDERS = ("claude", "codex")
UNATTRIBUTED_REASONS = {
    "pre_dispatch": "worker transcript lines before its first dispatch preamble",
    "dispatch_unlinked": "dispatch preamble found, but no item links that dispatch id (or its followUpOf chain)",
    "dispatch_multi_item": "dispatch id is linked from more than one item",
    "control_plane": "coordinator / bot session under TOKENBLAME_CONTROL_PLANE_PATHS",
    "no_dispatch": "session with no worker dispatch preamble (interactive, automation, or other)",
    "preamble_ambiguous": "after a preamble-like message that cannot bind: it is not the transcript's first user "
                          "message (or a same-session follow-up), it is quoted or nested, it names more than one "
                          "session or dispatch, or a session other than the one the first message bound",
    "revised_across_boundary": "a request whose usage was rewritten after a later dispatch preamble (ownership "
                               "withheld), or a segment delta that does not add up",
}


def preamble_binding(text: str) -> tuple[str, Optional[str], Optional[str]]:
    """Classify one user text block.

    ("dispatch", session, dispatch id): the text *opens* with a worker preamble. Its first non-blank line is the
    dispatch header (`You are working inside <X>. You are a dispatched worker.`), followed only by `Your ...` lines
    up to the plain `Your <tool> session ID is: <S>` line, within the first 12 lines. Any other text before it
    (an instruction, a quotation mark, markup) means the preamble is quoted or pasted, not the prompt itself.
    The command templates (a real preamble keeps them in a fenced shell block) may sit anywhere; only those whose
    `--from` is <S> are read. ("reworded", session, dispatch id): the same header shape, but its first line is a
    plain sentence other than the dispatch header (a changed header): a dispatch is recognisable, its header is not.
    ("ambiguous", None, None): more than one session or dispatch at top level.
    ("quoted", None, None): a session-ID line with its own template exists, but not as the text's opening (quoted,
    nested or pasted later). ("none", None, None): no preamble at all."""
    none = ("none", None, None)
    if not isinstance(text, str) or "--dispatch-id" not in text:
        return none
    templates = _TEMPLATE_RE.findall(text)
    if not set(_SID_ANY_RE.findall(text)) & {f for f, _t, _c in templates}:
        return none
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.strip()), len(lines))
    opening: Optional[str] = None
    exact_header = start < len(lines) and bool(_WORKER_HEADER_RE.match(lines[start]))
    if exact_header or (start < len(lines) and not _NOT_PROSE_START_RE.match(lines[start])):
        for i in range(start + 1, min(len(lines), start + _HEADER_LINES)):
            m = _SID_LINE_RE.match(lines[i])
            if m:
                opening = m.group(1)
                break
            if not _HEADER_FIELD_RE.match(lines[i]):
                break  # anything but a header field before the session line: not the prompt's own header
    if opening is None:
        return ("quoted", None, None)
    sids: list[str] = [opening]
    fenced = False
    for ln in lines:
        if _FENCE_RE.match(ln):
            fenced = not fenced
            continue
        if fenced or ln.lstrip().startswith(">"):
            continue
        m = _SID_LINE_RE.match(ln)
        if m and m.group(1) not in sids:
            sids.append(m.group(1))
    ctxs: list[str] = []
    for from_sid, _task, ctx in templates:
        if from_sid == opening and ctx not in ctxs:
            ctxs.append(ctx)
    if not ctxs:
        return none  # the opening session issues no dispatch template: e.g. another worker's command quoted
    if len(sids) > 1 or len(ctxs) > 1:
        return ("ambiguous", None, None)
    return ("dispatch" if exact_header else "reworded", opening, ctxs[0])


def _is_harness_context(texts: list[str]) -> bool:
    """A user-role message the agent harness injects before the first prompt (Codex `AGENTS.md` instructions,
    environment context), not a message anyone sent."""
    return all(_is_harness_block(t) for t in texts if t.strip())


def _is_harness_block(text: str) -> bool:
    """A harness-injected block that consists wholly of complete harness elements, so ordinary text before,
    between or after them (an instruction, a request) is never skipped."""
    s = text.strip()
    m = _AGENTS_TITLE_RE.match(s)
    if m:
        s = s[m.end():]
    elif not s.startswith(_HARNESS_PREFIXES):
        return False  # the block must open with a known harness element (never wider than the prefix list)
    if not s:
        return False
    pos = 0
    while pos < len(s):
        m = _HARNESS_ELEMENT_RE.match(s, pos)
        if not m:
            return False
        pos = m.end()
    return True


def preamble_dispatches(text: str) -> list[str]:
    """[dispatch id] when `text` is a worker's own preamble (see `preamble_binding`), else []."""
    kind, _sid, ctx = preamble_binding(text)
    return [ctx] if kind == "dispatch" and ctx else []


def _claude_user_texts(d: dict[str, Any]) -> list[str]:
    if d.get("type") != "user":
        return []
    msg = d.get("message")
    if not isinstance(msg, dict) or msg.get("role", "user") != "user":
        return []
    c = msg.get("content")
    if isinstance(c, str):
        return [c]
    if isinstance(c, list):
        return [b["text"] for b in c if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
    return []


def _codex_user_texts(d: dict[str, Any]) -> list[str]:
    p = d.get("payload")
    if d.get("type") != "response_item" or not isinstance(p, dict):
        return []
    if p.get("type") != "message" or p.get("role") != "user":
        return []
    c = p.get("content")
    return [b["text"] for b in c if isinstance(b, dict) and isinstance(b.get("text"), str)] if isinstance(c, list) else []


def scan_file(path: Path, provider: str) -> dict[str, Any]:
    """Dispatch boundaries [(line_idx, dispatch_id or AMBIGUOUS, epoch)], first timestamp, Codex session metadata.

    Only the transcript's first user message (after harness-injected context) can bind it: when that message opens
    with a worker preamble, its session id is bound and its dispatch starts a segment. A later message opens a new
    segment only when it opens with a preamble for that same session (a follow-up dispatch to the same worker).
    Every other preamble-like message opens an AMBIGUOUS segment, booked as unattributed: a first message that
    quotes or nests a preamble or names several sessions or dispatches, any preamble after a first message that did
    not bind, and a later preamble naming another session or several dispatches. A quotation inside an already
    bound worker's later message changes nothing."""
    info: dict[str, Any] = {"boundaries": [], "first_ep": 0.0, "session_id": None, "cwd": None,
                            "parent_id": None, "is_sub": False, "bound_session": None}
    fork_ts: Optional[float] = None
    texts_of = _claude_user_texts if provider == "claude" else _codex_user_texts
    first_seen = False
    try:
        for idx, line in enumerate(iter_jsonl_lines(path)):
            if not info["first_ep"] and '"timestamp"' in line:
                m = re.search(r'"timestamp"\s*:\s*"([^"]+)"', line)
                if m:
                    info["first_ep"] = _iso_epoch(m.group(1))
            is_meta = provider == "codex" and idx < 3 and '"session_meta"' in line
            if not is_meta and "--dispatch-id" not in line and (first_seen or '"user"' not in line):
                continue
            try:
                d = log_format.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict) or log_format.odd_field(d, _CLAUDE_LINE if provider == "claude" else _CODEX_LINE):
                continue
            if is_meta and d.get("type") == "session_meta" and isinstance(d.get("payload"), dict):
                p = d["payload"]
                if log_format.odd_field(p, _CODEX_PAYLOAD["session_meta"]):
                    continue
                info["session_id"] = info["session_id"] or p.get("id")
                info["cwd"] = info["cwd"] or p.get("cwd")
                src = p.get("source")
                sub = src.get("subagent") if isinstance(src, dict) else None
                if isinstance(sub, dict):
                    info["is_sub"] = True
                    spawn = sub.get("thread_spawn")
                    if isinstance(spawn, dict) and spawn.get("parent_thread_id"):
                        info["parent_id"] = str(spawn["parent_thread_id"])
                if idx == 0 and p.get("forked_from_id"):
                    fork_ts = _iso_epoch(d.get("timestamp")) or None
                continue
            ep = _iso_epoch(d.get("timestamp"))
            if fork_ts is not None and ep and ep - fork_ts <= _FORK_REPLAY_WINDOW_S:
                continue  # the parent's replayed history: its preambles belong to the parent
            if provider == "claude" and info["cwd"] is None and d.get("cwd") and "--dispatch-id" in line:
                info["cwd"] = d.get("cwd")  # as in round 1: the first line that mentions a dispatch
            texts = [t for t in texts_of(d) if t.strip()]
            if not texts or (provider == "claude" and d.get("isMeta")):
                continue
            is_first = False
            if not first_seen:
                if _is_harness_context(texts):
                    continue
                first_seen = is_first = True
            # Only the message's first non-harness text block can open it; a preamble in any later block is nested.
            kinds = [preamble_binding(t) for t in texts]
            open_i = next((i for i, t in enumerate(texts) if not _is_harness_block(t)), 0)
            opening = kinds[open_i]
            nested = any(k[0] != "none" for i, k in enumerate(kinds) if i != open_i)
            if opening[0] == "none" and not nested:
                continue
            single = opening if opening[0] == "dispatch" and not nested else None
            label: Optional[str] = AMBIGUOUS
            if is_first and single is not None:
                info["bound_session"], label = single[1], str(single[2])
            elif info["bound_session"] is not None and opening[0] in ("none", "quoted"):
                label = None  # a quotation inside a bound worker's chat: ownership stays
            elif info["bound_session"] is not None and single is not None and single[1] == info["bound_session"]:
                label = str(single[2])
            elif (info["bound_session"] is not None and opening[0] == "reworded" and not nested
                  and opening[1] == info["bound_session"] and info["boundaries"]
                  and info["boundaries"][-1][1] == opening[2]):
                label = None  # a reworded header for the dispatch already running: nothing changes
            # Otherwise (e.g. a reworded header naming a different dispatch) the segment is AMBIGUOUS: a dispatch is
            # recognisable but its header is not the prompt's own, so neither owner is charged.
            if label is not None:
                info["boundaries"].append((idx, label, ep))
    except OSError:
        pass
    return info


def _parse(path: Path, provider: str, max_lines: Optional[int], skip: Optional[set[int]] = None) -> list[Any]:
    if provider == "claude":
        return parse_claude_jsonl(path, max_lines=max_lines, skip_lines=skip or None)
    return parse_codex_rollout(path, max_lines=max_lines)


def _claude_cross_boundary_lines(path: Path, cut_idxs: list[int]) -> tuple[set[int], set[int]]:
    """(crossing, idle) usage line indexes, by the parser's answer keys (`claude_answer_key`).

    crossing: every line of an answer whose counting lines fall in more than one segment: the stock parser keeps the
    last copy, so subtracting prefixes would move that answer between dispatches. idle: all-zero lines of a request
    that has tokens; they change no row in the full parse but would show up as one in a prefix parse."""
    answers: dict[Any, dict[str, Any]] = {}
    lines: dict[Any, list[tuple[int, Any, str, bool, bool]]] = {}  # requestId -> (idx, key, model, tokens, has id)
    for idx, line in enumerate(iter_jsonl_lines(path)):
        if '"usage"' not in line:
            continue
        try:
            d = log_format.loads(line)
        except ValueError:
            continue
        msg = d.get("message") if isinstance(d, dict) else None
        if not isinstance(msg, dict) or log_format.odd_field(d, _CLAUDE_LINE):
            continue
        model, usage = msg.get("model"), msg.get("usage")
        if not model or model == "<synthetic>" or not isinstance(usage, dict):
            continue
        rid = d.get("requestId") or msg.get("id") or f"line-{idx}"
        key = claude_answer_key(answers, rid, msg.get("id"))
        lines.setdefault(rid, []).append((idx, key, model, claude_has_tokens(usage), bool(msg.get("id"))))
    crossing: set[int] = set()
    idle: set[int] = set()
    for rows in lines.values():
        tokened = any(r[3] for r in rows)
        # A zero line is kept when an id-less real line leans on its key, or when it changes the answer's model.
        leaned = {key for _, key, _, tokens, has_id in rows if tokens and not has_id}
        last_model: dict[Any, str] = {}
        counting: dict[Any, set[int]] = {}
        for idx, key, model, tokens, _ in rows:
            if tokens or not tokened or key in leaned or last_model.get(key, model) != model:
                counting.setdefault(key if tokened else None, set()).add(bisect.bisect_right(cut_idxs, idx))
            else:
                idle.add(idx)
            if tokens or key in last_model:
                last_model[key] = model
        for k, segs in counting.items():
            if len(segs) > 1:
                crossing.update(r[0] for r in rows if k is None or r[1] == k)
    return crossing, idle


def _snapshot(recs: Iterable[Any]) -> dict[tuple[str, str, str], dict[str, Any]]:
    snap: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in recs:
        if getattr(r, "status", None) != "MEASURED" or getattr(r, "bucket_fidelity", None) != "4_bucket":
            continue
        key = (r.model, r.day, r.speed_tier)
        e = snap.setdefault(key, {"uncached_input": 0, "cache_write": 0, "cache_read": 0, "generated_output": 0,
                                  "requests": 0, "cost": 0.0, "priced": True})
        b = r.buckets
        e["uncached_input"] += b.uncached_input
        e["cache_write"] += b.cache_write
        e["cache_read"] += b.cached_read
        e["generated_output"] += b.generated_output
        e["requests"] += r.request_count
        c = r.session_cost_usd()
        if c is None:
            e["priced"] = False
        else:
            e["cost"] += float(c)
    return snap


def _diff(after: dict, before: dict) -> list[dict[str, Any]]:
    """Per-key deltas over the union of both snapshots' keys (a key that disappears gives a negative row)."""
    out = []
    for key in sorted(set(after) | set(before)):
        a, b = after.get(key), before.get(key)
        row: dict[str, Any] = {"model": key[0], "day": key[1], "tier": key[2]}
        for f in (*_BUCKETS, "requests"):
            row[f] = (a[f] if a else 0) - (b[f] if b else 0)
        priced = (a is None or a["priced"]) and (b is None or b["priced"])
        row["cost"] = ((a["cost"] if a else 0.0) - (b["cost"] if b else 0.0)) if priced else None
        if any(row[f] for f in (*_BUCKETS, "requests")):
            out.append(row)
    return out


def _merge_rows(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sum rows per (model, day, tier); a key's cost is None when any part is unpriced; all-zero keys dropped."""
    acc: dict[tuple[str, str, str], dict[str, Any]] = {}
    for r in rows:
        e = acc.setdefault((r["model"], r["day"], r["tier"]),
                           {"model": r["model"], "day": r["day"], "tier": r["tier"], "requests": 0, "cost": 0.0,
                            **{f: 0 for f in _BUCKETS}})
        for f in (*_BUCKETS, "requests"):
            e[f] += r[f]
        e["cost"] = None if (e["cost"] is None or r["cost"] is None) else e["cost"] + r["cost"]
    return [e for e in acc.values() if any(e[f] for f in (*_BUCKETS, "requests"))]


def segment_file(path: Path, provider: str, boundaries: list[tuple[int, str, float]]) -> dict[str, Any]:
    """Split one transcript at its dispatch boundaries.

    Returns {segments: [{dispatch (None = before the first preamble, AMBIGUOUS), rows}], withheld: rows whose
    ownership crosses a boundary, revised: bool, mismatch: bool}. Claude requests whose usage lines sit in more than
    one segment are left out of every prefix parse and booked whole as `withheld` (full parse minus the parse
    without them). Any remaining key whose segment delta is negative, or carries tokens without a new request, is
    withheld for the whole file. Segment rows plus withheld rows equal the stock parse of the file, per key."""
    cuts: list[tuple[int, str]] = []
    for idx, ctx, _ep in boundaries:
        if cuts and cuts[-1][1] == ctx:
            continue  # the same dispatch re-stated (e.g. a coordinator reply): one segment
        cuts.append((idx, ctx))
    cut_idxs = [i for i, _ in cuts]
    crossing, idle = (_claude_cross_boundary_lines(path, cut_idxs) if provider == "claude" and cuts
                      else (set(), set()))
    skip = crossing | idle
    snaps: list[dict] = [{}] + [_snapshot(_parse(path, provider, i, skip)) for i in cut_idxs]
    snaps.append(_snapshot(_parse(path, provider, None, skip)))
    full = _snapshot(_parse(path, provider, None)) if skip else snaps[-1]
    labels: list[Optional[str]] = [None] + [ctx for _, ctx in cuts]
    segs = [{"dispatch": labels[i], "rows": _diff(snaps[i + 1], snaps[i])} for i in range(len(labels))]
    withheld = _diff(full, snaps[-1]) if skip else []
    bad = {(r["model"], r["day"], r["tier"]) for s in segs for r in s["rows"]
           if any(r[f] < 0 for f in (*_BUCKETS, "requests"))
           or (r["requests"] == 0 and any(r[f] for f in _BUCKETS))}
    if bad:
        for s in segs:
            withheld += [r for r in s["rows"] if (r["model"], r["day"], r["tier"]) in bad]
            s["rows"] = [r for r in s["rows"] if (r["model"], r["day"], r["tier"]) not in bad]
    withheld = _merge_rows(withheld)
    emitted = _merge_rows([r for s in segs for r in s["rows"]] + withheld)
    expect = _diff(full, {})
    strip = lambda rows: sorted((r["model"], r["day"], r["tier"], *(r[f] for f in (*_BUCKETS, "requests")))  # noqa: E731
                                for r in rows)
    return {"segments": segs, "withheld": withheld, "revised": bool(crossing or bad),
            "mismatch": strip(emitted) != strip(expect)}


def dispatch_item_map(pages: Any) -> tuple[dict[str, list[int]], dict[int, dict[str, Any]]]:
    """(dispatch id -> [item numbers], item number -> {title, status, dispatch agents}) from item list JSON."""
    items: list[dict[str, Any]] = []

    def _take(obj: Any) -> None:
        if isinstance(obj, list):
            for x in obj:
                _take(x)
        elif isinstance(obj, dict):
            if isinstance(obj.get("result"), dict):
                _take(obj["result"])
            elif isinstance(obj.get("items"), list):
                items.extend(i for i in obj["items"] if isinstance(i, dict))
            elif "number" in obj and "links" in obj:
                items.append(obj)

    _take(pages)
    d2i: dict[str, list[int]] = {}
    meta: dict[int, dict[str, Any]] = {}
    for it in items:
        num = it.get("number")
        if not isinstance(num, int) or isinstance(num, bool):
            continue
        m = meta.setdefault(num, {"title": it.get("title"), "status": it.get("status"), "agents": {}})
        for ln in it.get("links") or []:
            if not isinstance(ln, dict) or ln.get("kind") != "dispatch":
                continue
            agent = str(ln.get("agent") or "unknown")
            m["agents"][agent] = m["agents"].get(agent, 0) + 1
            for ref in (ln.get("ref"), ln.get("latest")):
                if isinstance(ref, str) and ref.startswith("ctx_"):
                    lst = d2i.setdefault(ref, [])
                    if num not in lst:
                        lst.append(num)
    return d2i, meta


def _next_cursor(data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    for holder in (data.get("result"), data):
        if isinstance(holder, dict) and isinstance(holder.get("nextCursor"), str) and holder["nextCursor"]:
            return holder["nextCursor"]
    return None


def fetch_items(commands: list[list[str]], timeout: float = 60.0, max_pages: int = 200) -> list[Any]:
    """Run each item-list command (read-only, shell words, JSON on stdout); while a page carries `nextCursor`,
    re-run it with `--cursor <value>` appended."""
    pages: list[Any] = []
    for words in commands:
        cursor: Optional[str] = None
        for _ in range(max_pages):
            argv = list(words) + (["--cursor", cursor] if cursor else [])
            cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            try:
                data = json.loads(cp.stdout)
            except ValueError as exc:
                raise ValueError(f"item command {argv[0]!r} did not print JSON (exit {cp.returncode})") from exc
            if isinstance(data, dict) and data.get("ok") is False:
                err = data.get("error")
                msg = err.get("message") if isinstance(err, dict) else err
                raise ValueError(f"item command {argv[0]!r} failed: {msg or cp.stderr.strip()[:200]}")
            pages.append(data)
            cursor = _next_cursor(data)
            if not cursor:
                break
    return pages


def follow_up_of(record: Any, ctx: str) -> Optional[str]:
    """`followUpOf` of the dispatch record for `ctx` ({"result": {"dispatch": {...}}} or {"dispatch": {...}}).

    Only the requested record's own top-level `followUpOf` counts, and only when that record's `id` is `ctx`.
    A creator (`creatorDispatchId`) or retry (`retryOfDispatchId`) parent, or a key found deeper in the JSON, is
    not follow-up ancestry and returns None."""
    holder = record.get("result") if isinstance(record, dict) and isinstance(record.get("result"), dict) else record
    disp = holder.get("dispatch") if isinstance(holder, dict) else None
    if not isinstance(disp, dict) or disp.get("id") != ctx:
        return None
    v = disp.get("followUpOf")
    return v if isinstance(v, str) and v.startswith("ctx_") else None


def command_dispatch_parent(words: list[str], timeout: float = 30.0) -> Callable[[str], Optional[str]]:
    """Resolver from a read-only command template (`{dispatch}` is replaced by the dispatch id) that prints the
    dispatch record as JSON; returns that record's `followUpOf` (see `follow_up_of`)."""
    def _parent(ctx: str) -> Optional[str]:
        argv = [w.replace("{dispatch}", ctx) for w in words]
        try:
            cp = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            return follow_up_of(json.loads(cp.stdout), ctx)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    return _parent


def _zero() -> dict[str, Any]:
    return {"uncached_input": 0, "cache_write": 0, "cache_read": 0, "generated_output": 0, "requests": 0,
            "api_equiv_usd": 0.0, "unpriced_rows": 0}


def _add(acc: dict[str, Any], row: dict[str, Any]) -> None:
    for f in (*_BUCKETS, "requests"):
        acc[f] += row[f]
    if row.get("cost") is None:
        acc["unpriced_rows"] += 1
    else:
        acc["api_equiv_usd"] += row["cost"]


def _is_control_plane(cwd: Optional[str], pats: list[str]) -> bool:
    return bool(cwd) and bool(pats) and matches_path_pattern(cwd, pats)


def _files(root: Optional[Path], pattern: str) -> list[Path]:
    if root is None or not root.is_dir():
        return []
    return sorted(root.rglob(pattern))


def build_items_report(
    item_pages: Any,
    *,
    claude_root: Optional[Path],
    codex_root: Optional[Path],
    since_day: str,
    until_day: str,
    dispatch_parent: Optional[Callable[[str], Optional[str]]] = None,
) -> dict[str, Any]:
    """Attribute every Claude/Codex request whose local day is in [since_day, until_day] to an item or a reason.

    `dispatch_parent(ctx)` returns the dispatch an unlinked one follows up (`followUpOf` of the orchestrator's own
    dispatch record, never its creator or retry parent); the walk stops at the first id an item links
    (`follow_up_chain`, exact; the path is in `follow_up_paths`). Files are the stock harvester's: every Claude
    `*.jsonl`, and Codex rollouts through `_codex_rollout_files` (a `.jsonl` / `.jsonl.zst` twin is read once)."""
    d2i, meta = dispatch_item_map(item_pages)
    chain_memo: dict[str, tuple[list[int], list[str]]] = {}

    def _resolve(ctx: str) -> tuple[list[int], list[str]]:
        """(item numbers, chain from ctx to the linked dispatch; [ctx] when linked directly, [] when unresolved)."""
        if d2i.get(ctx):
            return d2i[ctx], [ctx]
        if dispatch_parent is None:
            return [], []
        if ctx in chain_memo:
            return chain_memo[ctx]
        cur, path = ctx, [ctx]
        res: tuple[list[int], list[str]] = ([], [])
        for _ in range(64):
            nxt = dispatch_parent(cur)
            if not nxt or nxt in path:
                break
            if nxt in chain_memo:
                if chain_memo[nxt][0]:
                    res = (chain_memo[nxt][0], path + chain_memo[nxt][1])
                break
            path.append(nxt)
            if d2i.get(nxt):
                res = (d2i[nxt], list(path))
                break
            cur = nxt
        chain_memo[ctx] = res
        return res

    def _items_of(ctx: str) -> tuple[list[int], bool]:
        """(item numbers, resolved through the followUpOf chain)."""
        nums, chain = _resolve(ctx)
        return nums, len(chain) > 1

    follow_paths: dict[str, dict[str, Any]] = {}
    pats = control_plane_paths()
    tz = resolve_local_tz()
    since_ep = dt.datetime.fromisoformat(since_day).replace(tzinfo=tz).timestamp()
    sessions_dir = codex_root / "sessions" if codex_root else None
    all_files = [("claude", p) for p in _files(claude_root, "*.jsonl")]
    codex_files = (_codex_rollout_files(sessions_dir, {}) if sessions_dir is not None and sessions_dir.is_dir()
                   else [])
    all_files += [("codex", p) for p in codex_files]

    scans: dict[Path, dict[str, Any]] = {}

    def _scan(prov: str, p: Path) -> dict[str, Any]:
        if p not in scans:
            scans[p] = scan_file(p, prov)
        return scans[p]

    codex_by_id: dict[str, Path] = {}
    for p in codex_files:
        stem = p.name.split(".jsonl")[0]
        m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$", stem)
        codex_by_id[m.group(1) if m else stem.replace("rollout-", "", 1)] = p

    def _root_of(prov: str, p: Path, info: dict[str, Any]) -> tuple[Optional[Path], dict[str, Any]]:
        """Walk sub-agent parents up to the root transcript; (None, info) when this is not a sub-agent."""
        cur_p, cur, seen = p, info, set()
        while True:
            parent: Optional[Path] = None
            if prov == "claude" and cur_p.parent.name == "subagents":
                cand = cur_p.parent.parent.parent / f"{cur_p.parent.parent.name}.jsonl"
                parent = cand if cand.is_file() else None
            elif prov == "codex" and cur.get("parent_id"):
                parent = codex_by_id.get(str(cur["parent_id"]))
            if parent is None or parent in seen:
                return (None if cur_p == p else cur_p), cur
            seen.add(parent)
            cur_p, cur = parent, _scan(prov, parent)

    items_acc: dict[int, dict[str, Any]] = {}
    unattr: dict[str, dict[str, Any]] = {k: _zero() for k in UNATTRIBUTED_REASONS}
    totals_all = _zero()
    exact_tot, heur_tot = _zero(), _zero()
    reconcile = {"files": 0, "segmented_files": 0, "revised_files": 0, "mismatched_files": 0}
    unlinked: dict[str, dict[str, Any]] = {}
    by_prov: dict[str, dict[str, dict[str, Any]]] = {}

    def _prov_acc(prov: str, part: str) -> dict[str, Any]:
        d = by_prov.setdefault(prov, {k: _zero() for k in ("all", "exact_attributed", "heuristic_attributed",
                                                            "unattributed")})
        return d[part]

    def _item_acc(num: int) -> dict[str, Any]:
        if num not in items_acc:
            m = meta.get(num) or {}
            items_acc[num] = {"item": num, "title": m.get("title"), "status": m.get("status"),
                              "exact": dict(_zero(), methods={}, by_provider={}, dispatches=set(), sessions=set()),
                              "heuristic": dict(_zero(), methods={}, by_provider={}, dispatches=set(),
                                                sessions=set())}
        return items_acc[num]

    def _book(row: dict[str, Any], prov: str, p: Path, dispatch: Optional[str], method: str, exact: bool,
              reason_if_none: str) -> None:
        _add(totals_all, row)
        _add(_prov_acc(prov, "all"), row)
        if dispatch is None or dispatch == AMBIGUOUS:
            _add(unattr[reason_if_none if dispatch is None else "preamble_ambiguous"], row)
            _add(_prov_acc(prov, "unattributed"), row)
            return
        nums, via_chain = _items_of(dispatch)
        if via_chain:
            if method == "dispatch_preamble":
                method = "follow_up_chain"
            if dispatch not in follow_paths:
                follow_paths[dispatch] = {"via": "followUpOf", "chain": _resolve(dispatch)[1], "items": nums}
        if len(nums) != 1:
            _add(unattr["dispatch_unlinked" if not nums else "dispatch_multi_item"], row)
            _add(_prov_acc(prov, "unattributed"), row)
            _add(unlinked.setdefault(dispatch, _zero()), row)
            return
        side = _item_acc(nums[0])["exact" if exact else "heuristic"]
        _add(side, row)
        _add(exact_tot if exact else heur_tot, row)
        _add(_prov_acc(prov, "exact_attributed" if exact else "heuristic_attributed"), row)
        side["methods"][method] = side["methods"].get(method, 0) + row["generated_output"]
        _add(side["by_provider"].setdefault(prov, _zero()), row)
        side["dispatches"].add(dispatch)
        side["sessions"].add(str(p))

    for prov, p in all_files:
        try:
            if p.stat().st_mtime < since_ep:
                continue  # no request on or after since_day can be in a file last written before it
        except OSError:
            continue
        info = _scan(prov, p)
        reconcile["files"] += 1
        root_p, root = _root_of(prov, p, info)
        cwd = (root or info).get("cwd") or info.get("cwd")
        if root_p is None and info["boundaries"]:
            sf = segment_file(p, prov, info["boundaries"])
            reconcile["segmented_files"] += 1
            reconcile["revised_files"] += int(sf["revised"])
            reconcile["mismatched_files"] += int(sf["mismatch"])
            for s in sf["segments"]:
                for row in s["rows"]:
                    if since_day <= row["day"] <= until_day:
                        _book(row, prov, p, s["dispatch"], "dispatch_preamble", True,
                              "pre_dispatch" if info["bound_session"] else "no_dispatch")
            for row in sf["withheld"]:
                if since_day <= row["day"] <= until_day:
                    _book(row, prov, p, None, "", True, "revised_across_boundary")
            continue
        rows = _diff(_snapshot(_parse(p, prov, None)), {})
        dispatch: Optional[str] = None
        method, exact, reason = "", True, "no_dispatch"
        if root_p is not None and root["boundaries"]:
            distinct = []
            for _i, ctx, _ep in root["boundaries"]:
                if ctx not in distinct:
                    distinct.append(ctx)
            started = info.get("first_ep") or 0.0
            before = [b for b in root["boundaries"] if b[2] and started and b[2] <= started]
            if len(distinct) == 1 and distinct[0] != AMBIGUOUS:
                if started and root["boundaries"][0][2] and started < root["boundaries"][0][2]:
                    reason = "pre_dispatch"
                else:
                    dispatch, method, exact = distinct[0], "parent_link", True
            elif before:
                if before[-1][1] == AMBIGUOUS:
                    reason = "preamble_ambiguous"
                else:
                    dispatch, method, exact = before[-1][1], "parent_time", False
            else:
                reason = "pre_dispatch"
        if dispatch is None and reason == "no_dispatch" and _is_control_plane(cwd, pats):
            reason = "control_plane"
        for row in rows:
            if since_day <= row["day"] <= until_day:
                _book(row, prov, p, dispatch, method, exact, reason)

    def _fin(acc: dict[str, Any]) -> dict[str, Any]:
        out = dict(acc)
        out["api_equiv_usd"] = round(out["api_equiv_usd"], 6)
        if "dispatches" in out:
            out["dispatches"] = len(out["dispatches"])
            out["sessions"] = len(out["sessions"])
            out["by_provider"] = {k: _fin(v) for k, v in out["by_provider"].items()}
            out["method"] = max(out["methods"], key=out["methods"].get) if out["methods"] else None
        return out

    def _nonzero(c: dict[str, Any]) -> bool:
        return any(c[f] for f in (*_BUCKETS, "requests", "unpriced_rows")) or bool(c["api_equiv_usd"])

    rows_out = []
    for num, acc in items_acc.items():
        ex, he = _fin(acc["exact"]), _fin(acc["heuristic"])
        if not _nonzero(ex) and not _nonzero(he):
            continue
        agents = (meta.get(num) or {}).get("agents") or {}
        rows_out.append({"item": num, "title": acc["title"], "status": acc["status"], "exact": ex,
                         "heuristic": he if _nonzero(he) else None,
                         "uncovered_dispatch_agents": {a: n for a, n in agents.items() if a not in COVERED_PROVIDERS}})
    rows_out.sort(key=lambda r: (-r["exact"]["api_equiv_usd"], -r["exact"]["generated_output"], r["item"]))

    unattr_tot = _zero()
    for v in unattr.values():
        for f in (*_BUCKETS, "requests", "api_equiv_usd", "unpriced_rows"):
            unattr_tot[f] += v[f]
    all_out = totals_all["generated_output"]
    all_usd = totals_all["api_equiv_usd"]
    return {
        "schema": SCHEMA,
        "window": {"since_day": since_day, "until_day": until_day, "timezone": str(tz),
                   "filter": "request local day (per model/day row); files last written before since_day skipped"},
        "providers_covered": list(COVERED_PROVIDERS),
        "providers_not_covered": ["antigravity", "cline", "copilot", "gemini_cli", "goose", "kilo", "opencode", "qwen"],
        "items": rows_out,
        "unattributed": {k: _fin(v) for k, v in unattr.items()},
        "unattributed_reasons": UNATTRIBUTED_REASONS,
        "totals": {
            "all": _fin(totals_all),
            "exact_attributed": _fin(exact_tot),
            "heuristic_attributed": _fin(heur_tot),
            "unattributed": _fin(unattr_tot),
            "exact_share_output": (exact_tot["generated_output"] / all_out) if all_out else None,
            "unattributed_share_output": (unattr_tot["generated_output"] / all_out) if all_out else None,
            "exact_share_usd": (exact_tot["api_equiv_usd"] / all_usd) if all_usd else None,
            "unattributed_share_usd": (unattr_tot["api_equiv_usd"] / all_usd) if all_usd else None,
            "by_provider": {p: {k: _fin(v) for k, v in parts.items()} for p, parts in sorted(by_prov.items())},
        },
        "reconciliation": reconcile,
        "unlinked_dispatches": {k: {"items": _items_of(k)[0], **_fin(v)} for k, v in
                                sorted(unlinked.items(), key=lambda kv: -kv[1]["generated_output"])},
        "follow_up_paths": follow_paths,
        "dispatch_links": len(d2i),
        "note": ("API-equivalent USD at public list rates, not the subscription bill. Exact = the request follows "
                 "this worker's own dispatch preamble (bound to the transcript's first preamble session), a "
                 "single-dispatch parent, or the dispatch record's followUpOf chain; heuristic rows are excluded "
                 "from exact totals; requests revised across a preamble are unattributed."),
    }


def window_days(as_of: Optional[str], days: int) -> tuple[str, str]:
    """(since_day, until_day) local calendar days: `days` days ending on as_of's local date."""
    from tokenblame.quota import parse_iso_dt

    tz = resolve_local_tz()
    ref = parse_iso_dt(as_of, default_tz=tz).astimezone(tz) if as_of else dt.datetime.now(tz)
    if days < 1:
        raise ValueError(f"--days must be >= 1 (got {days})")
    until = ref.date()
    return (until - dt.timedelta(days=days - 1)).isoformat(), until.isoformat()


def _k(n: int) -> str:
    return f"{n / 1e6:.2f}M" if n >= 1_000_000 else (f"{n / 1e3:.1f}k" if n >= 1000 else str(n))


def format_items_table(rep: dict[str, Any], top: int = 25) -> str:
    t = rep["totals"]
    lines = [
        f"# TokenBlame per-item attribution {rep['window']['since_day']} .. {rep['window']['until_day']} "
        f"({rep['window']['timezone']}; providers: {', '.join(rep['providers_covered'])})",
        "API-equivalent USD at list rates, not the subscription bill. in = uncached input + cache write.",
        f"{'item':>6}  {'method':<18} {'in':>9} {'cache_rd':>9} {'out':>8} {'USD':>10}  title",
    ]
    for r in rep["items"][:top]:
        ex = r["exact"]
        title = (r.get("title") or "")[:48]
        if ex["requests"]:
            lines.append(f"{'#' + str(r['item']):>6}  {(ex.get('method') or '-'):<18} "
                         f"{_k(ex['uncached_input'] + ex['cache_write']):>9} {_k(ex['cache_read']):>9} "
                         f"{_k(ex['generated_output']):>8} {ex['api_equiv_usd']:>10,.2f}  {title}")
        he = r.get("heuristic")
        if he:
            lines.append(f"{'#' + str(r['item']):>6}  {'HEURISTIC:' + (he.get('method') or '-'):<18} "
                         f"{_k(he['uncached_input'] + he['cache_write']):>9} {_k(he['cache_read']):>9} "
                         f"{_k(he['generated_output']):>8} {he['api_equiv_usd']:>10,.2f}  (not counted as exact)")
    if len(rep["items"]) > top:
        lines.append(f"... {len(rep['items']) - top} more item(s); use --top or --json")
    lines.append("unattributed:")
    for k, v in rep["unattributed"].items():
        if v["requests"]:
            lines.append(f"  {k:<20} in={_k(v['uncached_input'] + v['cache_write'])} cr={_k(v['cache_read'])} "
                         f"out={_k(v['generated_output'])} ${v['api_equiv_usd']:,.2f}")

    def _pct(x: Optional[float]) -> str:
        return "n/a" if x is None else f"{x * 100:.1f}%"

    a, e, h, u = t["all"], t["exact_attributed"], t["heuristic_attributed"], t["unattributed"]
    lines += [
        f"total: out={_k(a['generated_output'])} ${a['api_equiv_usd']:,.2f} | exact out={_k(e['generated_output'])} "
        f"${e['api_equiv_usd']:,.2f} ({_pct(t['exact_share_output'])} of out, {_pct(t['exact_share_usd'])} of USD) | "
        f"heuristic out={_k(h['generated_output'])} ${h['api_equiv_usd']:,.2f} | unattributed "
        f"out={_k(u['generated_output'])} ${u['api_equiv_usd']:,.2f} ({_pct(t['unattributed_share_output'])} of out, "
        f"{_pct(t['unattributed_share_usd'])} of USD)",
        f"files: {rep['reconciliation']['files']} read, {rep['reconciliation']['segmented_files']} split at "
        f"preambles, {rep['reconciliation']['revised_files']} with a request revised across a preamble, "
        f"{rep['reconciliation']['mismatched_files']} whose rows differ from the stock parse; "
        f"not covered: {', '.join(rep['providers_not_covered'])}",
    ]
    return "\n".join(lines)


def items_command(
    *,
    days: int = 7,
    as_of: Optional[str] = None,
    items_json: Optional[Path] = None,
    items_commands: Optional[list[str]] = None,
    dispatch_parent_command: Optional[str] = None,
    claude_root: Optional[Path] = None,
    codex_root: Optional[Path] = None,
    top: int = 25,
    as_json: bool = False,
    resolve_chain: bool = True,
) -> int:
    """`tokenblame items`. Item source: --items-json, else --items-command / TOKENBLAME_ITEMS_COMMAND (shell words,
    JSON on stdout, `--cursor` paging). Chain parent: --dispatch-parent-command / TOKENBLAME_DISPATCH_PARENT_COMMAND."""
    import os
    import shlex
    import sys

    try:
        since_day, until_day = window_days(as_of, days)
        if items_json is not None:
            pages = json.loads(Path(items_json).read_text(encoding="utf-8"))
        else:
            raw_cmds = list(items_commands or [])
            if not raw_cmds and os.environ.get("TOKENBLAME_ITEMS_COMMAND", "").strip():
                raw_cmds = [os.environ["TOKENBLAME_ITEMS_COMMAND"]]
            if not raw_cmds:
                raise ValueError("no item source: pass --items-json FILE or --items-command, "
                                 "or set TOKENBLAME_ITEMS_COMMAND")
            pages = fetch_items([shlex.split(c) for c in raw_cmds])
        parent_raw = dispatch_parent_command or os.environ.get("TOKENBLAME_DISPATCH_PARENT_COMMAND", "").strip()
        t0 = time.time()
        rep = build_items_report(
            pages,
            claude_root=claude_root if claude_root is not None else Path.home() / ".claude" / "projects",
            codex_root=codex_root if codex_root is not None else Path.home() / ".codex",
            since_day=since_day,
            until_day=until_day,
            dispatch_parent=command_dispatch_parent(shlex.split(parent_raw)) if (resolve_chain and parent_raw)
            else None,
        )
        rep["elapsed_sec"] = round(time.time() - t0, 1)
        rep["dispatch_chain_resolver"] = bool(resolve_chain and parent_raw)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"tokenblame items: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(rep, indent=2, ensure_ascii=False) if as_json else format_items_table(rep, top=top))
    return 0
