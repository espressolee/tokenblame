"""Read-only multi-agent token harvesters with retention-safe append-only archive."""
from __future__ import annotations

from collections import Counter
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import tempfile
from typing import Any, Iterator, Optional
from urllib.parse import quote, unquote, urlparse

from tokenblame.config import looks_absolute, path_flavour, path_key
from tokenblame.fsutil import open_private_file, sqlite_uri
from tokenblame.telemetry import detect_retry_loop
from tokenblame.schema import SessionRecord, TokenBuckets, is_placeholder_model, resolve_local_tz

CACHE_SCHEMA_VERSION = 2
# v2.3: new parsed fields (result_candidates, forensics turns/early_turns/max_streak/max_repeat, Claude
# thinking/ttl/compactions, thinking char fallback, Antigravity per-step-day split); v2.2 rows must re-parse.
# v2.4: forensics.retry_window (windowed RETRY_LOOP from per-turn tool outcomes); v2.3 rows must re-parse.
# v2.6: aligned with TokenBlame v2.6.0 release.
PARSER_REVISION = "v2.6"
COMMIT_STDOUT_RE = re.compile(
    r"\[(?:[\w./-]+(?:\s+\(root-commit\))?|detached HEAD)\s+([0-9a-f]{7,40})\]\s+\S"
)
_SAFE_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SHELL_TOOL_NAMES = frozenset({
    "bash",
    "run_command",
    "run_shell_command",
    "exec_command",
    "shell",
    "shell_command",
    "terminal",
    "container.exec",
})
_SAFE_CMD_VERBS = frozenset({
    "git", "pytest", "unittest", "python", "python3", "uv", "uvx", "pip",
    "npm", "npx", "pnpm", "yarn", "bun", "node", "deno", "tsc", "vitest", "jest", "eslint",
    "cargo", "rustc", "go", "make", "cmake", "ninja", "ruff", "mypy", "flake8", "black",
    "rg", "grep", "find", "ls", "cat", "head", "tail", "sed", "awk", "jq", "wc", "diff",
    "curl", "gh", "docker", "kubectl", "swift", "xcodebuild", "gradle", "mvn",
    "dotnet", "ruby", "bundle", "php", "composer", "bash", "sh", "zsh",
})
_WRAPPER_VERBS = frozenset({"env", "time", "nohup", "timeout", "nice", "command"})


def _extract_safe_cmd_verb(raw_cmd: str) -> Optional[str]:
    """Extract an allowlisted command verb (e.g. `pytest`, `git`) without leaking paths or args."""
    if not raw_cmd:
        return None
    first_seg = re.split(r"\s*(?:&&|\|\||;|\||\n)\s*", raw_cmd.strip())
    for seg in first_seg:
        seg = seg.strip()
        if not seg:
            continue
        try:
            toks = shlex.split(seg)
        except ValueError:
            toks = seg.split()
        idx = 0
        while idx < len(toks):
            t = toks[idx]
            if "=" in t and not t.startswith("-"):
                idx += 1
                continue
            base = t.rsplit("/", 1)[-1].lower()
            if base == "cd":
                idx = len(toks)
                break
            if base in _WRAPPER_VERBS:
                idx += 1
                continue
            if base in ("python", "python3") and idx + 2 < len(toks) and toks[idx + 1] == "-m":
                mod_base = toks[idx + 2].split(".", 1)[0].lower()
                if mod_base in _SAFE_CMD_VERBS:
                    return mod_base
            if base == "uv" and idx + 2 < len(toks) and toks[idx + 1] == "run":
                sub_base = toks[idx + 2].rsplit("/", 1)[-1].lower()
                if sub_base in _SAFE_CMD_VERBS:
                    return sub_base
            if base in _SAFE_CMD_VERBS:
                return "python3" if base == "python" else base
            return "cmd"
    return None


def _safe_tool_label(raw_name: Any, raw_input: Any = None) -> Optional[str]:
    """Return privacy-safe tool basename (`Bash:pytest`, `Edit`, `Read`) with zero args/paths."""
    if not raw_name:
        return None
    clean_name = _SAFE_TOOL_NAME_RE.sub("", str(raw_name).strip())[:36]
    if not clean_name:
        return None
    if clean_name.lower() not in _SHELL_TOOL_NAMES:
        return clean_name

    inp_obj = raw_input
    if isinstance(inp_obj, str):
        s = inp_obj.strip()
        if s.startswith("{"):
            try:
                inp_obj = json.loads(s)
            except ValueError:
                inp_obj = {"command": s}
        else:
            inp_obj = {"command": s}
    cmd_str = ""
    if isinstance(inp_obj, dict):
        for k in ("command", "cmd", "CommandLine", "script"):
            v = inp_obj.get(k)
            if isinstance(v, str) and v.strip():
                cmd_str = v
                break
            if isinstance(v, list) and v:
                cmd_str = " ".join(str(x) for x in v[:4])
                break
    verb = _extract_safe_cmd_verb(cmd_str)
    prefix = "Bash" if clean_name.lower() == "bash" else clean_name
    return f"{prefix}:{verb}" if verb else prefix


# Deliverable files a session can be linked to (RESULT_FILE tier). The harvest keeps only these file
# names; which directories count is the opt-in TOKENBLAME_RESULT_ROOTS setting, applied by the joiner,
# so a settings change needs no re-parse.
_DELIVERABLE_NAME_RE = re.compile(
    r"^(?:REPORT\.md|[^/]+_REPORT\.md|READOUT[^/]*\.json|AUTOPSY\.md|REVIEW_[^/]+\.md)$"
)
_DELIVERABLE_WRITE_TOOLS = frozenset({"write", "edit", "multiedit", "notebookedit"})
_PATCH_TARGET_RE = re.compile(r"^\*\*\* (?:Add|Update) File: (.+?)\s*$", re.M)
_CODEX_CALL_FAILED_RE = re.compile(r"exit(?:_code|ed with code)\W{0,4}[1-9]|verification failed", re.I)
_SHELL_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", ";;"})
_SIMPLE_WORD_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,40}$")
REPORT_PATH_FLAG = "--report-path"


def deliverable_target(path: Any, cwd: Optional[str] = None) -> Optional[str]:
    """Normalized absolute path when `path` names a deliverable file (REPORT.md, *_REPORT.md, READOUT*.json,
    AUTOPSY.md, REVIEW_*.md), else None. A relative path resolves against an absolute cwd; `~` is rejected."""
    if not isinstance(path, str) or not path.strip():
        return None
    p = path.strip()
    if p.startswith("~"):
        return None
    if looks_absolute(p):
        mod = path_flavour(p)
    else:
        if not cwd or not looks_absolute(cwd):
            return None
        mod = path_flavour(cwd)
        p = mod.join(str(cwd), p)
    # The transcript's own path rules, never the host's: os.path on Windows would rewrite `/home/x`.
    p = mod.normpath(p)
    return p if _DELIVERABLE_NAME_RE.match(mod.basename(p)) else None


def _shell_command_text(raw_input: Any) -> str:
    inp = raw_input
    if isinstance(inp, str):
        s = inp.strip()
        if not s.startswith("{"):
            return s
        try:
            inp = json.loads(s)
        except ValueError:
            return s
    if not isinstance(inp, dict):
        return ""
    for k in ("command", "cmd", "CommandLine", "script"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return v
        if isinstance(v, list) and v:
            parts = [str(x) for x in v]
            return parts[-1] if len(parts) >= 3 and parts[-2] in ("-c", "-lc") else shlex.join(parts)
    return ""


def _report_claim_from_segment(seg: list[str]) -> Optional[dict[str, Any]]:
    i = 0
    while i < len(seg) and "=" in seg[i] and not seg[i].startswith("-"):
        i += 1  # leading VAR=value assignments
    words: list[str] = []
    while i < len(seg) and not seg[i].startswith("-") and len(words) < 4:
        w = os.path.basename(seg[i]) if not words else seg[i]
        if not _SIMPLE_WORD_RE.match(w):
            break
        words.append(w)
        i += 1
    if not words:
        return None
    report: Optional[str] = None
    opts: dict[str, str] = {}
    j = i
    while j < len(seg):
        t = seg[j]
        nxt = seg[j + 1] if j + 1 < len(seg) else None
        if t == REPORT_PATH_FLAG:
            report = nxt
            j += 2
            continue
        if t.startswith(REPORT_PATH_FLAG + "="):
            report = t.split("=", 1)[1]
        elif t.startswith("--") and "=" in t:
            k, v = t.split("=", 1)
            if _SIMPLE_WORD_RE.match(v):
                opts[k] = v
        elif t.startswith("--") and nxt is not None and not nxt.startswith("-"):
            if _SIMPLE_WORD_RE.match(nxt):
                opts[t] = nxt  # free text (bodies, subjects with spaces) is never kept
            j += 2
            continue
        j += 1
    if not report:
        return None
    return {"path": report, "via": "report", "words": words, "opts": opts}


def report_path_claims(command: str) -> list[dict[str, Any]]:
    """`--report-path <file>` claims in a shell command, one per command segment, with the segment's leading
    command words and its simple `--flag value` options (free-text values are dropped). The joiner keeps a
    claim only when it matches the opt-in TOKENBLAME_REPORT_COMMAND. Unbalanced quotes give no claim."""
    if not command or REPORT_PATH_FLAG not in command:
        return []
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return []
    out: list[dict[str, Any]] = []
    seg: list[str] = []
    for t in toks + [";"]:
        if t in _SHELL_SEPARATORS:
            claim = _report_claim_from_segment(seg)
            if claim:
                out.append(claim)
            seg = []
        else:
            seg.append(t)
    return out


def _result_candidates_from_tool(raw_name: Any, raw_input: Any, cwd: Optional[str]) -> list[dict[str, Any]]:
    """Deliverables a tool call writes (Write/Edit/MultiEdit/NotebookEdit target, apply_patch Add/Update
    header) or names as the session's own report (`--report-path`). Reads, listings and mentions give []."""
    name = str(raw_name or "").strip().lower()
    out: list[dict[str, Any]] = []
    if name in _DELIVERABLE_WRITE_TOOLS and isinstance(raw_input, dict):
        t = deliverable_target(raw_input.get("file_path") or raw_input.get("notebook_path"), cwd)
        if t:
            out.append({"path": t, "via": "write"})
    elif name == "apply_patch":
        if isinstance(raw_input, str):
            text = raw_input
        elif isinstance(raw_input, dict):
            text = str(raw_input.get("input") or raw_input.get("patch") or "")
        else:
            text = ""
        for c in _PATCH_TARGET_RE.findall(text):
            t = deliverable_target(c, cwd)
            if t:
                out.append({"path": t, "via": "write"})
    elif name in _SHELL_TOOL_NAMES:
        for claim in report_path_claims(_shell_command_text(raw_input)):
            t = deliverable_target(claim["path"], cwd)
            if t:
                out.append({**claim, "path": t})
    uniq: list[dict[str, Any]] = []
    for c in out:
        if c not in uniq:
            uniq.append(c)
    return uniq


def _add_result_candidate(rec: SessionRecord, cand: dict[str, Any]) -> None:
    if cand not in rec.result_candidates:
        rec.result_candidates.append(cand)


_EXIT_CODE_RE = re.compile(r"(?:exit(?:ed with)? code|exit_code|returncode)\s*[:=]?\s*(-?\d+)", re.IGNORECASE)


def _classify_tool_outcome(text_or_obj: Any, *, explicit_result_present: bool = True) -> str:
    """Classify a paired tool result into `'error' | 'success' | 'unknown'` without storing content.

    Never treats numeric HTTP `status` (e.g. `status=200`) as a shell exit code, and never counts
    unobserved / missing results as `'success'`.
    """
    if not explicit_result_present or text_or_obj is None:
        return "unknown"
    if isinstance(text_or_obj, dict):
        if text_or_obj.get("is_error") is True or text_or_obj.get("isError") is True:
            return "error"
        raw_status = text_or_obj.get("status")
        if isinstance(raw_status, str):
            st_l = raw_status.strip().lower()
            if st_l in ("error", "failed", "failure"):
                return "error"
            if st_l in ("ok", "success", "succeeded", "completed"):
                return "success"
        for k in ("exitCode", "exit_code", "returncode"):
            v = text_or_obj.get(k)
            if isinstance(v, int) and not isinstance(v, bool):
                return "error" if v != 0 else "success"
        if text_or_obj.get("is_error") is False or text_or_obj.get("isError") is False:
            # Also check nested content/output text for explicit shell exit code
            for tk in ("content", "output", "text"):
                tv = text_or_obj.get(tk)
                if isinstance(tv, str):
                    sub = _classify_tool_outcome(tv, explicit_result_present=True)
                    if sub == "error":
                        return "error"
            return "success"
        for tk in ("content", "output", "result", "text"):
            if tk in text_or_obj and text_or_obj[tk] is not None:
                return _classify_tool_outcome(text_or_obj[tk], explicit_result_present=True)
        return "unknown"
    if isinstance(text_or_obj, list):
        saw_explicit_ok = False
        for item in text_or_obj:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                sub = _classify_tool_outcome(item["text"], explicit_result_present=True)
                if sub == "error":
                    return "error"
                if sub == "success":
                    saw_explicit_ok = True
            elif isinstance(item, str):
                sub = _classify_tool_outcome(item, explicit_result_present=True)
                if sub == "error":
                    return "error"
                if sub == "success":
                    saw_explicit_ok = True
        return "success" if saw_explicit_ok else "unknown"
    if isinstance(text_or_obj, str):
        m = _EXIT_CODE_RE.search(text_or_obj[:400])
        if m:
            try:
                return "error" if int(m.group(1)) != 0 else "success"
            except ValueError:
                return "unknown"
        return "unknown"
    return "unknown"


def _extract_nonzero_exit(text_or_obj: Any) -> bool:
    """Backward-compatible boolean helper returning True iff outcome is `'error'`."""
    return _classify_tool_outcome(text_or_obj, explicit_result_present=True) == "error"


def _fingerprint(obj: Any) -> Optional[str]:
    """Short in-memory hash of a tool call's arguments or result, used only to tell 'the same command' and 'the
    same result' apart inside one parse; it is never stored in a record, the cache or any report."""
    if obj is None:
        return None
    if isinstance(obj, str):
        s = obj
    else:
        try:
            s = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            s = str(obj)
    return hashlib.blake2b(s.encode("utf-8", "replace"), digest_size=8).hexdigest()


# Parts of a tool result that change on every run of the same command without saying anything about its outcome:
# timestamps, clock times, durations (`Wall time: 0.31 seconds`, `1 failed in 0.12s`), process / session / chunk
# ids and memory addresses. They are masked before a result is hashed, so a re-run that only took a different
# time is "the same result".
_VOLATILE_RESULT_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?\b"
    r"|\b\d+(?:[.,]\d+)?\s?(?:ns|us|µs|ms|s|sec|secs|seconds?|mins?|minutes?)\b"
    r"|\b(?:chunk|session|process)\s+id:?\s*[\w-]+"
    r"|\bpid[:= ]\s*\d+"
    r"|\b0x[0-9a-f]{6,}\b",
    re.IGNORECASE,
)


def _result_fingerprint(obj: Any) -> Optional[str]:
    """`_fingerprint` of a tool result with its volatile parts masked (in memory only, never stored)."""
    if obj is None:
        return None
    if isinstance(obj, str):
        s = obj
    else:
        try:
            s = json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            s = str(obj)
    return _fingerprint(_VOLATILE_RESULT_RE.sub("#", s))


def _turn_calls(
    call_ids: list[str],
    id_to_label: dict[str, str],
    paired: dict[str, tuple[str, str]],
    cmd_fp: dict[str, Optional[str]],
    res_fp: dict[str, Optional[str]],
) -> list[tuple[str, str, Optional[str], str]]:
    """One turn's calls as (label, command fp, result fp, outcome) for the windowed RETRY_LOOP detector."""
    out = []
    for cid in call_ids:
        lbl = id_to_label.get(cid)
        if lbl:
            out.append((lbl, cmd_fp.get(cid) or "", res_fp.get(cid), paired.get(cid, (lbl, "unknown"))[1]))
    return out


def _build_forensics(
    turns: list[tuple[int, int, int, int, list[str]]],
    rec: SessionRecord,
    tool_errors: Optional[Counter[str]] = None,
    tool_successes: Optional[Counter[str]] = None,
    observed_results: int = 0,
    turn_calls: Optional[list[list[tuple[str, str, Optional[str], str]]]] = None,
) -> Optional[dict[str, Any]]:
    """Summarize top 3 turn spikes, safe tool-basename counts, and observed-outcome loop classifications.

    Strict pipeline: paired call-ID outcomes -> deduplicated error/success/unknown counts -> classification.
    Never treats missing/unknown outcomes as success and never claims productivity. `turn_calls[i]` lists turn
    i's calls as (label, command fp, result fp, outcome) for the windowed RETRY_LOOP detector; None falls back to
    bare labels (every call of a label counts as the same command, outcomes unknown).
    """
    if not turns:
        return None
    retry_window = detect_retry_loop(turn_calls if turn_calls is not None else [t[4] for t in turns])
    tool_counter: Counter[str] = Counter()
    max_streak: Counter[str] = Counter()
    cur_streak: Counter[str] = Counter()

    for _, _, _, _, t_list in turns:
        turn_set = set(t_list)
        for lbl in t_list:
            tool_counter[lbl] += 1
        for lbl in list(cur_streak.keys()):
            if lbl not in turn_set:
                cur_streak[lbl] = 0
        for lbl in turn_set:
            cur_streak[lbl] += 1
            if cur_streak[lbl] > max_streak[lbl]:
                max_streak[lbl] = cur_streak[lbl]

    loop_warning: Optional[str] = None
    loop_kind: Optional[str] = None
    loop_outcome_meta: Optional[dict[str, Any]] = None
    best_loop: Optional[tuple[int, str]] = None
    for lbl, cnt in tool_counter.items():
        streak = max_streak[lbl]
        is_shell = ":" in lbl or lbl.lower() in _SHELL_TOOL_NAMES
        if (is_shell and (streak >= 5 or (cnt >= 8 and cnt >= len(turns) * 0.5))) or (streak >= 7):
            cand_score = max(streak, cnt)
            if best_loop is None or cand_score > best_loop[0]:
                best_loop = (cand_score, lbl)
    if best_loop is not None:
        lbl = best_loop[1]
        obs_err = int((tool_errors or {}).get(lbl, 0))
        obs_ok = int((tool_successes or {}).get(lbl, 0))
        obs_tot = obs_err + obs_ok
        tot_calls = max(1, tool_counter[lbl])
        unknown_cnt = max(0, tot_calls - obs_tot)
        coverage = round(min(1.0, obs_tot / tot_calls), 4)
        err_ratio = round(obs_err / obs_tot, 4) if obs_tot > 0 else None
        loop_outcome_meta = {
            "tool": lbl,
            "total_calls": tot_calls,
            "observed_error": obs_err,
            "observed_success": obs_ok,
            "unknown_outcome": unknown_cnt,
            "result_coverage": coverage,
            "error_ratio_observed": err_ratio,
        }
        if obs_err >= 3 and obs_tot > 0 and (obs_err / obs_tot) >= 0.4:
            loop_kind = "failure"
            loop_warning = f"FAILURE_LOOP({lbl} x{best_loop[0]}, err={obs_err}/{obs_tot})"
        elif obs_tot >= max(2, (tot_calls + 1) // 2) and obs_err == 0:
            loop_kind = "iteration"
            loop_warning = f"ITERATION_LOOP({lbl} x{best_loop[0]}, ok={obs_ok}/{tot_calls})"
        else:
            # Whole-session repetition alone is not a retry loop (a long healthy session repeats tools too):
            # the RETRY_LOOP label is given only when the windowed detector fires, below.
            loop_kind = "unclassified"
    if retry_window["fired"] and loop_kind in (None, "unclassified"):
        loop_kind = "unclassified"
        loop_warning = f"RETRY_LOOP({retry_window['label']} x{retry_window['count']})"

    ranked = sorted(turns, key=lambda t: (t[3], t[1]), reverse=True)[:3]
    top_spikes = [
        {
            "turn": int(t_idx),
            "out": int(out_t),
            "fresh_in": int(f_in),
            "cache_read": int(c_rd),
            "tools": list(t_list[:4]),
        }
        for t_idx, f_in, c_rd, out_t, t_list in ranked
    ]
    top_tools = dict(tool_counter.most_common(6))
    err_summary = {k: int(v) for k, v in (tool_errors or Counter()).most_common(6) if v > 0}
    early = turns[:2]
    out_fx: dict[str, Any] = {
        "top_spikes": top_spikes,
        "tool_counts": top_tools,
        "loop_warning": loop_warning,
        # Telemetry inputs: turn count, turns 1-2 prefix buckets, loop counters T (streak) and x (repeat)
        "turns": len(turns),
        "early_turns": {
            "n": len(early),
            "fresh_input": int(sum(t[1] for t in early)),
            "cached_read": int(sum(t[2] for t in early)),
        },
        "max_streak": int(max(max_streak.values(), default=0)),
        "max_repeat": int(max(tool_counter.values(), default=0)),
        "retry_window": retry_window,
    }
    if loop_kind is not None:
        out_fx["loop_kind"] = loop_kind
    if loop_outcome_meta is not None:
        out_fx["loop_outcomes"] = loop_outcome_meta
    if err_summary:
        out_fx["tool_errors"] = err_summary
    return out_fx


def extract_commit_oids_from_text(text: str) -> list[str]:
    """Extract git commit output OIDs such as `[main abc1234] msg`."""
    if not text or "]" not in text:
        return []
    return list(dict.fromkeys(COMMIT_STDOUT_RE.findall(text)))


def _to_seoul_time(ts_val: Any) -> tuple[str, str, float]:
    """Convert ISO string or epoch s/ms to (YYYY-MM-DD in local tz, ISO string, UTC epoch)."""
    if ts_val is None or ts_val == "":
        return ("unknown", "", 0.0)
    try:
        if isinstance(ts_val, (int, float)):
            sec = ts_val / 1000.0 if ts_val > 1e12 else float(ts_val)
            d = dt.datetime.fromtimestamp(sec, tz=dt.timezone.utc)
        elif isinstance(ts_val, str):
            s = ts_val.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            d = dt.datetime.fromisoformat(s)
            if d.tzinfo is None:
                d = d.replace(tzinfo=dt.timezone.utc)
        else:
            return ("unknown", "", 0.0)
        local = d.astimezone(resolve_local_tz())
        return (local.strftime("%Y-%m-%d"), local.isoformat(), d.timestamp())
    except Exception:
        return ("unknown", str(ts_val), 0.0)


def harvest_cache_path(out_dir: Path, revision: Optional[str] = None) -> Path:
    """Cache file for one parser revision.

    Another build that parses with a different PARSER_REVISION must not share this file:
    each open of a mismatched revision deletes every live row, so two revisions alternating
    on one file re-parse everything every run.
    """
    return Path(out_dir) / f"harvest_cache.{revision or PARSER_REVISION}.sqlite"


class IncrementalCache:
    """SQLite mtime/size cache + retention-safe archive for deleted CLI logs."""

    def __init__(self, db_path: Path):
        self.db_path = db_path
        # README promises owner-only (0600) artifacts: create the file 0600 before sqlite
        # opens it and tighten a pre-existing one (the cache holds session paths/records).
        # A symlinked parent/file, a hardlink or a special file is refused (OSError), never
        # followed: sqlite would otherwise overwrite the link target.
        os.close(open_private_file(db_path, os.O_RDWR))
        self.conn = sqlite3.connect(str(db_path))
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        ver = int(row[0]) if row else 0
        if ver < CACHE_SCHEMA_VERSION:
            self.conn.execute("DROP TABLE IF EXISTS file_cache")
            self.conn.execute(
                """
                CREATE TABLE file_cache (
                    path TEXT PRIMARY KEY,
                    root_kind TEXT NOT NULL DEFAULT '',
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    records_json TEXT NOT NULL,
                    source_present INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(CACHE_SCHEMA_VERSION),),
            )
        else:
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS file_cache (
                    path TEXT PRIMARY KEY,
                    root_kind TEXT NOT NULL DEFAULT '',
                    mtime_ns INTEGER NOT NULL,
                    size INTEGER NOT NULL,
                    records_json TEXT NOT NULL,
                    source_present INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        rev_row = self.conn.execute(
            "SELECT value FROM meta WHERE key = 'parser_rev'"
        ).fetchone()
        if (rev_row[0] if rev_row else "") != PARSER_REVISION:
            # Re-parse live files once on parser upgrade; preserve purged source_present=0 archives!
            self.conn.execute("DELETE FROM file_cache WHERE source_present = 1")
            self.conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('parser_rev', ?)",
                (PARSER_REVISION,),
            )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS repo_commits_cache (
                repo_root TEXT PRIMARY KEY,
                head_oid TEXT NOT NULL,
                commits_json TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS repo_survival_cache (
                repo_root TEXT PRIMARY KEY,
                head_oid TEXT NOT NULL,
                survival_json TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def get_if_fresh(self, path: Path) -> Optional[list[dict[str, Any]]]:
        try:
            st = path.stat()
        except OSError:
            return None
        row = self.conn.execute(
            "SELECT mtime_ns, size, records_json, source_present FROM file_cache WHERE path = ?",
            (str(path),),
        ).fetchone()
        if row and row[0] == st.st_mtime_ns and row[1] == st.st_size:
            if row[3] == 0:
                self.conn.execute(
                    "UPDATE file_cache SET source_present = 1 WHERE path = ?",
                    (str(path),),
                )
            return json.loads(row[2])
        return None

    def put(self, path: Path, root_kind: str, records: list[SessionRecord]) -> None:
        try:
            st = path.stat()
        except OSError:
            return
        payload = json.dumps([_record_to_cache_dict(r) for r in records])
        self.conn.execute(
            """
            INSERT INTO file_cache (path, root_kind, mtime_ns, size, records_json, source_present)
            VALUES (?, ?, ?, ?, ?, 1)
            ON CONFLICT(path) DO UPDATE SET
                root_kind = excluded.root_kind,
                mtime_ns = excluded.mtime_ns,
                size = excluded.size,
                records_json = excluded.records_json,
                source_present = 1
            """,
            (str(path), root_kind, st.st_mtime_ns, st.st_size, payload),
        )

    def collect_purged_archives(
        self, root_kind: str, seen_paths: set[str]
    ) -> tuple[list[SessionRecord], int]:
        """Recover archived sessions whose original CLI log files were deleted from disk."""
        recovered: list[SessionRecord] = []
        purged_files = 0
        rows = self.conn.execute(
            "SELECT path, records_json, source_present FROM file_cache WHERE root_kind = ?",
            (root_kind,),
        ).fetchall()
        for p_str, rjson, present in rows:
            if p_str in seen_paths:
                continue
            if present != 0:
                self.conn.execute(
                    "UPDATE file_cache SET source_present = 0 WHERE path = ?",
                    (p_str,),
                )
            purged_files += 1
            for d in json.loads(rjson):
                recovered.append(_cache_dict_to_record(d))
        return recovered, purged_files

    def get_repo_commits(self, repo_root: str, head_oid: str) -> Optional[list[dict[str, Any]]]:
        row = self.conn.execute(
            "SELECT head_oid, commits_json FROM repo_commits_cache WHERE repo_root = ?",
            (repo_root,),
        ).fetchone()
        if row and row[0] == head_oid:
            return json.loads(row[1])
        return None

    def put_repo_commits(self, repo_root: str, head_oid: str, commits: list[dict[str, Any]]) -> None:
        self.conn.execute(
            """
            INSERT INTO repo_commits_cache (repo_root, head_oid, commits_json)
            VALUES (?, ?, ?)
            ON CONFLICT(repo_root) DO UPDATE SET
                head_oid = excluded.head_oid,
                commits_json = excluded.commits_json
            """,
            (repo_root, head_oid, json.dumps(commits)),
        )

    def get_repo_survival(self, repo_root: str, head_oid: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT head_oid, survival_json FROM repo_survival_cache WHERE repo_root = ?",
            (repo_root,),
        ).fetchone()
        if row and row[0] == head_oid:
            return json.loads(row[1])
        return None

    def put_repo_survival(self, repo_root: str, head_oid: str, payload: dict[str, Any]) -> None:
        self.conn.execute(
            """
            INSERT INTO repo_survival_cache (repo_root, head_oid, survival_json)
            VALUES (?, ?, ?)
            ON CONFLICT(repo_root) DO UPDATE SET
                head_oid = excluded.head_oid,
                survival_json = excluded.survival_json
            """,
            (repo_root, head_oid, json.dumps(payload)),
        )

    def commit(self) -> None:
        self.conn.commit()

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()


def _record_to_cache_dict(r: SessionRecord) -> dict[str, Any]:
    return {
        "session_id": r.session_id,
        "provider": r.provider,
        "model": r.model,
        "speed_tier": r.speed_tier,
        "status": r.status,
        "bucket_fidelity": r.bucket_fidelity,
        "day": r.day,
        "timestamp": r.timestamp,
        "epoch_sec": r.epoch_sec,
        "cwd": r.cwd,
        "git_sha": r.git_sha,
        "git_branch": r.git_branch,
        "git_origin_url": r.git_origin_url,
        "is_sidechain": r.is_sidechain,
        "request_count": r.request_count,
        "uncached_input": r.buckets.uncached_input,
        "cache_write": r.buckets.cache_write,
        "cached_read": r.buckets.cached_read,
        "visible_output": r.buckets.visible_output,
        "reasoning_output": r.buckets.reasoning_output,
        "sqlite_reported_total": r.sqlite_reported_total,
        "estimated_input_tokens": r.estimated_input_tokens,
        "estimated_output_tokens": r.estimated_output_tokens,
        "parent_session_id": r.parent_session_id,
        "transcript_oids": r.transcript_oids,
        "result_candidates": r.result_candidates,
        "forensics": r.forensics,
    }


def _cache_dict_to_record(d: dict[str, Any]) -> SessionRecord:
    return SessionRecord(
        session_id=d["session_id"],
        provider=d["provider"],
        model=d["model"],
        speed_tier=d.get("speed_tier", "standard"),
        status=d["status"],
        bucket_fidelity=d["bucket_fidelity"],
        day=d["day"],
        timestamp=d["timestamp"],
        epoch_sec=float(d.get("epoch_sec", 0.0)),
        cwd=d.get("cwd"),
        git_sha=d.get("git_sha"),
        git_branch=d.get("git_branch"),
        git_origin_url=d.get("git_origin_url"),
        is_sidechain=bool(d.get("is_sidechain", False)),
        request_count=int(d.get("request_count", 0)),
        buckets=TokenBuckets(
            uncached_input=int(d.get("uncached_input", 0)),
            cache_write=int(d.get("cache_write", 0)),
            cached_read=int(d.get("cached_read", 0)),
            visible_output=int(d.get("visible_output", 0)),
            reasoning_output=int(d.get("reasoning_output", 0)),
        ),
        sqlite_reported_total=d.get("sqlite_reported_total"),
        estimated_input_tokens=int(d.get("estimated_input_tokens", 0)),
        estimated_output_tokens=int(d.get("estimated_output_tokens", 0)),
        parent_session_id=d.get("parent_session_id"),
        transcript_oids=list(d.get("transcript_oids") or []),
        result_candidates=[c for c in (d.get("result_candidates") or []) if isinstance(c, dict)],
        forensics=d.get("forensics"),
    )


def parse_claude_jsonl(path: Path) -> list[SessionRecord]:
    """Parse one Claude Code JSONL file, deduplicating streaming chunks by requestId."""
    dedup: dict[str, tuple[str, str, dict[str, Any], str, Optional[str], Optional[str], bool, list[str]]] = {}
    session_id = path.stem
    transcript_oids: list[str] = []
    tool_id_to_label: dict[str, str] = {}
    paired_outcomes: dict[str, tuple[str, str]] = {}
    observed_results = 0
    # Per-request first line / first time / thinking text, and compact boundaries (line indexes)
    extra: dict[str, dict[str, Any]] = {}
    boundaries: list[int] = []
    # (requestId, tool_use id, candidate); kept only when that tool_use got a tool_result that is not an error
    rf_cands: list[tuple[str, str, dict[str, Any]]] = []
    result_ids: set[str] = set()
    error_ids: set[str] = set()
    req_tool_ids: dict[str, list[str]] = {}  # requestId -> tool_use ids (per-turn calls for RETRY_LOOP)
    call_cmd_fp: dict[str, Optional[str]] = {}  # tool_use id -> argument hash (in memory only)
    call_res_fp: dict[str, Optional[str]] = {}  # tool_use id -> result hash (in memory only)
    req_anon_calls: dict[str, list[tuple[str, str, Optional[str], str]]] = {}  # tool_use blocks without an id

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if "] " in line:
                    for oid in extract_commit_oids_from_text(line):
                        if oid not in transcript_oids:
                            transcript_oids.append(oid)
                has_usage = '"usage"' in line
                has_tool_res = '"tool_result"' in line
                if '"compact_boundary"' in line and not has_usage:
                    try:
                        cb = json.loads(line)
                    except ValueError:
                        cb = None
                    if isinstance(cb, dict) and cb.get("subtype") == "compact_boundary":
                        boundaries.append(idx)
                        continue
                if not has_usage and not has_tool_res:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                msg = d.get("message")
                if not isinstance(msg, dict):
                    continue
                if has_tool_res:
                    content = msg.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                                tid = str(blk.get("tool_use_id") or "")
                                if tid:
                                    result_ids.add(tid)
                                    call_res_fp[tid] = _result_fingerprint(blk.get("content"))
                                    if blk.get("is_error") is True or blk.get("isError") is True:
                                        error_ids.add(tid)
                                lbl = tool_id_to_label.get(tid) if tid else None
                                if not tid or not lbl:
                                    continue
                                outcome = _classify_tool_outcome(blk, explicit_result_present=True)
                                if outcome == "unknown" and "is_error" not in blk and "isError" not in blk:
                                    # Claude Code marks every failed tool_result `is_error: true` and omits the key
                                    # on success for non-Bash tools (Read, Edit, Write, WebFetch, Agent, MCP, ...):
                                    # a paired result without it is an observed success, not an unknown outcome.
                                    outcome = "success"
                                if outcome in ("error", "success"):
                                    # Deduplicate repeated tool_result blocks by call ID; error dominates if conflicting
                                    prev = paired_outcomes.get(tid)
                                    if prev is None or (prev[1] != "error" and outcome == "error"):
                                        paired_outcomes[tid] = (lbl, outcome)
                                    observed_results = len(paired_outcomes)
                if not has_usage:
                    continue
                model = msg.get("model")
                usage = msg.get("usage")
                if not model or model == "<synthetic>" or not isinstance(usage, dict):
                    continue
                if d.get("sessionId"):
                    session_id = d["sessionId"]
                speed_tier = "fast" if usage.get("speed") == "fast" else "standard"
                req_id = d.get("requestId") or msg.get("id") or f"line-{idx}"
                prev_tools = dedup[req_id][7] if req_id in dedup else []
                cur_tools = list(prev_tools)
                content = msg.get("content")
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            lbl = _safe_tool_label(blk.get("name"), blk.get("input"))
                            if lbl:
                                tid = str(blk.get("id") or "")
                                if tid:
                                    tool_id_to_label[tid] = lbl
                                    call_cmd_fp[tid] = _fingerprint(blk.get("input"))
                                    ids = req_tool_ids.setdefault(req_id, [])
                                    if tid not in ids:
                                        ids.append(tid)
                                elif lbl not in prev_tools:
                                    # a call with no id cannot be paired with a result: outcome unknown
                                    req_anon_calls.setdefault(req_id, []).append(
                                        (lbl, _fingerprint(blk.get("input")) or "", None, "unknown"))
                                if lbl not in cur_tools:
                                    cur_tools.append(lbl)
                            rf_tid = str(blk.get("id") or "")
                            if rf_tid:
                                for cand in _result_candidates_from_tool(blk.get("name"), blk.get("input"), d.get("cwd")):
                                    rf_cands.append((req_id, rf_tid, cand))
                ex = extra.setdefault(req_id, {"first_idx": idx, "first_ts": d.get("timestamp") or "",
                                               "think_chars": 0, "think_blocks": 0, "lines": set()})
                line_id = d.get("uuid") or f"line-{idx}"
                if line_id not in ex["lines"] and isinstance(content, list):
                    ex["lines"].add(line_id)
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "thinking":
                            ex["think_blocks"] += 1
                            ex["think_chars"] += len(blk.get("thinking") or "")
                dedup[req_id] = (
                    model,
                    speed_tier,
                    usage,
                    d.get("timestamp") or "",
                    d.get("cwd"),
                    d.get("gitBranch"),
                    bool(d.get("isSidechain", False)),
                    cur_tools,
                )
    except OSError:
        return []

    if not dedup:
        return []

    grouped: dict[tuple[str, str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    outcomes_by_key: dict[tuple[str, str, str], list[list[tuple[str, str, Optional[str], str]]]] = {}
    # Per-key thinking counters and per-request timing rows for the TTL cliff / compaction windows
    think_by_key: dict[tuple[str, str, str], dict[str, int]] = {}
    req_rows: list[dict[str, Any]] = []
    req_key: dict[str, tuple[str, str, str]] = {}
    for req_id, (model, speed_tier, usage, ts, cwd, branch, is_side, req_tools) in dedup.items():
        day, iso_ts, epoch_sec = _to_seoul_time(ts)
        key = (model, day, speed_tier)
        req_key[req_id] = key
        rec = grouped.get(key)
        if rec is None:
            rec = SessionRecord(
                session_id=session_id,
                provider="claude",
                model=model,
                speed_tier=speed_tier,
                status="MEASURED",
                bucket_fidelity="4_bucket",
                day=day,
                timestamp=iso_ts,
                epoch_sec=epoch_sec,
                cwd=cwd,
                git_branch=branch,
                is_sidechain=is_side,
            )
            grouped[key] = rec
            turns_by_key[key] = []
        if epoch_sec > 0 and (rec.epoch_sec == 0 or epoch_sec > rec.epoch_sec):
            rec.epoch_sec = epoch_sec
            rec.timestamp = iso_ts
        rec.request_count += 1
        out_det = usage.get("output_tokens_details") or {}
        outp = int(usage.get("output_tokens") or 0)
        reas = int(out_det.get("thinking_tokens") or 0)
        u_in = int(usage.get("input_tokens") or 0)
        c_wr = int(usage.get("cache_creation_input_tokens") or 0)
        c_rd = int(usage.get("cache_read_input_tokens") or 0)
        rec.buckets.uncached_input += u_in
        rec.buckets.cache_write += c_wr
        rec.buckets.cached_read += c_rd
        # thinking_tokens stays the only reasoning source when reported. Only when a request carries
        # thinking text but no thinking_tokens is ~chars/4 (capped at output_tokens) moved from visible to
        # reasoning, and the request is counted as CHAR_FALLBACK; generated_output is unchanged.
        ex = extra.get(req_id) or {}
        th = think_by_key.setdefault(key, {"blocks": 0, "token_count_requests": 0, "char_fallback_requests": 0,
                                           "char_fallback_chars": 0, "char_fallback_est_tokens": 0})
        th["blocks"] += int(ex.get("think_blocks") or 0)
        if reas > 0:
            th["token_count_requests"] += 1
        elif ex.get("think_chars"):
            est = min(outp, -(-int(ex["think_chars"]) // 4))
            reas = est
            th["char_fallback_requests"] += 1
            th["char_fallback_chars"] += int(ex["think_chars"])
            th["char_fallback_est_tokens"] += est
        # Anthropic usage.output_tokens already includes thinking_tokens; avoid double-counting.
        rec.buckets.visible_output += max(0, outp - reas)
        rec.buckets.reasoning_output += reas
        turns_by_key[key].append((rec.request_count, u_in + c_wr, c_rd, max(outp, reas), req_tools))
        outcomes_by_key.setdefault(key, []).append(
            _turn_calls(req_tool_ids.get(req_id, []), tool_id_to_label, paired_outcomes, call_cmd_fp, call_res_fp)
            + req_anon_calls.get(req_id, []))
        cc = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
        req_rows.append({"key": key, "idx": int(ex.get("first_idx", 0)),
                         "start": _to_seoul_time(ex.get("first_ts") or ts)[2], "end": epoch_sec, "cw": c_wr,
                         "cw5": int(cc.get("ephemeral_5m_input_tokens") or 0),
                         "cw1h": int(cc.get("ephemeral_1h_input_tokens") or 0), "read": "Read" in req_tools})
        if cwd and not rec.cwd:
            rec.cwd = cwd
        if branch and not rec.git_branch:
            rec.git_branch = branch

    tool_errors: Counter[str] = Counter()
    tool_successes: Counter[str] = Counter()
    for lbl, outcome in paired_outcomes.values():
        if outcome == "error":
            tool_errors[lbl] += 1
        elif outcome == "success":
            tool_successes[lbl] += 1

    req_rows.sort(key=lambda r: r["idx"])
    ttl_by_key = _claude_ttl_gaps(req_rows)
    comp_by_key = _claude_compactions(req_rows, boundaries)
    for key, rec in grouped.items():
        rec.forensics = _build_forensics(
            turns_by_key[key],
            rec,
            tool_errors=tool_errors,
            tool_successes=tool_successes,
            observed_results=observed_results,
            turn_calls=outcomes_by_key.get(key),
        )
        if rec.forensics is not None:
            rec.forensics["thinking"] = think_by_key.get(key)
            rec.forensics["ttl"] = ttl_by_key.get(key)
            rec.forensics["compactions"] = comp_by_key.get(
                key, {"boundaries": 0, "reads_before": 0, "reads_after": 0, "read_spike": 0})
    for req_id, tool_id, cand in rf_cands:
        rec = grouped.get(req_key.get(req_id))  # type: ignore[arg-type]
        if rec is not None and tool_id in result_ids and tool_id not in error_ids:
            _add_result_candidate(rec, cand)
    out_recs = list(grouped.values())
    if out_recs and transcript_oids:
        out_recs[-1].transcript_oids = transcript_oids
    return out_recs


TTL_GAP_SEC = 300.0  # Anthropic 5-minute cache TTL
TTL_1H_SEC = 3600.0
COMPACTION_WINDOW = 10


def _claude_ttl_gaps(req_rows: list[dict[str, Any]]) -> dict[Any, dict[str, int]]:
    """Per (model, day, speed) key: inter-request gaps > 300 s (5m TTL) and the cache_write of the request
    that follows each gap (the cliff re-write estimate), split at 3600 s (1h TTL)."""
    out: dict[Any, dict[str, int]] = {}
    last: dict[Any, dict[str, Any]] = {}
    for r in req_rows:
        k = r["key"]
        t = out.setdefault(k, {"cache_write_total": 0, "cache_write_5m": 0, "cache_write_1h": 0, "gaps_gt_300s": 0,
                               "gaps_300_3600s": 0, "gaps_gt_3600s": 0, "spike_cache_write_after_gap": 0,
                               "spike_cache_write_300_3600s": 0})
        t["cache_write_total"] += r["cw"]
        t["cache_write_5m"] += r["cw5"]
        t["cache_write_1h"] += r["cw1h"]
        prev = last.get(k)
        if prev is not None and prev["end"] > 0 and r["start"] > 0:
            gap = r["start"] - prev["end"]
            if gap > TTL_GAP_SEC:
                t["gaps_gt_300s"] += 1
                t["spike_cache_write_after_gap"] += r["cw"]
                if gap <= TTL_1H_SEC:
                    t["gaps_300_3600s"] += 1
                    t["spike_cache_write_300_3600s"] += r["cw"]
                else:
                    t["gaps_gt_3600s"] += 1
        last[k] = r
    return out


def _claude_compactions(req_rows: list[dict[str, Any]], boundaries: list[int]) -> dict[Any, dict[str, int]]:
    """Read calls in the 10 requests before vs after each compact_boundary line (attributed to the key of
    the first request after the boundary)."""
    out: dict[Any, dict[str, int]] = {}
    for b in boundaries:
        pos = next((i for i, r in enumerate(req_rows) if r["idx"] > b), None)
        if pos is None:
            continue
        before = sum(1 for r in req_rows[max(0, pos - COMPACTION_WINDOW):pos] if r["read"])
        after = sum(1 for r in req_rows[pos:pos + COMPACTION_WINDOW] if r["read"])
        c = out.setdefault(req_rows[pos]["key"], {"boundaries": 0, "reads_before": 0, "reads_after": 0,
                                                  "read_spike": 0})
        c["boundaries"] += 1
        c["reads_before"] += before
        c["reads_after"] += after
        c["read_spike"] += after - before
    return out


def parse_codex_rollout(path: Path) -> list[SessionRecord]:
    """Parse one Codex rollout JSONL without double-counting cumulative total_token_usage."""
    session_id = path.stem
    cwd: Optional[str] = None
    git_sha: Optional[str] = None
    git_branch: Optional[str] = None
    git_origin: Optional[str] = None
    current_model = "codex-unknown"
    session_ts = ""
    prev_total: Optional[dict[str, Any]] = None
    grouped: dict[tuple[str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    pending_tools: list[str] = []
    pending_cids: list[str] = []
    cids_by_key: dict[tuple[str, str], list[list[str]]] = {}
    codex_cmd_fp: dict[str, Optional[str]] = {}
    codex_res_fp: dict[str, Optional[str]] = {}
    call_id_to_label: dict[str, str] = {}
    paired_outcomes: dict[str, tuple[str, str]] = {}
    observed_results = 0
    transcript_oids: list[str] = []
    # [call_id, candidate, (model, day) key or None until the next token_count]; kept only when the call has
    # an output that does not report a failure
    rf_cands: list[list[Any]] = []
    rf_pending: list[list[Any]] = []
    call_ok: dict[str, bool] = {}
    last_key: Optional[tuple[str, str]] = None

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if "] " in line and ("function_call_output" in line or "custom_tool_call_output" in line):
                    for oid in extract_commit_oids_from_text(line):
                        if oid not in transcript_oids:
                            transcript_oids.append(oid)
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                ev_type = d.get("type")
                payload = d.get("payload")
                if not isinstance(payload, dict):
                    continue
                if ev_type == "session_meta":
                    session_id = payload.get("id") or payload.get("session_id") or session_id
                    cwd = payload.get("cwd") or cwd
                    git_info = payload.get("git") or {}
                    if isinstance(git_info, dict):
                        git_sha = git_info.get("sha") or git_sha
                        git_branch = git_info.get("branch") or git_branch
                        git_origin = git_info.get("origin_url") or git_origin
                    session_ts = d.get("timestamp") or payload.get("timestamp") or session_ts
                elif ev_type == "turn_context":
                    current_model = payload.get("model") or current_model
                    cwd = payload.get("cwd") or cwd
                elif ev_type == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
                    lbl = _safe_tool_label(payload.get("name"), payload.get("arguments") or payload.get("input"))
                    if lbl:
                        pending_tools.append(lbl)
                        cid = str(payload.get("call_id") or payload.get("id") or "")
                        if cid:
                            call_id_to_label[cid] = lbl
                            pending_cids.append(cid)
                            codex_cmd_fp[cid] = _fingerprint(payload.get("arguments") or payload.get("input"))
                    rf_cid = str(payload.get("call_id") or "")
                    if rf_cid:
                        raw_in = payload.get("input") if payload.get("type") == "custom_tool_call" else payload.get("arguments")
                        if isinstance(raw_in, str) and raw_in.lstrip().startswith("{"):
                            try:
                                raw_in = json.loads(raw_in)
                            except ValueError:
                                pass
                        for cand in _result_candidates_from_tool(payload.get("name"), raw_in, cwd):
                            entry: list[Any] = [rf_cid, cand, None]
                            rf_cands.append(entry)
                            rf_pending.append(entry)
                elif ev_type == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
                    cid = str(payload.get("call_id") or "")
                    if cid:
                        out_val = payload.get("output")
                        codex_res_fp[cid] = _result_fingerprint(out_val)
                        out_txt = out_val if isinstance(out_val, str) else json.dumps(out_val)
                        call_ok[cid] = (
                            _classify_tool_outcome(payload, explicit_result_present=True) != "error"
                            and not _CODEX_CALL_FAILED_RE.search(out_txt or "")
                        )
                    lbl = call_id_to_label.get(cid) if cid else None
                    if cid and lbl:
                        outcome = _classify_tool_outcome(payload, explicit_result_present=True)
                        if outcome == "unknown" and "output" in payload:
                            outcome = _classify_tool_outcome(payload.get("output"), explicit_result_present=True)
                        if outcome in ("error", "success"):
                            prev = paired_outcomes.get(cid)
                            if prev is None or (prev[1] != "error" and outcome == "error"):
                                paired_outcomes[cid] = (lbl, outcome)
                            observed_results = len(paired_outcomes)
                elif ev_type == "event_msg" and payload.get("type") == "token_count":
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    total_u = info.get("total_token_usage")
                    last_u = info.get("last_token_usage")
                    if not isinstance(total_u, dict) or total_u == prev_total:
                        continue
                    if isinstance(last_u, dict) and last_u:
                        u = last_u
                    elif prev_total is None:
                        u = total_u
                    else:
                        u = {
                            k: max(0, int(total_u.get(k) or 0) - int(prev_total.get(k) or 0))
                            for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")
                        }
                    prev_total = total_u

                    ts = d.get("timestamp") or session_ts
                    day, iso_ts, epoch_sec = _to_seoul_time(ts)
                    key = (current_model, day)
                    rec = grouped.get(key)
                    if rec is None:
                        rec = SessionRecord(
                            session_id=session_id,
                            provider="codex",
                            model=current_model,
                            status="MEASURED",
                            bucket_fidelity="4_bucket",
                            day=day,
                            timestamp=iso_ts,
                            epoch_sec=epoch_sec,
                            cwd=cwd,
                            git_sha=git_sha,
                            git_branch=git_branch,
                            git_origin_url=git_origin,
                        )
                        grouped[key] = rec
                        turns_by_key[key] = []
                    if epoch_sec > 0 and (rec.epoch_sec == 0 or epoch_sec > rec.epoch_sec):
                        rec.epoch_sec = epoch_sec
                        rec.timestamp = iso_ts
                    rec.request_count += 1
                    inp = int(u.get("input_tokens") or 0)
                    cached = int(u.get("cached_input_tokens") or 0)
                    cwrite = int(u.get("cache_write_input_tokens") or 0)
                    outp = int(u.get("output_tokens") or 0)
                    reas = int(u.get("reasoning_output_tokens") or 0)
                    u_in = max(0, inp - cached - cwrite)
                    rec.buckets.uncached_input += u_in
                    rec.buckets.cache_write += cwrite
                    rec.buckets.cached_read += cached
                    rec.buckets.visible_output += max(0, outp - reas)
                    rec.buckets.reasoning_output += reas
                    turns_by_key[key].append((rec.request_count, u_in + cwrite, cached, max(outp, reas), list(pending_tools)))
                    cids_by_key.setdefault(key, []).append(list(pending_cids))
                    pending_tools.clear()
                    pending_cids.clear()
                    for entry in rf_pending:
                        entry[2] = key
                    rf_pending.clear()
                    last_key = key
    except OSError:
        return []

    tool_errors: Counter[str] = Counter()
    tool_successes: Counter[str] = Counter()
    for lbl, outcome in paired_outcomes.values():
        if outcome == "error":
            tool_errors[lbl] += 1
        elif outcome == "success":
            tool_successes[lbl] += 1

    for key, rec in grouped.items():
        rec.forensics = _build_forensics(
            turns_by_key[key],
            rec,
            tool_errors=tool_errors,
            tool_successes=tool_successes,
            observed_results=observed_results,
            turn_calls=[_turn_calls(ids, call_id_to_label, paired_outcomes, codex_cmd_fp, codex_res_fp)
                        for ids in cids_by_key.get(key, [])],
        )
    for call_id, cand, cand_key in rf_cands:
        rec = grouped.get(cand_key or last_key)  # type: ignore[arg-type]
        if rec is not None and call_ok.get(call_id):
            _add_result_candidate(rec, cand)
    out_recs = list(grouped.values())
    if out_recs and transcript_oids:
        out_recs[-1].transcript_oids = transcript_oids
    return out_recs


def parse_gemini_cli_chat(path: Path) -> list[SessionRecord]:
    """Parse one Gemini CLI chat JSON file."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(d, dict):
        return []
    session_id = d.get("sessionId") or path.stem
    grouped: dict[tuple[str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    paired_outcomes: dict[str, tuple[str, str]] = {}
    gem_id_to_label: dict[str, str] = {}
    gem_cmd_fp: dict[str, Optional[str]] = {}
    gem_res_fp: dict[str, Optional[str]] = {}
    ids_by_key: dict[tuple[str, str], list[list[str]]] = {}
    observed_results = 0
    transcript_oids: list[str] = []

    for m in d.get("messages", []):
        if not isinstance(m, dict):
            continue
        m_dump = json.dumps(m, ensure_ascii=False)
        if "] " in m_dump:
            for oid in extract_commit_oids_from_text(m_dump):
                if oid not in transcript_oids:
                    transcript_oids.append(oid)
        tok = m.get("tokens")
        mod = m.get("model")
        if not isinstance(tok, dict) or not mod:
            continue
        day, iso_ts, epoch_sec = _to_seoul_time(m.get("timestamp") or d.get("startTime"))
        key = (mod, day)
        rec = grouped.get(key)
        if rec is None:
            rec = SessionRecord(
                session_id=session_id,
                provider="gemini_cli",
                model=mod,
                status="MEASURED",
                bucket_fidelity="4_bucket",
                day=day,
                timestamp=iso_ts,
                epoch_sec=epoch_sec,
            )
            grouped[key] = rec
            turns_by_key[key] = []
        if epoch_sec > 0 and (rec.epoch_sec == 0 or epoch_sec > rec.epoch_sec):
            rec.epoch_sec = epoch_sec
            rec.timestamp = iso_ts
        rec.request_count += 1
        inp = int(tok.get("input") or 0)
        cached = int(tok.get("cached") or 0)
        outp = int(tok.get("output") or 0)
        tool = int(tok.get("tool") or 0)
        thoughts = int(tok.get("thoughts") or 0)
        u_in = max(0, inp - cached)
        gen_out = outp + tool + thoughts
        rec.buckets.uncached_input += u_in
        rec.buckets.cached_read += cached
        rec.buckets.visible_output += outp + tool
        rec.buckets.reasoning_output += thoughts
        t_labels: list[str] = []
        t_ids: list[str] = []
        for tc_idx, tc in enumerate(m.get("toolCalls") or []):
            if isinstance(tc, dict):
                lbl = _safe_tool_label(tc.get("name"), tc.get("args"))
                if lbl and lbl not in t_labels:
                    t_labels.append(lbl)
                if lbl:
                    any_id = str(tc.get("id") or tc.get("callId") or f"msg-{rec.request_count}-tc-{tc_idx}")
                    gem_id_to_label[any_id] = lbl
                    gem_cmd_fp[any_id] = _fingerprint(tc.get("args"))
                    gem_res_fp[any_id] = _result_fingerprint(tc.get("result"))
                    t_ids.append(any_id)
                if lbl and ("status" in tc or "result" in tc):
                    tc_id = str(tc.get("id") or tc.get("callId") or f"msg-{rec.request_count}-tc-{tc_idx}")
                    outcome = _classify_tool_outcome(tc, explicit_result_present=True)
                    if outcome == "unknown" and "result" in tc:
                        outcome = _classify_tool_outcome(tc.get("result"), explicit_result_present=True)
                    if outcome in ("error", "success"):
                        prev = paired_outcomes.get(tc_id)
                        if prev is None or (prev[1] != "error" and outcome == "error"):
                            paired_outcomes[tc_id] = (lbl, outcome)
                        observed_results = len(paired_outcomes)
        turns_by_key[key].append((rec.request_count, u_in, cached, gen_out, t_labels))
        ids_by_key.setdefault(key, []).append(t_ids)

    tool_errors: Counter[str] = Counter()
    tool_successes: Counter[str] = Counter()
    for lbl, outcome in paired_outcomes.values():
        if outcome == "error":
            tool_errors[lbl] += 1
        elif outcome == "success":
            tool_successes[lbl] += 1

    for key, rec in grouped.items():
        rec.forensics = _build_forensics(
            turns_by_key[key],
            rec,
            tool_errors=tool_errors,
            tool_successes=tool_successes,
            observed_results=observed_results,
            turn_calls=[_turn_calls(ids, gem_id_to_label, paired_outcomes, gem_cmd_fp, gem_res_fp)
                        for ids in ids_by_key.get(key, [])],
        )
    out_recs = list(grouped.values())
    if out_recs and transcript_oids:
        out_recs[-1].transcript_oids = transcript_oids
    return out_recs


def _decode_file_uri(uri: str) -> Optional[str]:
    if not uri or not isinstance(uri, str):
        return None
    u = uri.strip()
    if u.startswith("file://"):
        parsed = urlparse(u)
        path = unquote(parsed.path)
        if len(path) >= 4 and path[0] == "/" and path[1].isalpha() and path[2] == ":" and path[3] == "/":
            path = path[1:]  # file:///C:/x -> C:/x
        return path.rstrip("/") or "/"
    if looks_absolute(u):
        return u.rstrip("/") or "/"
    return None


def load_antigravity_summaries(db_path: Optional[Path]) -> dict[str, dict[str, Any]]:
    """Load Antigravity workspace_uris and parent-subagent hierarchy read-only."""
    if not db_path or not db_path.exists():
        return {}
    home_key = path_key(str(Path.home()))  # Windows: a decoded `C:/<profile>` must equal `C:\<profile>`

    def _is_home(p: Optional[str]) -> bool:
        return bool(p) and path_key(p) == home_key
    raw_meta: dict[str, dict[str, Any]] = {}
    try:
        with _sqlite_snapshot(db_path) as conn:
            rows = conn.execute(
                "SELECT conversation_id, workspace_uris, parent_conversation_id, nesting_depth, step_count, "
                "agent_name FROM conversation_summaries"
            ).fetchall()
            try:
                parent_rows = conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall()
            except sqlite3.Error:
                parent_rows = []
    except (sqlite3.Error, OSError):
        return {}
    for cid, ws_raw, parent_id, depth, steps, agent_name in rows:
        ws_paths: list[str] = []
        if ws_raw:
            try:
                ws_arr = json.loads(ws_raw)
                if isinstance(ws_arr, list):
                    for item in ws_arr:
                        dec = _decode_file_uri(str(item))
                        if dec:
                            ws_paths.append(dec)
            except ValueError:
                pass
        non_home = [p for p in ws_paths if not _is_home(p)]
        picked_cwd = non_home[0] if non_home else (ws_paths[0] if ws_paths else None)
        raw_meta[str(cid)] = {
            "cwd": picked_cwd,
            "parent_id": str(parent_id or ""),
            "nesting_depth": int(depth or 0),
            "step_count": int(steps or 0),
            "agent_name": str(agent_name or ""),
        }
    for cid, pid in parent_rows:
        cid_s, pid_s = str(cid), str(pid or "")
        if cid_s in raw_meta and not raw_meta[cid_s]["parent_id"] and pid_s:
            raw_meta[cid_s]["parent_id"] = pid_s
        elif cid_s not in raw_meta and pid_s:
            raw_meta[cid_s] = {"cwd": None, "parent_id": pid_s, "nesting_depth": 1, "step_count": 0, "agent_name": ""}

    # Inherit workspace path from parent conversations for subagents anchored at $HOME/empty
    for cid, meta in raw_meta.items():
        if meta["cwd"] and not _is_home(meta["cwd"]):
            continue
        cur_pid = meta.get("parent_id") or ""
        hops = 0
        while cur_pid and cur_pid in raw_meta and hops < 8:
            pcwd = raw_meta[cur_pid].get("cwd")
            if pcwd and not _is_home(pcwd):
                meta["cwd"] = pcwd
                break
            cur_pid = raw_meta[cur_pid].get("parent_id") or ""
            hops += 1

    return raw_meta


def parse_antigravity_transcript(
    path: Path,
    conv_meta: Optional[dict[str, dict[str, Any]]] = None,
) -> list[SessionRecord]:
    """Parse Antigravity exact token steps when exposed, else separated ESTIMATED_TRANSCRIPT."""
    conv_id = path.parent.parent.parent.name
    meta = (conv_meta or {}).get(conv_id, {})
    cwd = meta.get("cwd")
    parent_id = meta.get("parent_id") or None
    is_sidechain = bool(parent_id)

    first_ts = None
    turns = 0
    seen_tok_steps: set[tuple[Any, Any, int, int, int]] = set()
    grouped: dict[tuple[str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    calls_by_key: dict[tuple[str, str], list[list[tuple[str, str, Optional[str], str]]]] = {}
    paired_outcomes: dict[str, tuple[str, str]] = {}
    observed_results = 0
    transcript_oids: list[str] = []

    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                turns += 1
                if "] " in line:
                    for oid in extract_commit_oids_from_text(line):
                        if oid not in transcript_oids:
                            transcript_oids.append(oid)
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if first_ts is None:
                    first_ts = d.get("created_at")
                if "input_tokens" in d or "output_tokens" in d:
                    in_t = max(0, int(d.get("input_tokens") or 0))
                    cr_t = max(0, int(d.get("cache_read_tokens") or 0))
                    out_t = max(0, int(d.get("output_tokens") or 0))
                    step_sig = (d.get("step_index"), d.get("created_at"), in_t, cr_t, out_t)
                    if step_sig in seen_tok_steps:
                        continue
                    seen_tok_steps.add(step_sig)
                    mod = str(d.get("model") or "antigravity-ide")
                    if is_placeholder_model(mod):
                        mod = "antigravity-ide"
                    day, iso_ts, epoch_sec = _to_seoul_time(d.get("created_at") or first_ts)
                    key = (mod, day)
                    rec = grouped.get(key)
                    if rec is None:
                        rec = SessionRecord(
                            session_id=conv_id,
                            provider="antigravity",
                            model=mod,
                            status="MEASURED",
                            bucket_fidelity="4_bucket",
                            day=day,
                            timestamp=iso_ts,
                            epoch_sec=epoch_sec,
                            cwd=cwd,
                            is_sidechain=is_sidechain,
                            parent_session_id=parent_id,
                        )
                        grouped[key] = rec
                        turns_by_key[key] = []
                    if epoch_sec > 0 and (rec.epoch_sec == 0 or epoch_sec > rec.epoch_sec):
                        rec.epoch_sec = epoch_sec
                        rec.timestamp = iso_ts
                    rec.request_count += 1
                    rec.buckets.uncached_input += in_t
                    rec.buckets.cached_read += cr_t
                    rec.buckets.visible_output += out_t
                    t_labels: list[str] = []
                    t_calls: list[tuple[str, str, Optional[str], str]] = []
                    for tc in d.get("tool_calls") or []:
                        if isinstance(tc, dict):
                            tc_args = tc.get("args") or tc.get("arguments")
                            lbl = _safe_tool_label(tc.get("name") or tc.get("tool_name"), tc_args)
                            if lbl:
                                t_labels.append(lbl)
                                # no paired results in this transcript: arguments only, outcome unknown
                                t_calls.append((lbl, _fingerprint(tc_args) or "", None, "unknown"))
                    turns_by_key[key].append((rec.request_count, in_t, cr_t, out_t, t_labels))
                    calls_by_key.setdefault(key, []).append(t_calls)
    except OSError:
        return []

    if turns == 0:
        return []

    full_path = path.with_name("transcript_full.jsonl")
    if full_path.exists() and full_path != path:
        try:
            with full_path.open("r", encoding="utf-8", errors="replace") as ff:
                for line in ff:
                    if "] " in line:
                        for oid in extract_commit_oids_from_text(line):
                            if oid not in transcript_oids:
                                transcript_oids.append(oid)
        except OSError:
            pass

    if grouped:
        for key, rec in grouped.items():
            rec.forensics = _build_forensics(turns_by_key[key], rec, turn_calls=calls_by_key.get(key, []))
        out_recs = list(grouped.values())
        if transcript_oids:
            out_recs[-1].transcript_oids = transcript_oids
        return out_recs

    # Legacy unexposed conversation: measure UTF-8 byte volume into separated ESTIMATED_TRANSCRIPT
    vol_path = full_path if full_path.exists() else path
    in_bytes = 0
    out_bytes = 0
    # A token-less transcript used to be stamped as ONE record at its first line's time, so a conversation
    # spanning several days landed wholly on its first day. Bytes are grouped by each step's own created_at
    # day, with the latest step time per day: the same (day, latest step) anchor the token parsers use.
    per_day: dict[str, list[Any]] = {}  # day -> [in_bytes, out_bytes, latest_epoch, iso_ts, lines]
    cur_ts = first_ts
    try:
        with vol_path.open("r", encoding="utf-8", errors="replace") as vf:
            for line in vf:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                if first_ts is None:
                    first_ts = d.get("created_at")
                if d.get("created_at"):
                    cur_ts = d.get("created_at")
                s_day, s_iso, s_ep = _to_seoul_time(cur_ts if cur_ts is not None else first_ts)
                slot = per_day.setdefault(s_day, [0, 0, 0.0, s_iso, 0])
                slot[4] += 1
                if s_ep > slot[2]:
                    slot[2], slot[3] = s_ep, s_iso
                ev_type = d.get("type")
                if ev_type in ("PLANNER_RESPONSE", "CHECKPOINT") or d.get("thinking") or d.get("tool_calls"):
                    for k in ("content", "thinking"):
                        val = d.get(k)
                        if isinstance(val, str) and val:
                            n = len(val.encode("utf-8", errors="replace"))
                            out_bytes += n
                            slot[1] += n
                    tc = d.get("tool_calls")
                    if tc:
                        n = len(json.dumps(tc, ensure_ascii=False).encode("utf-8", errors="replace"))
                        out_bytes += n
                        slot[1] += n
                else:
                    val = d.get("content")
                    if isinstance(val, str) and val:
                        n = len(val.encode("utf-8", errors="replace"))
                        in_bytes += n
                        slot[0] += n
    except OSError:
        pass

    if len(per_day) > 1 and (in_bytes + out_bytes) > 0:
        day_recs: list[SessionRecord] = []
        for s_day in sorted(per_day):
            d_in, d_out, d_ep, d_iso, d_lines = per_day[s_day]
            if d_in + d_out == 0:
                continue
            day_recs.append(SessionRecord(
                session_id=conv_id,
                provider="antigravity",
                model="antigravity-ide",
                status="UNEXPOSED_LOCALLY",
                bucket_fidelity="estimated_transcript",
                day=s_day,
                timestamp=d_iso,
                epoch_sec=d_ep,
                cwd=cwd,
                is_sidechain=is_sidechain,
                parent_session_id=parent_id,
                request_count=d_lines,
                estimated_input_tokens=max(1, d_in // 4) if d_in else 0,
                estimated_output_tokens=max(1, d_out // 4) if d_out else 0,
            ))
        if day_recs:
            day_recs[-1].transcript_oids = transcript_oids
            return day_recs

    day, iso_ts, epoch_sec = _to_seoul_time(first_ts)
    if len(per_day) == 1:
        ((only_day, only_slot),) = per_day.items()
        if only_slot[2] > 0:
            day, iso_ts, epoch_sec = only_day, only_slot[3], only_slot[2]
    if (in_bytes + out_bytes) > 0:
        fidelity = "estimated_transcript"
        est_in = max(1, in_bytes // 4) if in_bytes else 0
        est_out = max(1, out_bytes // 4) if out_bytes else 0
    else:
        fidelity = "unexposed"
        est_in = 0
        est_out = 0

    return [
        SessionRecord(
            session_id=conv_id,
            provider="antigravity",
            model="antigravity-ide",
            status="UNEXPOSED_LOCALLY",
            bucket_fidelity=fidelity,
            day=day,
            timestamp=iso_ts,
            epoch_sec=epoch_sec,
            cwd=cwd,
            is_sidechain=is_sidechain,
            parent_session_id=parent_id,
            request_count=turns,
            estimated_input_tokens=est_in,
            estimated_output_tokens=est_out,
            transcript_oids=transcript_oids,
        )
    ]


OPENCODE_STATUS_OUTCOME = {"completed": "success", "error": "error"}


# Files beside a SQLite database whose content belongs to the database (a WAL, or a hot rollback journal).
_SQLITE_SIDE_FILES = ("-wal", "-journal")
_SNAPSHOT_ATTEMPTS = 5


def _sqlite_source_state(p: Path) -> tuple[Any, ...]:
    """What must not change while a snapshot is copied: the DB file's mtime and size, and each side file's
    header (a WAL header changes when a checkpoint restarts the WAL; plain appends of new frames keep it)."""
    st = p.stat()
    sides: list[Optional[bytes]] = []
    for suf in _SQLITE_SIDE_FILES:
        sp = p.with_name(p.name + suf)
        head: Optional[bytes] = None
        if sp.exists():
            try:
                with sp.open("rb") as f:
                    head = f.read(32)
            except OSError:
                head = None
        sides.append(head)
    return (st.st_mtime_ns, st.st_size, tuple(sides))


@contextlib.contextmanager
def _sqlite_snapshot(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Read a SQLite store from a private copy, never in place.

    Opening the store itself, even `mode=ro`, can make SQLite create a `-shm` beside it (a `-wal` with no `-shm`),
    and `immutable=1` is blind to a WAL that appears after the check. So the DB and its `-wal` / `-journal` are
    copied into a new private temp directory (mode 0700), and only the copy is opened (`PRAGMA query_only`). A copy
    counts only when the DB file and the side-file headers are unchanged across it, so a checkpoint mid-copy is
    retried; frames appended to the WAL during the copy are safe (SQLite ignores an incomplete trailing
    transaction). Nothing is created or modified next to the store. The copy is deleted on exit."""
    src = Path(db_path).resolve()
    tmp = Path(tempfile.mkdtemp(prefix="tokenblame-sqlite-"))
    try:
        dst = tmp / src.name
        for _ in range(_SNAPSHOT_ATTEMPTS):
            for old in tmp.iterdir():
                old.unlink()
            before = _sqlite_source_state(src)
            shutil.copyfile(src, dst)
            for suf in _SQLITE_SIDE_FILES:
                sp = src.with_name(src.name + suf)
                if sp.exists():
                    try:
                        shutil.copyfile(sp, dst.with_name(dst.name + suf))
                    except FileNotFoundError:
                        pass
            if _sqlite_source_state(src) == before:
                break
        else:
            raise sqlite3.OperationalError("database kept changing while it was copied")
        conn = sqlite3.connect(sqlite_uri(dst), uri=True)
        try:
            conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _opencode_tool_input(raw: Any) -> dict[str, Any]:
    inp = dict(raw) if isinstance(raw, dict) else {}
    if "file_path" not in inp:
        for k in ("filePath", "path"):
            if isinstance(inp.get(k), str):
                inp["file_path"] = inp[k]
                break
    return inp


def parse_opencode_db(db_path: Path) -> list[SessionRecord]:
    """Parse OpenCode's SQLite store (`session_v2` / `session_message` / `session_part`) read-only.

    One record per (session, model, local day); one turn per assistant message. Token buckets come from the
    message's `tokens` (`input` = uncached input, `cache.read`, `cache.write`, `output`, `reasoning`). Only model
    ids, token counts, times, the session directory and privacy-safe tool labels/statuses are read; prompt,
    reply, reasoning and tool-output text never are. An unrecognised schema gives []."""
    sessions: dict[str, tuple[Optional[str], Optional[str]]] = {}
    parts: dict[str, list[tuple[str, str, Any, Optional[str]]]] = {}
    try:
        with _sqlite_snapshot(db_path) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"session_v2", "session_message", "session_part"} <= tables:
                return []
            for sid, directory, parent in conn.execute("SELECT id, directory, parent_id FROM session_v2"):
                sessions[str(sid)] = (directory if isinstance(directory, str) else None, parent or None)
            for mid, pdata in conn.execute(
                "SELECT message_id, data FROM session_part WHERE type = 'tool' ORDER BY message_id, ordinal"
            ):
                try:
                    pd = json.loads(pdata)
                except (TypeError, ValueError):
                    continue
                if not isinstance(pd, dict):
                    continue
                state = pd.get("state") if isinstance(pd.get("state"), dict) else {}
                result = state.get("output") if "output" in state else state.get("content")
                parts.setdefault(str(mid), []).append((str(pd.get("name") or pd.get("tool") or ""),
                                                       str(state.get("status") or ""), state.get("input"),
                                                       _result_fingerprint(result)))
            msgs = conn.execute(
                "SELECT id, session_id, time_created, data FROM session_message WHERE type = 'assistant' "
                "ORDER BY session_id, seq, time_created"
            ).fetchall()
    except (sqlite3.Error, OSError):
        return []

    grouped: dict[tuple[str, str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    outs_by_key: dict[tuple[str, str, str], list[list[tuple[str, str, Optional[str], str]]]] = {}
    # Observed tool outcomes per session (a whole-store counter stamped one session's errors on every other)
    errors: dict[str, Counter[str]] = {}
    successes: dict[str, Counter[str]] = {}
    for mid, sid, t_created, raw in msgs:
        try:
            d = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        model_obj = d.get("model") if isinstance(d.get("model"), dict) else {}
        model = str(model_obj.get("id") or d.get("modelID") or "opencode-unknown")
        tok = d.get("tokens") if isinstance(d.get("tokens"), dict) else None
        if tok is None:
            continue
        cache = tok.get("cache") if isinstance(tok.get("cache"), dict) else {}
        ts = (d.get("time") or {}).get("created") if isinstance(d.get("time"), dict) else None
        day, iso_ts, epoch_sec = _to_seoul_time(ts or t_created)
        sid = str(sid)
        cwd, parent = sessions.get(sid, (None, None))
        key = (sid, model, day)
        rec = grouped.get(key)
        if rec is None:
            rec = SessionRecord(session_id=sid, provider="opencode", model=model, status="MEASURED",
                                bucket_fidelity="4_bucket", day=day, timestamp=iso_ts, epoch_sec=epoch_sec,
                                cwd=cwd, is_sidechain=bool(parent), parent_session_id=parent)
            grouped[key] = rec
            turns_by_key[key] = []
            outs_by_key[key] = []
        if epoch_sec > 0 and (rec.epoch_sec == 0 or epoch_sec > rec.epoch_sec):
            rec.epoch_sec = epoch_sec
            rec.timestamp = iso_ts
        rec.request_count += 1
        u_in = int(tok.get("input") or 0)
        c_rd = int(cache.get("read") or 0)
        c_wr = int(cache.get("write") or 0)
        outp = int(tok.get("output") or 0)
        reas = int(tok.get("reasoning") or 0)
        rec.buckets.uncached_input += u_in
        rec.buckets.cache_write += c_wr
        rec.buckets.cached_read += c_rd
        rec.buckets.visible_output += outp
        rec.buckets.reasoning_output += reas
        labels: list[str] = []
        t_calls: list[tuple[str, str, Optional[str], str]] = []
        for name, status, inp, res_fp in parts.get(str(mid), []):
            tool_in = _opencode_tool_input(inp)
            lbl = _safe_tool_label(name, tool_in)
            if not lbl:
                continue
            if lbl not in labels:
                labels.append(lbl)
            o = OPENCODE_STATUS_OUTCOME.get(status, "unknown")
            t_calls.append((lbl, _fingerprint(inp) or "", res_fp, o))
            if o == "error":
                errors.setdefault(sid, Counter())[lbl] += 1
            elif o == "success":
                successes.setdefault(sid, Counter())[lbl] += 1
                for cand in _result_candidates_from_tool(name, tool_in, cwd):
                    _add_result_candidate(rec, cand)
        turns_by_key[key].append((rec.request_count, u_in + c_wr, c_rd, outp + reas, labels))
        outs_by_key[key].append(t_calls)
    for key, rec in grouped.items():
        s_err, s_ok = errors.get(key[0], Counter()), successes.get(key[0], Counter())
        rec.forensics = _build_forensics(turns_by_key[key], rec, tool_errors=s_err, tool_successes=s_ok,
                                         observed_results=sum(s_err.values()) + sum(s_ok.values()),
                                         turn_calls=outs_by_key[key])
    return list(grouped.values())


def harvest_all(
    cache_db: Path,
    claude_root: Optional[Path] = None,
    codex_root: Optional[Path] = None,
    gemini_root: Optional[Path] = None,
    agy_root: Optional[Path] = None,
    agy_db: Optional[Path] = None,
    use_default_roots: bool = True,
    agy_cli_root: Optional[Path] = None,
    agy_cli_db: Optional[Path] = None,
    opencode_db: Optional[Path] = None,
) -> tuple[list[SessionRecord], dict[str, Any]]:
    """Harvest local agent stores using retention-safe incremental archive.

    Antigravity has two independent stores with disjoint conversation ids: the IDE
    (`~/.gemini/antigravity/brain`) and the CLI (`~/.gemini/antigravity-cli/brain`). Both are read-only
    (files opened for reading, SQLite in `mode=ro`). OpenCode (`~/.local/share/opencode/opencode.db`) is read
    with a `file:...?mode=ro` URI on every build; it is never written or migrated."""
    if use_default_roots:
        opencode_db = opencode_db or Path.home() / ".local" / "share" / "opencode" / "opencode.db"
        claude_root = claude_root or Path.home() / ".claude" / "projects"
        codex_root = codex_root or Path.home() / ".codex"
        gemini_root = gemini_root or Path.home() / ".gemini" / "tmp"
        agy_root = agy_root or Path.home() / ".gemini" / "antigravity" / "brain"
        agy_db = agy_db or Path.home() / ".gemini" / "antigravity" / "conversation_summaries.db"
        agy_cli_root = agy_cli_root or Path.home() / ".gemini" / "antigravity-cli" / "brain"
        agy_cli_db = agy_cli_db or Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    else:
        if agy_root and agy_db is None:
            cand_db = agy_root.parent / "conversation_summaries.db"
            if cand_db.exists():
                agy_db = cand_db
        if agy_cli_root and agy_cli_db is None:
            cand_db = agy_cli_root.parent / "conversation_summaries.db"
            if cand_db.exists():
                agy_cli_db = cand_db

    cache = IncrementalCache(cache_db)
    records: list[SessionRecord] = []
    stats = {
        "cache_hits": 0,
        "cache_misses": 0,
        "codex_sqlite_only": 0,
        "retained_purged_files": 0,
        "retained_purged_records": 0,
        "opencode_sessions": 0,
    }

    def _collect(root_kind: str, files: list[Path], parser_fn) -> list[SessionRecord]:
        collected: list[SessionRecord] = []
        seen_paths: set[str] = set()
        for p in files:
            p_str = str(p)
            seen_paths.add(p_str)
            cached = cache.get_if_fresh(p)
            if cached is not None:
                stats["cache_hits"] += 1
                collected.extend(_cache_dict_to_record(c) for c in cached)
            else:
                stats["cache_misses"] += 1
                parsed = parser_fn(p)
                cache.put(p, root_kind, parsed)
                collected.extend(parsed)
        purged_recs, purged_cnt = cache.collect_purged_archives(root_kind, seen_paths)
        if purged_cnt > 0:
            stats["retained_purged_files"] += purged_cnt
            stats["retained_purged_records"] += len(purged_recs)
            collected.extend(purged_recs)
        records.extend(collected)
        return collected

    if claude_root and claude_root.exists():
        _collect("claude", sorted(claude_root.rglob("*.jsonl")), parse_claude_jsonl)

    codex_rollout_ids: set[str] = set()
    if codex_root:
        sessions_dir = codex_root / "sessions"
        if sessions_dir.exists():
            codex_recs = _collect("codex", sorted(sessions_dir.rglob("*.jsonl")), parse_codex_rollout)
            for r in codex_recs:
                codex_rollout_ids.add(r.session_id)

        codex_db = codex_root / "state_5.sqlite"
        if codex_db.exists():
            try:
                conn = sqlite3.connect(sqlite_uri(codex_db, "mode=ro"), uri=True)
                rows = conn.execute(
                    "SELECT id, model, tokens_used, created_at, cwd, git_sha, git_branch, git_origin_url FROM threads"
                ).fetchall()
                conn.close()
                for tid, mod, tok_used, created_at, cwd, gsha, gbranch, gorig in rows:
                    if tid in codex_rollout_ids or not tok_used:
                        continue
                    day, iso_ts, epoch_sec = _to_seoul_time(created_at)
                    stats["codex_sqlite_only"] += 1
                    records.append(
                        SessionRecord(
                            session_id=tid,
                            provider="codex",
                            model=mod or "codex-unspecified",
                            status="MEASURED",
                            bucket_fidelity="total_only",
                            day=day,
                            timestamp=iso_ts,
                            epoch_sec=epoch_sec,
                            cwd=cwd,
                            git_sha=gsha,
                            git_branch=gbranch,
                            git_origin_url=gorig,
                            request_count=1,
                            sqlite_reported_total=int(tok_used),
                        )
                    )
            except sqlite3.Error:
                pass

    if gemini_root and gemini_root.exists():
        _collect("gemini_cli", sorted(gemini_root.glob("*/chats/*.json")), parse_gemini_cli_chat)

    if opencode_db and Path(opencode_db).is_file():
        oc_recs = parse_opencode_db(Path(opencode_db))
        stats["opencode_sessions"] = len({r.session_id for r in oc_recs})
        records.extend(oc_recs)

    for kind, a_root, a_db in (("antigravity", agy_root, agy_db), ("antigravity_cli", agy_cli_root, agy_cli_db)):
        if not a_root or not a_root.exists():
            continue
        agy_meta = load_antigravity_summaries(a_db)
        agy_recs = _collect(
            kind,
            sorted(a_root.glob("*/.system_generated/logs/transcript.jsonl")),
            lambda p, _meta=agy_meta: parse_antigravity_transcript(p, _meta),
        )
        if agy_meta:
            for r in agy_recs:
                m = agy_meta.get(r.session_id)
                if m:
                    if m.get("cwd") and not r.cwd:
                        r.cwd = m["cwd"]
                    if m.get("parent_id") and not r.parent_session_id:
                        r.parent_session_id = m["parent_id"]
                        r.is_sidechain = True

    cache.close()
    return records, stats
