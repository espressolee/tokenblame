"""Multi-host prompt-free and path-free 4-bucket ledger export, validation, and merge."""
# does: export deterministic prompt-free/path-free 4-bucket JSONL ledgers and merge/dedup imported ledgers
# inputs: measured 4-bucket sessions, optional --host-tag, --since, and repeatable --import-ledger JSONL files
# outputs: validated JSONL ledger records and deduplicated merged SessionRecord / dict lists
# test: python3 -I -B tests/test_v26_features.py
# cadence: on-demand CLI (`tokenblame export-ledger`, `--import-ledger` on `build`/`quota`/`bloat`)
from __future__ import annotations

from collections import Counter
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any, Iterable, Optional

from tokenblame.fsutil import open_private_file, write_private_text
from tokenblame import log_format
from tokenblame.quota import parse_iso_dt
from tokenblame.redact import is_public_model_id, looks_sensitive_identifier, public_model_name
from tokenblame.schema import SessionRecord, TokenBuckets, resolve_local_tz

# 1.1: the session id is always a hash, and a session with several records (model, day, sub-agent) or with commit
# links lists them in `parts`. A program that knows only 1.0 refuses the file instead of losing them silently.
LEDGER_SCHEMA_VERSION = "tokenblame-ledger/1.1"
_SUPPORTED_SCHEMA_VERSIONS = frozenset({"tokenblame-ledger/1.0", LEDGER_SCHEMA_VERSION})
# Optional key: present only as "fast"; absent means "standard" (keeps standard rows byte-identical to v2.6).
SPEED_TIER_KEY = "speed_tier"
_SPEED_TIERS = frozenset({"standard", "fast"})
# Largest integer every JSON reader represents exactly; larger counters are refused, not silently overflowed.
_MAX_COUNTER = 2**53 - 1
# A ledger file may come from somewhere else, so one line must not be able to spoil the sums, the page or the memory.
_MAX_COST_USD = 1e9  # of one session or part; with it, no file below the size limit can add up to infinity
_FIRST_TIME = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)  # what the export writes for a log without any time
_CLOCK_SLACK = dt.timedelta(days=1)  # a session ends in the past; this much for clocks that differ
MAX_LEDGER_BYTES = 64 * 1024 * 1024  # of one file: more than 60,000 sessions, each with three models

EXPORT_KEYS = (
    "schema_version",
    "provider",
    "session_id",
    "host_tag",
    "model",
    "started_at",
    "ended_at",
    "turn_count",
    "uncached_input",
    "cache_write",
    "cached_read",
    "visible_output",
    "reasoning_output",
    "api_equiv_cost_usd",
)

_REQUIRED_IMPORT_KEYS = frozenset(EXPORT_KEYS) - {"host_tag"}
_INT_FIELDS = (
    "turn_count",
    "uncached_input",
    "cache_write",
    "cached_read",
    "visible_output",
    "reasoning_output",
)
PARTS_KEY = "parts"
_PART_KEYS = ("model", "started_at", "ended_at", *_INT_FIELDS, "api_equiv_cost_usd")
_CACHE_NOTES = ("cache_write_1h", "cache_write_unsplit")  # optional, only when not 0
_COMMIT_LINKS = frozenset({"EXACT_TRANSCRIPT_OID", "EXACT_HOOK_OID", "PATCH_ID_HOOK", "GIT_SHA_META",
                           "TIME_WINDOW_HEURISTIC"})
_OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_HASHED_SESSION_ID_RE = re.compile(r"sess-[0-9a-f]{12}")  # this exporter's own hash (stable re-export)
_SAFE_HOST_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def sanitize_host_tag(host_tag: Any) -> Optional[str]:
    """Validate an explicit host label; reject paths, booleans, non-label characters and credential/email shapes.

    Refusal messages never echo the value: a rejected tag may be a secret pasted by mistake.
    """
    if host_tag is None:
        return None
    if isinstance(host_tag, bool) or not isinstance(host_tag, str):
        raise ValueError(f"host_tag must be a string or null (got {type(host_tag).__name__})")
    s = host_tag.strip()
    if not s:
        return None
    if (
        "/" in s
        or "\\" in s
        or "~" in s
        or ".." in s
        or re.match(r"^[A-Za-z]:", s)
        or not _SAFE_HOST_TAG_RE.fullmatch(s)
    ):
        raise ValueError("invalid host_tag: must be a plain ASCII label without filesystem paths")
    if looks_sensitive_identifier(s):
        raise ValueError("invalid host_tag: looks like a credential or email address; choose a plain host label")
    return s


def _sanitize_export_model(model: Any, salt: str = "") -> str:
    return public_model_name(str(model or "").strip(), salt) or "unknown"


def export_salt(folder: Path) -> str:
    """A random text that is kept in the private data folder: with it nobody can try out names until one gives the alias
    of a model in an export, and every export of this folder still has the same alias."""
    path = Path(folder) / "export_salt"
    try:
        with os.fdopen(open_private_file(path), encoding="ascii") as f:
            salt = f.read(100).strip()
    except UnicodeDecodeError:
        salt = ""
    if not re.fullmatch(r"[0-9a-f]{32}", salt):
        salt = os.urandom(16).hex()
        write_private_text(path, salt + "\n")
    return salt


def _sanitize_session_id(session_id: Any) -> str:
    raw = str(session_id or "").strip()
    if not raw:
        raise ValueError("session_id cannot be empty")
    if _HASHED_SESSION_ID_RE.fullmatch(raw):
        return raw
    digest = hashlib.sha256(f"export-sess:{raw}".encode("utf-8", errors="replace")).hexdigest()[:12]
    return f"sess-{digest}"


def _session_key(provider: Any, session_id: Any) -> tuple[str, str]:
    """The same for a local session and for its row in a ledger, whether that has the id (1.0) or its hash."""
    sid = str(session_id or "").strip()
    return str(provider or "").strip().lower(), _sanitize_session_id(sid) if sid else ""


def parse_since_epoch(
    since: Optional[str],
    *,
    as_of: Optional[dt.datetime] = None,
) -> Optional[float]:
    """Parse `--since` as `<N>` / `<N>d` days ago or an ISO-8601 date/timestamp. A refusal never echoes the value."""
    if since is None:
        return None
    if isinstance(since, bool) or not isinstance(since, str):
        raise ValueError(f"--since must be a string (got {type(since).__name__})")
    s = since.strip()
    if not s:
        raise ValueError("--since cannot be empty")
    ref = as_of if as_of is not None else dt.datetime.now(resolve_local_tz())
    m = re.fullmatch(r"(\d+)d?", s, re.IGNORECASE)
    if m:
        try:
            days = int(m.group(1))
            if days > 0:
                return (ref - dt.timedelta(days=days)).timestamp()
        except (OverflowError, ValueError):  # more days than the calendar has, or more digits than int() reads
            raise ValueError("--since goes back too many days") from None
        raise ValueError("--since days must be > 0")
    try:
        parsed = parse_iso_dt(s, default_tz=resolve_local_tz())
    except ValueError:
        raise ValueError(
            "invalid --since: expected positive day count (e.g. '7' or '7d') or ISO-8601 timestamp"
        ) from None
    return parsed.timestamp()


def _row_to_fields(item: SessionRecord | dict[str, Any]) -> Optional[dict[str, Any]]:
    if isinstance(item, SessionRecord):
        if item.status != "MEASURED" or item.bucket_fidelity != "4_bucket":
            return None
        d = item.to_dict()
        d["speed_tier"] = item.speed_tier
        if item.imported_started_at:
            d["started_at"] = item.imported_started_at
        return d
    if isinstance(item, dict):
        if item.get("status") != "MEASURED" or item.get("bucket_fidelity") != "4_bucket":
            return None
        return item
    return None


def _time(text: str) -> dt.datetime:
    return parse_iso_dt(text, default_tz=dt.timezone.utc)


def _is_time(text: str) -> bool:
    """A time from 1970 on: a log can hold any text in its place, and an import refuses an earlier one."""
    try:
        return 0 <= _time(text).timestamp() < log_format._LAST_TIME
    except (ValueError, OverflowError, OSError):
        return False


def _iso_from_epoch(ep: float) -> str:
    return dt.datetime.fromtimestamp(ep, tz=dt.timezone.utc).isoformat()


def _extract_timestamps(d: dict[str, Any]) -> tuple[str, str, float]:
    ep_raw = d.get("epoch_sec")
    ep = float(ep_raw) if isinstance(ep_raw, (int, float)) and not isinstance(ep_raw, bool) and math.isfinite(ep_raw) and ep_raw > 0 else 0.0
    ts_raw = d.get("timestamp")
    ended_raw = d.get("ended_at")
    started_raw = d.get("started_at")

    def first_usable(*texts: Any) -> Optional[str]:
        return next((t.strip() for t in texts if isinstance(t, str) and _is_time(t)), None)

    ended_str = first_usable(ended_raw, ts_raw) or (_iso_from_epoch(ep) if ep > 0 else _FIRST_TIME.isoformat())
    if ep <= 0:
        ep = _time(ended_str).timestamp()
    # A record of this computer has no `started_at`, but the time of its first request.
    started_str = first_usable(started_raw, d.get("first_request_ts")) or ended_str
    return (started_str if _time(started_str) <= _time(ended_str) else ended_str), ended_str, ep


def export_ledger_records(
    rows: Iterable[SessionRecord | dict[str, Any]],
    *,
    host_tag: Optional[str] = None,
    since: Optional[str] = None,
    as_of: Optional[dt.datetime] = None,
    with_commits: bool = False,
    salt: str = "",
    undated: Optional[Counter[str]] = None,
) -> list[dict[str, Any]]:
    """Build deterministic, prompt-free, path-free 4-bucket ledger rows from MEASURED 4_bucket sessions.

    The name of a model that is not public becomes an alias made with `salt` (see `export_salt`).
    `with_commits` adds the hashes of the commits that the joiner linked, with the kind of evidence.
    `undated` gets the number and the tokens of the records without a readable time, as a build counts them: those without
    a day. For `since` their time is 1970-01-01."""
    clean_tag = sanitize_host_tag(host_tag)
    since_ep = parse_since_epoch(since, as_of=as_of)

    # One row per (provider, session_id) with the sums; `parts` keeps the records it was summed from.
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    without: set[tuple[str, str]] = set()  # sessions with a record without a time
    for raw in rows or ():
        d = _row_to_fields(raw)
        if d is None:
            continue
        provider = str(d.get("provider") or "").strip().lower()
        if not provider:
            continue
        session_id = _sanitize_session_id(d.get("session_id"))
        started_at, ended_at, ended_ep = _extract_timestamps(d)
        left_out = since_ep is not None and ended_ep < since_ep
        no_time = not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", str(d.get("day")))
        if left_out and not no_time:
            continue

        bk = d.get("buckets") if isinstance(d.get("buckets"), dict) else d
        u_in = int(bk.get("uncached_input") or 0)
        c_wr = int(bk.get("cache_write") or 0)
        c_rd = int(bk.get("cached_read") if bk.get("cached_read") is not None else (bk.get("cache_read") or 0))
        v_out = int(bk.get("visible_output") or 0)
        r_out = int(bk.get("reasoning_output") or 0)
        if undated is not None and no_time:
            what = "left out" if left_out else "kept"
            undated.update({what: 1, f"tokens {what}": u_in + c_wr + c_rd + v_out + r_out})
            if not left_out:
                without.add((provider, session_id))
                undated["sessions"] = len(without)
        if left_out:
            continue
        turns = int(d.get("turn_count") if d.get("turn_count") is not None else (d.get("request_count") or 0))
        model_clean = _sanitize_export_model(d.get("model"), salt)
        speed_tier = "fast" if d.get("speed_tier") == "fast" else "standard"
        cost_raw = d.get("api_equiv_cost_usd")
        if isinstance(cost_raw, (int, float)) and not isinstance(cost_raw, bool) and math.isfinite(cost_raw):
            cost: Optional[float] = float(cost_raw)
        else:
            cost = TokenBuckets(
                uncached_input=u_in,
                cache_write=c_wr,
                cache_write_1h=int(bk.get("cache_write_1h") or 0),
                cached_read=c_rd,
                visible_output=v_out,
                reasoning_output=r_out,
            ).estimate_cost_usd(str(d.get("model") or ""), speed_tier=speed_tier)

        part: dict[str, Any] = {
            "model": model_clean,
            **({SPEED_TIER_KEY: "fast"} if speed_tier == "fast" else {}),
            "started_at": started_at,
            "ended_at": ended_at,
            "turn_count": max(0, turns),
            "uncached_input": max(0, u_in),
            "cache_write": max(0, c_wr),
            "cached_read": max(0, c_rd),
            "visible_output": max(0, v_out),
            "reasoning_output": max(0, r_out),
            "api_equiv_cost_usd": round(cost, 7) if cost is not None else None,
            **{k: int(bk[k]) for k in _CACHE_NOTES if bk.get(k)},
        }
        link = d.get("causality_tier")
        if with_commits and link in _COMMIT_LINKS:
            oids = sorted({o for o in d.get("linked_oids") or () if _OID_RE.fullmatch(str(o))})
            if oids:
                part.update(commit_link=link, commits=oids)

        key = (provider, session_id)
        cur = grouped.get(key)
        seg_out = v_out + r_out
        if cur is None:
            grouped[key] = {
                "schema_version": LEDGER_SCHEMA_VERSION,
                "provider": provider,
                "session_id": session_id,
                "host_tag": clean_tag if clean_tag is not None else sanitize_host_tag(d.get("host_tag")),
                "model": model_clean,
                "speed_tier": speed_tier,
                "_dom_out": seg_out,
                "started_at": started_at,
                "_start": _time(started_at),
                "ended_at": ended_at,
                "_end": _time(ended_at),
                "turn_count": max(0, turns),
                "uncached_input": max(0, u_in),
                "cache_write": max(0, c_wr),
                "cached_read": max(0, c_rd),
                "visible_output": max(0, v_out),
                "reasoning_output": max(0, r_out),
                "api_equiv_cost_usd": cost,
                PARTS_KEY: [part],
            }
        else:
            cur[PARTS_KEY].append(part)
            cur["turn_count"] += max(0, turns)
            cur["uncached_input"] += max(0, u_in)
            cur["cache_write"] += max(0, c_wr)
            cur["cached_read"] += max(0, c_rd)
            cur["visible_output"] += max(0, v_out)
            cur["reasoning_output"] += max(0, r_out)
            if seg_out > cur["_dom_out"]:
                cur["model"] = model_clean
                cur["speed_tier"] = speed_tier
                cur["_dom_out"] = seg_out
            # By the text, not by `epoch_sec`, which is rounded: every part lies within the start and end written here.
            if _time(started_at) < cur["_start"]:
                cur["_start"], cur["started_at"] = _time(started_at), started_at
            if _time(ended_at) > cur["_end"]:
                cur["_end"], cur["ended_at"] = _time(ended_at), ended_at
            if cost is not None:
                cur["api_equiv_cost_usd"] = (cur["api_equiv_cost_usd"] or 0.0) + cost

    records: list[dict[str, Any]] = []
    for rec in grouped.values():
        cost_v = rec["api_equiv_cost_usd"]
        out_rec = {
            "schema_version": rec["schema_version"],
            "provider": rec["provider"],
            "session_id": rec["session_id"],
            "host_tag": rec["host_tag"],
            "model": rec["model"],
            "started_at": rec["started_at"],
            "ended_at": rec["ended_at"],
            "turn_count": rec["turn_count"],
            "uncached_input": rec["uncached_input"],
            "cache_write": rec["cache_write"],
            "cached_read": rec["cached_read"],
            "visible_output": rec["visible_output"],
            "reasoning_output": rec["reasoning_output"],
            "api_equiv_cost_usd": round(cost_v, 4) if cost_v is not None else None,
        }
        if rec["speed_tier"] == "fast":
            out_rec[SPEED_TIER_KEY] = "fast"
        parts = sorted(rec[PARTS_KEY], key=lambda p: json.dumps(p, sort_keys=True))
        if len(parts) > 1 or "commits" in parts[0]:
            out_rec[PARTS_KEY] = parts
        else:
            out_rec.update({k: parts[0][k] for k in _CACHE_NOTES if k in parts[0]})
        records.append(out_rec)
    records.sort(key=lambda r: (r["ended_at"], r["started_at"], r["provider"], r["session_id"]))
    return records


def write_ledger_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    """Write deterministic JSONL records to `path` with private 0600 permissions."""
    payload = "".join(json.dumps(r, separators=(",", ":"), allow_nan=False) + "\n" for r in records)
    raw = payload.encode("utf-8")
    fd = open_private_file(Path(path), os.O_RDWR | os.O_TRUNC)
    try:
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            written += os.write(fd, view[written:])
    finally:
        os.close(fd)


def parse_ledger_row(raw_line: str, line_no: int = 1, source: str = "<ledger>") -> dict[str, Any]:
    """Strictly parse and validate one JSONL ledger row; raise ValueError on any violation."""
    try:
        obj = json.loads(raw_line, object_pairs_hook=_reject_duplicate_keys)
    except _DuplicateKeyError as exc:
        raise ValueError(f"{source}:{line_no}: duplicate JSON member {exc.args[0]!r}") from None
    except ValueError as exc:
        raise ValueError(f"{source}:{line_no}: malformed JSON ({exc})") from exc
    except RecursionError:  # above about 1,000 levels in Python 3.11, 10,000 in 3.12 and 3.13; a ledger row has 4
        raise ValueError(f"{source}:{line_no}: JSON is nested too deeply") from None
    if not isinstance(obj, dict):
        raise ValueError(f"{source}:{line_no}: ledger row must be a JSON object")
    parsed = _check_row(obj, line_no, source)
    if parsed["schema_version"] == LEDGER_SCHEMA_VERSION and PARTS_KEY in obj:
        parsed[PARTS_KEY] = _check_parts(obj, parsed, line_no, source)
    return parsed


def _check_parts(obj: dict[str, Any], row: dict[str, Any], line_no: int, source: str) -> list[dict[str, Any]]:
    """The records of a session, each checked like a row; together they must be exactly the row."""
    where = f"{source}:{line_no}: {PARTS_KEY}"
    raw = obj[PARTS_KEY]
    if not isinstance(raw, list) or not raw or not all(isinstance(p, dict) for p in raw):
        raise ValueError(f"{where} must be a list of JSON objects")
    out = []
    for p in raw:
        missing = sorted(set(_PART_KEYS) - set(p))
        if missing:
            raise ValueError(f"{where}: missing required keys: {', '.join(missing)}")
        head = {k: obj.get(k) for k in ("schema_version", "provider", "session_id", "host_tag")}
        part = _check_row({**p, **head}, line_no, source)
        if "commits" in p or "commit_link" in p:
            oids, link = p.get("commits"), p.get("commit_link")
            if (not isinstance(oids, list) or not oids or len(set(map(str, oids))) != len(oids)
                    or not all(isinstance(o, str) and _OID_RE.fullmatch(o) for o in oids)):
                raise ValueError(f"{where}: commits must be a list of different full commit hashes")
            if not isinstance(link, str) or link not in _COMMIT_LINKS:
                raise ValueError(f"{where}: unknown commit_link")
            part.update(commits=sorted(oids), commit_link=link)
        if _time(part["started_at"]) < _time(row["started_at"]) or _time(part["ended_at"]) > _time(row["ended_at"]):
            raise ValueError(f"{where}: a part lies outside the start and end of the session")
        out.append(part)
    for k in _INT_FIELDS:
        if sum(p[k] for p in out) != row[k]:
            raise ValueError(f"{where}: {k} does not add up to the {k} of the session")
    # A record without a price is left out of the sum; without any price the session has none either.
    total, costs = row["api_equiv_cost_usd"], [c for p in out if (c := p["api_equiv_cost_usd"]) is not None]
    rounding = 0.5e-4 + 0.5e-7 * len(costs) + 1e-9  # the export writes 4 digits for a session, 7 for a part
    if (total is None) != (not costs) or costs and not math.isclose(sum(costs), total, rel_tol=1e-9, abs_tol=rounding):
        raise ValueError(f"{where}: api_equiv_cost_usd does not add up to the api_equiv_cost_usd of the session")
    return out


def _shown(value: Any) -> str:
    """A refused value for the message; of a list or an object only the kind, as it can be nested thousands deep."""
    return type(value).__name__ if isinstance(value, (list, dict)) else repr(value)


def _check_row(obj: dict[str, Any], line_no: int, source: str) -> dict[str, Any]:
    missing = sorted(_REQUIRED_IMPORT_KEYS - set(obj.keys()))
    if missing:
        raise ValueError(f"{source}:{line_no}: missing required keys: {', '.join(missing)}")

    sv = obj.get("schema_version")
    if isinstance(sv, bool) or not isinstance(sv, str) or sv not in _SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(f"{source}:{line_no}: unsupported schema_version {_shown(sv)}")

    speed_tier = obj.get(SPEED_TIER_KEY, "standard")
    if not isinstance(speed_tier, str) or speed_tier not in _SPEED_TIERS:
        raise ValueError(f"{source}:{line_no}: speed_tier must be 'standard' or 'fast' (got {_shown(speed_tier)})")

    for sfield in ("provider", "session_id", "model", "started_at", "ended_at"):
        val = obj.get(sfield)
        if isinstance(val, bool) or not isinstance(val, str) or not val.strip():
            raise ValueError(f"{source}:{line_no}: {sfield} must be a non-empty string (got {_shown(val)})")
        try:
            val.encode("utf-8")
        except UnicodeEncodeError:
            # An escaped isolated surrogate (\ud800) parses but cannot be stored as UTF-8 (SQLite, files).
            raise ValueError(f"{source}:{line_no}: {sfield} contains an isolated UTF-16 surrogate") from None

    host_tag = sanitize_host_tag(obj.get("host_tag"))

    try:
        started_dt = parse_iso_dt(obj["started_at"], default_tz=dt.timezone.utc)
        ended_dt = parse_iso_dt(obj["ended_at"], default_tz=dt.timezone.utc)
    except ValueError as exc:
        raise ValueError(f"{source}:{line_no}: invalid timestamp ({exc})") from exc
    if ended_dt < started_dt:
        raise ValueError(f"{source}:{line_no}: ended_at {obj['ended_at']!r} is before started_at {obj['started_at']!r}")
    if started_dt < _FIRST_TIME:
        raise ValueError(f"{source}:{line_no}: started_at {obj['started_at']!r} is before 1970")
    if ended_dt > dt.datetime.now(dt.timezone.utc) + _CLOCK_SLACK:
        raise ValueError(f"{source}:{line_no}: ended_at {obj['ended_at']!r} is in the future by the clock of this computer")

    parsed_ints: dict[str, int] = {}
    for ifield in _INT_FIELDS:
        v = obj.get(ifield)
        if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > _MAX_COUNTER:
            raise ValueError(
                f"{source}:{line_no}: {ifield} must be an integer in [0, 2**53-1] (got {_shown(v)[:40]})"
            )
        parsed_ints[ifield] = v

    notes: dict[str, int] = {}
    for k in _CACHE_NOTES if sv == LEDGER_SCHEMA_VERSION else ():
        v = obj.get(k, 0)
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= parsed_ints["cache_write"]:
            raise ValueError(f"{source}:{line_no}: {k} must be an integer in [0, cache_write]")
        if v:
            notes[k] = v

    cost_raw = obj.get("api_equiv_cost_usd")
    if cost_raw is None:
        cost_val: Optional[float] = None
    else:
        try:
            if isinstance(cost_raw, bool) or not isinstance(cost_raw, (int, float)):
                raise TypeError
            cost_val = float(cost_raw)  # an integer beyond float range raises OverflowError here
        except (TypeError, OverflowError):
            cost_val = math.nan
        if not math.isfinite(cost_val) or not 0 <= cost_val <= _MAX_COST_USD:
            raise ValueError(
                f"{source}:{line_no}: api_equiv_cost_usd must be null or finite >= 0 and at most {_MAX_COST_USD:,.0f} "
                f"(got {_shown(cost_raw)[:40]})"
            )

    parsed = {
        "schema_version": sv,
        "provider": obj["provider"].strip().lower(),
        "session_id": obj["session_id"].strip(),
        "host_tag": host_tag,
        "model": obj["model"].strip(),
        "started_at": obj["started_at"].strip(),
        "ended_at": obj["ended_at"].strip(),
        "_ended_epoch": ended_dt.timestamp(),
        **parsed_ints,
        **notes,
        "api_equiv_cost_usd": cost_val,
    }
    if speed_tier == "fast":
        parsed[SPEED_TIER_KEY] = "fast"
    return parsed


class _DuplicateKeyError(ValueError):
    pass


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _DuplicateKeyError(k)
        out[k] = v
    return out


def load_imported_ledgers(paths: Iterable[Path]) -> list[dict[str, Any]]:
    """Load and validate one or more exported JSONL ledger files. A symbolic link is followed: the user names it."""
    rows: list[dict[str, Any]] = []
    for raw_p in paths or ():
        p = Path(raw_p)
        try:
            with p.open("rb") as f:
                raw = f.read(MAX_LEDGER_BYTES + 1)
        except OSError as exc:
            raise ValueError(f"cannot read imported ledger {p}: {exc}") from exc
        if len(raw) > MAX_LEDGER_BYTES:
            raise ValueError(f"imported ledger {p} is larger than {MAX_LEDGER_BYTES // 2**20} MiB; split it by lines "
                             "and give --import-ledger several times")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            lineno = len((raw[:exc.start].decode("utf-8") + "?").splitlines())
            raise ValueError(f"{p}:{lineno}: not valid UTF-8") from None
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            rows.append(parse_ledger_row(stripped, line_no=lineno, source=str(p)))
    return rows


def _row_score_from_ledger(row: dict[str, Any]) -> tuple[int, float]:
    total_tok = (
        int(row["uncached_input"])
        + int(row["cache_write"])
        + int(row["cached_read"])
        + int(row["visible_output"])
        + int(row["reasoning_output"])
    )
    return (total_tok, float(row.get("_ended_epoch") or 0.0))


def _session_record_score(records: list[SessionRecord]) -> tuple[int, float]:
    total_tok = sum(r.buckets.total_measured_tokens for r in records)
    max_ep = max((float(r.epoch_sec or 0.0) for r in records), default=0.0)
    return (total_tok, max_ep)


def _session_dict_score(records: list[dict[str, Any]]) -> tuple[int, float]:
    total_tok = 0
    max_ep = 0.0
    for r in records:
        bk = r.get("buckets") or {}
        u_in = int(bk.get("uncached_input") or 0)
        c_wr = int(bk.get("cache_write") or 0)
        c_rd = int(bk.get("cached_read") if bk.get("cached_read") is not None else (bk.get("cache_read") or 0))
        if bk.get("generated_output") is not None:
            g_out = int(bk.get("generated_output") or 0)
        else:
            g_out = int(bk.get("visible_output") or 0) + int(bk.get("reasoning_output") or 0)
        total_tok += u_in + c_wr + c_rd + g_out
        ep = float(r.get("epoch_sec") or 0.0)
        if ep <= 0 and isinstance(r.get("timestamp"), str) and r["timestamp"].strip():
            try:
                ep = parse_iso_dt(r["timestamp"], default_tz=dt.timezone.utc).timestamp()
            except ValueError:
                ep = 0.0
        if ep > max_ep:
            max_ep = ep
    return (total_tok, max_ep)


def imported_row_to_session_record(row: dict[str, Any]) -> SessionRecord:
    """Convert a validated imported ledger row (or one of its parts) to a path-free MEASURED 4_bucket SessionRecord."""
    ended_dt = parse_iso_dt(row["ended_at"], default_tz=dt.timezone.utc)
    local_day = ended_dt.astimezone(resolve_local_tz()).strftime("%Y-%m-%d")
    return SessionRecord(
        session_id=row["session_id"],
        provider=row["provider"],
        model=row["model"],
        status="MEASURED",
        bucket_fidelity="4_bucket",
        day=local_day,
        timestamp=row["ended_at"],
        epoch_sec=ended_dt.timestamp(),
        speed_tier=row.get(SPEED_TIER_KEY) or "standard",
        cwd=None,
        request_count=int(row["turn_count"]),
        buckets=TokenBuckets(
            uncached_input=int(row["uncached_input"]),
            cache_write=int(row["cache_write"]),
            cached_read=int(row["cached_read"]),
            visible_output=int(row["visible_output"]),
            reasoning_output=int(row["reasoning_output"]),
            **{k: row[k] for k in _CACHE_NOTES if row.get(k)},
        ),
        lane=f"host:{row['host_tag']}" if row.get("host_tag") else "Non-Git",
        host_tag=row.get("host_tag"),
        imported_cost_usd=row.get("api_equiv_cost_usd"),
        imported_started_at=row["started_at"],
        imported_commits=list(row.get("commits") or ()),
        imported_commit_link=row.get("commit_link"),
    )


def imported_row_to_session_records(row: dict[str, Any]) -> list[SessionRecord]:
    """The records of one imported session: one per part, or the row itself. The host label is that of the row."""
    return [imported_row_to_session_record({**p, "host_tag": row.get("host_tag")}) for p in row.get(PARTS_KEY) or (row,)]


# Up to version 3.1.3 the start in an export was the last request of a record, now it is the first one.
_NO_MEASUREMENT = ("host_tag", "_ended_epoch", "started_at")


def _starts_and_host(row: dict[str, Any]) -> tuple[list[dt.datetime], str]:
    return [_time(r["started_at"]) for r in (row, *(row.get(PARTS_KEY) or ()))], row.get("host_tag") or ""


def _measurement(row: dict[str, Any]) -> dict[str, Any]:
    """Everything a row asserts about the session except its start and which host label carried it. The name of a model
    that is not public counts as one word: up to version 3.1.2 it was written out, and its alias differs by computer."""
    out = {k: v for k, v in row.items() if k not in _NO_MEASUREMENT}
    if not is_public_model_id(out["model"]) or out["model"].startswith("local-model-"):
        out["model"] = "local-model"
    if PARTS_KEY in out:
        out[PARTS_KEY] = sorted((_measurement(p) for p in out[PARTS_KEY]), key=lambda p: json.dumps(p, sort_keys=True))
    return out


def _detail(row: dict[str, Any]) -> tuple[str, int]:
    """Of two exports of the same state, the newer format and then the one with more commit links says more."""
    return row["schema_version"], sum(len(p.get("commits") or ()) for p in row.get(PARTS_KEY) or ())


def _dedup_imported_rows(rows: list[dict[str, Any]]) -> tuple[dict[tuple[str, str], dict[str, Any]], int]:
    """Keep the larger/newer row per (provider, session_id); refuse equal-score rows that disagree.

    Equal-score rows with identical measurements (the same session carried under different host labels, or exported
    before and after version 3.1.3) resolve to the earliest start and then the smallest host label, so the result
    never depends on file order.
    """
    best: dict[tuple[str, str], dict[str, Any]] = {}
    dups = 0
    for r in rows:
        key = _session_key(r["provider"], r["session_id"])
        prev = best.get(key)
        if prev is None:
            best[key] = r
            continue
        dups += 1
        s_new, s_prev = ((_row_score_from_ledger(x), _detail(x)) for x in (r, prev))
        if s_new > s_prev:
            best[key] = r
        elif s_new == s_prev:
            if _measurement(r) != _measurement(prev):
                diff = sorted(k for k in set(r) | set(prev)
                              if k not in _NO_MEASUREMENT and r.get(k) != prev.get(k))
                raise ValueError(
                    f"imported ledgers conflict for {key[0]} session {prev['session_id']!r}: two rows with the same "
                    f"token totals and end time disagree on {', '.join(diff)} "
                    f"(host_tag {prev.get('host_tag')!r} vs {r.get('host_tag')!r}); remove one of the rows"
                )
            best[key] = min(prev, r, key=_starts_and_host)
    return best, dups


def merge_sessions_with_ledgers(
    local_sessions: list[SessionRecord],
    ledger_paths: Iterable[Path],
) -> tuple[list[SessionRecord], dict[str, Any]]:
    """Merge local SessionRecords with imported ledger JSONL files, deduplicating by (provider, session_id)."""
    paths = [Path(p) for p in (ledger_paths or ())]
    if not paths:
        return list(local_sessions), {
            "files_imported": 0,
            "raw_imported_rows": 0,
            "merged_imported_sessions": 0,
            "deduplicated_rows": 0,
            "host_tags": [],
        }
    imported_raw = load_imported_ledgers(paths)
    best_imported, imp_dups = _dedup_imported_rows(imported_raw)

    local_by_key: dict[tuple[str, str], list[SessionRecord]] = {}
    passthrough: list[SessionRecord] = []
    for s in local_sessions:
        if s.status == "MEASURED" and s.bucket_fidelity == "4_bucket":
            key = _session_key(s.provider, s.session_id)
            local_by_key.setdefault(key, []).append(s)
        else:
            passthrough.append(s)

    merged: list[SessionRecord] = list(passthrough)
    cross_dups = 0
    added_imported = 0
    used_hosts: set[str] = set()

    for key, loc_recs in local_by_key.items():
        imp = best_imported.pop(key, None)
        if imp is None:
            merged.extend(loc_recs)
        else:
            cross_dups += 1
            if _row_score_from_ledger(imp) > _session_record_score(loc_recs):
                merged.extend(imported_row_to_session_records(imp))
                added_imported += 1
                if imp.get("host_tag"):
                    used_hosts.add(str(imp["host_tag"]))
            else:
                merged.extend(loc_recs)

    for key in sorted(best_imported):
        imp = best_imported[key]
        merged.extend(imported_row_to_session_records(imp))
        added_imported += 1
        if imp.get("host_tag"):
            used_hosts.add(str(imp["host_tag"]))

    return merged, {
        "files_imported": len(paths),
        "raw_imported_rows": len(imported_raw),
        "merged_imported_sessions": added_imported,
        "deduplicated_rows": imp_dups + cross_dups,
        "host_tags": sorted(used_hosts),
    }


def merge_session_dicts_with_ledgers(
    local_rows: list[dict[str, Any]],
    ledger_paths: Iterable[Path],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Merge SessionRecord.to_dict() rows with imported ledgers, deduplicating by (provider, session_id)."""
    paths = [Path(p) for p in (ledger_paths or ())]
    if not paths:
        return list(local_rows), {
            "files_imported": 0,
            "raw_imported_rows": 0,
            "merged_imported_sessions": 0,
            "deduplicated_rows": 0,
            "host_tags": [],
        }
    imported_raw = load_imported_ledgers(paths)
    best_imported, imp_dups = _dedup_imported_rows(imported_raw)

    local_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []
    for r in local_rows:
        if r.get("status") == "MEASURED" and r.get("bucket_fidelity") == "4_bucket":
            key = _session_key(r.get("provider"), r.get("session_id"))
            local_by_key.setdefault(key, []).append(r)
        else:
            passthrough.append(r)

    merged: list[dict[str, Any]] = list(passthrough)
    cross_dups = 0
    added_imported = 0
    used_hosts: set[str] = set()

    for key, loc_recs in local_by_key.items():
        imp = best_imported.pop(key, None)
        if imp is None:
            merged.extend(loc_recs)
        else:
            cross_dups += 1
            if _row_score_from_ledger(imp) > _session_dict_score(loc_recs):
                merged.extend(rec.to_dict() for rec in imported_row_to_session_records(imp))
                added_imported += 1
                if imp.get("host_tag"):
                    used_hosts.add(str(imp["host_tag"]))
            else:
                merged.extend(loc_recs)

    for key in sorted(best_imported):
        imp = best_imported[key]
        merged.extend(rec.to_dict() for rec in imported_row_to_session_records(imp))
        added_imported += 1
        if imp.get("host_tag"):
            used_hosts.add(str(imp["host_tag"]))

    return merged, {
        "files_imported": len(paths),
        "raw_imported_rows": len(imported_raw),
        "merged_imported_sessions": added_imported,
        "deduplicated_rows": imp_dups + cross_dups,
        "host_tags": sorted(used_hosts),
    }
