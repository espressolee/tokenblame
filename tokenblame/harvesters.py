"""Read-only multi-agent token harvesters with retention-safe append-only archive."""
from __future__ import annotations

from collections import Counter
import contextlib
from dataclasses import replace
import datetime as dt
import errno
import hashlib
import io
import json
import marshal
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import stat
from statistics import median
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Container, Iterator, Optional
from urllib.parse import quote, unquote, urlparse

from tokenblame.agy_models import FROM_DATABASE, SessionModels, names_public_model
from tokenblame.config import (
    agy_sessions_root as agy_sessions_root_setting, command_name, looks_absolute, map_path, outside_path_map,
    path_flavour, path_key, path_map, shell_lexer, shell_split,
)
from tokenblame.fsutil import open_private_file, sqlite_uri
from tokenblame import log_format
from tokenblame.observations import TurnTrace, invokes_test
from tokenblame.redact import _public_tool_name
from tokenblame.telemetry import detect_retry_loop
from tokenblame.schema import (
    ASTRA63, AstraRequest, CommitEvidence, SessionRecord, TokenBuckets, is_placeholder_model, resolve_local_tz,
    zone_key,
)

CACHE_SCHEMA_VERSION = 2
# v2.3: new parsed fields (result_candidates, forensics turns/early_turns/max_streak/max_repeat, Claude
# thinking/ttl/compactions, thinking char fallback, Antigravity per-step-day split); v2.2 rows must re-parse.
# v2.4: forensics.retry_window (windowed RETRY_LOOP from per-turn tool outcomes); v2.3 rows must re-parse.
# v2.6: aligned with TokenBlame v2.6.0 release.
# v3.0: writer v3 (#330): session_start/end_epoch, paired CommitEvidence, `.jsonl.zst`, `\n`-only splitting,
# Codex git.commit_hash/repository_url, `exec` shell tool; v2.6 rows must re-parse.
# v3.1: first request per (model, day) record, tool-call paths (hub cwd inference), Codex sub-agent link (#332).
PARSER_REVISION = "v3.1"
# claude 4: one requestId can hold two answers, advisor calls, Claude Code's own sum, one-hour cache writes.
_OBSERVATION_VERSIONS = {"claude": 4, "codex": 2, "antigravity": 3}
COMMIT_STDOUT_RE = re.compile(
    r"\[(?:[\w./-]+(?:\s+\(root-commit\))?|detached HEAD)\s+([0-9a-f]{7,40})\]\s+\S"
)
_SAFE_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_SHELL_TOOL_NAMES = frozenset({
    "bash",
    "run_command",
    "run_shell_command",
    "exec_command",
    "local_shell",
    "shell",
    "shell_command",
    "terminal",
    "container.exec",
    "exec",  # Codex Gen 3 `custom_tool_call` (a JS cell driving `tools.exec_command`)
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
            toks = shell_split(seg)
        except ValueError:
            toks = seg.split()
        idx = 0
        while idx < len(toks):
            t = toks[idx]
            if "=" in t and not t.startswith("-"):
                idx += 1
                continue
            base = command_name(t).lower()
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
                sub_base = command_name(toks[idx + 2]).lower()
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


def _trace_call(label: Optional[str], raw_input: Any) -> tuple[str, bool]:
    name = (label or "").partition(":")[0].lower()
    if name == "exec" and isinstance(raw_input, str):
        # A Gen 3 cell counts once, even if it runs several commands.
        shell = False
        for call in _JS_COMMAND_RE.finditer(raw_input):
            command = _js_literal_command(raw_input, call.end())
            if command is None:
                continue
            shell = True
            if invokes_test(command):
                return "shell", True
        return ("shell" if shell else "custom"), False
    shell = name in _SHELL_TOOL_NAMES
    return _public_tool_name(label) or "custom", shell and invokes_test(_shell_command_text(raw_input))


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
        toks = list(shell_lexer(command, punctuation_chars=True))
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


# ---------------------------------------------------------------------------------------------
# Writer v3 (#330): streaming JSONL reader (`.jsonl` and `.jsonl.zst`), split strictly on b"\n"
# ---------------------------------------------------------------------------------------------
_READ_CHUNK = 1 << 20


def _zstd_backend() -> Optional[str]:
    """First available zstd decoder: Python 3.14 stdlib, the `zstandard` package, the `zstd` CLI, else None.
    No dependency is added: 3.14 has the stdlib module and older interpreters stream through `zstd -dc`."""
    try:
        import compression.zstd  # type: ignore[import-not-found]  # noqa: F401
        return "stdlib"
    except ImportError:
        pass
    try:
        import zstandard  # type: ignore[import-not-found]  # noqa: F401
        return "zstandard"
    except ImportError:
        pass
    return "cli" if shutil.which("zstd") else None


_ZSTD_EXIT_SEC = 10.0


def _iter_chunks(path: Path, diag: Optional[dict[str, int]]) -> Iterator[bytes]:
    """Raw byte chunks of `path`, decompressing `.zst` as a stream. A corrupt or truncated frame stops the
    stream (the bytes decoded so far are kept) and counts `zst_corrupt`; it never raises. OSError on open
    propagates so the caller can skip an unreadable file."""
    if not path.name.endswith(".zst"):
        with path.open("rb") as f:
            while True:
                chunk = f.read(_READ_CHUNK)
                if not chunk:
                    return
                yield chunk
    backend = _zstd_backend()
    if diag is not None:
        diag["zst_files"] = diag.get("zst_files", 0) + 1
    if backend is None:
        if diag is not None:
            diag["zst_no_backend"] = diag.get("zst_no_backend", 0) + 1
        return
    ok = True
    if backend == "cli":
        exe = shutil.which("zstd")
        if not exe:
            return
        path.stat()  # missing file: OSError like the other paths
        proc = subprocess.Popen([exe, "-dcq", "--", str(path)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
        at_end = False
        try:
            assert proc.stdout is not None
            while True:
                chunk = proc.stdout.read(_READ_CHUNK)
                if not chunk:
                    at_end = True
                    break
                yield chunk
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            try:  # at the end of its output it is still on its way out: stop it only if nobody reads on, or if it hangs
                proc.wait(_ZSTD_EXIT_SEC if at_end else 0)
            except subprocess.TimeoutExpired:
                proc.kill()
            ok = proc.wait() == 0
    else:
        with path.open("rb") as raw:
            try:
                if backend == "stdlib":
                    from compression import zstd as _z  # type: ignore[import-not-found]
                    reader: Any = _z.ZstdFile(raw, "rb")
                else:
                    import zstandard as _zs  # type: ignore[import-not-found]
                    reader = _zs.ZstdDecompressor().stream_reader(raw)
                with reader:
                    while True:
                        chunk = reader.read(_READ_CHUNK)
                        if not chunk:
                            break
                        yield chunk
            except Exception:
                ok = False
    if not ok and diag is not None:
        diag["zst_corrupt"] = diag.get("zst_corrupt", 0) + 1


def iter_jsonl_lines(path: Path, diag: Optional[dict[str, int]] = None) -> Iterator[str]:
    """Lines of a `.jsonl` / `.jsonl.zst` transcript split ONLY on b"\\n" and decoded per line (UTF-8, replace).

    Text-mode iteration (universal newlines) splits on a bare `\\r`, and `str.splitlines()` also splits on
    U+2028/U+2029 inside JSON strings; both tear a valid record in two. A final line without `\\n` (a live or
    truncated transcript) is yielded as-is so the caller sees it as torn."""
    buf = b""
    for chunk in _iter_chunks(path, diag):
        buf += chunk
        if b"\n" not in chunk:
            continue
        parts = buf.split(b"\n")
        buf = parts.pop()
        for p in parts:
            yield p.decode("utf-8", "replace")
    if buf:
        yield buf.decode("utf-8", "replace")


class SourceChanged(Exception):
    """A transcript became shorter while it was read: nothing read from it is kept."""


class JsonlCursor:
    """Reads one plain `.jsonl`, continuing after the last complete line of the previous read when it only grew.

    `saved` is the stored row (dev, ino, offset, line_no, sha256 of the bytes before the offset, parser state). It is
    used only when the file is the same inode, is not shorter than the offset, and its first `offset` bytes still have
    that hash; else the file is read from the start. The parser hands its state over once the last complete line is
    processed, before a torn last line, so that line is read again when its end arrives."""

    def __init__(self, path: Path, saved: Optional[tuple] = None):
        self.path = path
        self.f = path.open("rb")
        self.st = os.fstat(self.f.fileno())
        self.sha = hashlib.sha256()
        self.offset = self.line_no = 0
        self.state: Any = None
        self.row: Optional[tuple] = None
        if saved is not None:
            dev, ino, offset, line_no, sha, blob = saved
            if (dev, ino) == (self.st.st_dev, self.st.st_ino) and 0 < offset <= self.st.st_size:
                left = offset
                while left > 0:
                    chunk = self.f.read(min(_READ_CHUNK, left))
                    if not chunk:
                        break
                    self.sha.update(chunk)
                    left -= len(chunk)
                if left == 0 and self.sha.hexdigest() == sha:
                    self.state = marshal.loads(blob)
                    self.offset, self.line_no = offset, line_no
            if self.state is None:
                self.sha = hashlib.sha256()
                self.f.seek(0)

    def lines(self, snapshot: Callable[[], Any]) -> Iterator[tuple[int, str]]:
        with self.f as f:
            left, buf, idx = self.st.st_size - self.offset, b"", self.line_no
            while left > 0:
                chunk = f.read(min(_READ_CHUNK, left))
                if not chunk:
                    raise SourceChanged(str(self.path.name))
                left -= len(chunk)
                buf += chunk
                if b"\n" not in chunk:
                    continue
                cut = buf.rindex(b"\n") + 1
                self.sha.update(buf[:cut])
                self.offset += cut
                parts = buf[:cut - 1].split(b"\n")
                buf = buf[cut:]
                for p in parts:
                    yield idx, p.decode("utf-8", "replace")
                    idx += 1
            if self.offset and self.st.st_size >= CURSOR_MIN_BYTES \
                    and time.time() - self.st.st_mtime < CURSOR_KEEP_SEC:
                try:
                    blob = marshal.dumps(snapshot())
                except ValueError:  # a value nested too deeply: this file is read whole next time
                    blob = None
                if blob is not None:
                    self.row = (self.st.st_dev, self.st.st_ino, self.offset, idx, self.sha.hexdigest(), blob)
            if buf:
                yield idx, buf.decode("utf-8", "replace")


# A smaller file is read whole in a few milliseconds. The parser state holds shell command text, so it is kept only
# for transcripts written to in the last two days, and is dropped with the transcript.
CURSOR_MIN_BYTES = 256 * 1024
CURSOR_KEEP_SEC = 2 * 86400.0
CURSOR_REVISION = "4"  # bump with any change to what the Claude or Codex parser keeps between lines


def _cursor_revision() -> str:
    """The parser state is only good for the same parser, Python version (marshal) and time zone (day keys)."""
    return "|".join((PARSER_REVISION, CURSOR_REVISION, json.dumps(_OBSERVATION_VERSIONS, sort_keys=True),
                     sys.version, zone_key()))


def _rollout_stem(path: Path) -> str:
    name = path.name
    for suf in (".jsonl.zst", ".jsonl"):
        if name.endswith(suf):
            return name[: -len(suf)]
    return path.stem


class ZstUnavailable(RuntimeError):
    """No zstd reader (stdlib `compression.zstd`, the `zstandard` module, or a `zstd` CLI) is available."""


def _codex_subagent_link(source: Any, parent_thread_id: Any = None) -> tuple[bool, Optional[str]]:
    """(is_subagent, parent thread id) from a Codex `source` (dict, or the JSON text the threads table stores).

    Sub-agents carry {"subagent": {"other": "guardian"}} (approval review) or
    {"subagent": {"thread_spawn": {"parent_thread_id": ...}}}; ordinary sessions use a plain string
    ("vscode", "cli", "exec", "mcp")."""
    if isinstance(source, str) and source.lstrip().startswith("{"):
        try:
            source = json.loads(source)
        except ValueError:
            source = None
    sub = source.get("subagent") if isinstance(source, dict) else None
    if not isinstance(sub, dict):
        return False, None
    spawn = sub.get("thread_spawn")
    spawn_parent = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
    parent = parent_thread_id or spawn_parent
    return True, str(parent) if parent else None


def _iso_epoch(ts: Any) -> float:
    """UTC epoch of an ISO-8601 string (or epoch s/ms number); 0.0 when unusable."""
    try:
        if isinstance(ts, bool):
            return 0.0
        if isinstance(ts, (int, float)):
            return ts / 1000.0 if ts > 1e12 else float(ts)
        if not isinstance(ts, str) or not ts:
            return 0.0
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.timezone.utc)
        return d.timestamp()
    except (ValueError, OverflowError, OSError):
        return 0.0


# ---------------------------------------------------------------------------------------------
# Writer v3: paired commit-creation evidence (DESIGN_WRITER_V3 section 2, harvester steps 1-3)
# ---------------------------------------------------------------------------------------------
_FULL_OID_RE = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
_HEX_TOKEN_RE = re.compile(r"[0-9a-f]{7,40}")
_CODEX_FAIL_TEXT_RE = re.compile(r"Script error:|execution error:|exec_command failed", re.IGNORECASE)
_CODEX_EXIT_HDR_RE = re.compile(r"(?:Process exited with code|Exit code:)\s*(-?\d+)")
_GITOP_SHA_RE = re.compile(r'"sha"\s*:\s*"([0-9a-f]{7,40})"')
_JS_STR_RE = re.compile(r'"((?:[^"\\\n]|\\.)*)"|\'((?:[^\'\\\n]|\\.)*)\'|`((?:[^`\\]|\\.)*)`', re.S)
_JS_WORKDIR_RE = re.compile(r"\bworkdir\s*:\s*")
_JS_COMMAND_RE = re.compile(
    r"""(?:^|;)\s*(?:(?:const|let|var)\s+\w+\s*=\s*)?(?:await\s+)?tools\.exec_command\s*\(\s*\{\s*""",
    re.MULTILINE,
)
_JS_KEY_RE = re.compile(r"""(["']?)([A-Za-z_$][\w$]*)\1\s*:\s*""")
_JS_SCALAR_RE = re.compile(r"true|false|null|-?\d+(?:\.\d+)?")
_JS_SEPARATOR_RE = re.compile(r"\s*,\s*")
_JS_END_RE = re.compile(r"\s*,?\s*\}\s*\)")
_CODEX_SHELL_FN_NAMES = frozenset({"shell", "shell_command", "exec_command", "container.exec", "local_shell"})


def _js_literal_command(src: str, pos: int) -> Optional[str]:
    """Read flat literal properties in order. Never search inside strings or nested objects."""
    command = None
    while key := _JS_KEY_RE.match(src, pos):
        literal = _JS_STR_RE.match(src, key.end())
        value = literal or _JS_SCALAR_RE.match(src, key.end())
        if not value or (literal and literal[3] is not None and "${" in literal[3]):
            return None
        if key[2] == "cmd":
            if not literal or command is not None:
                return None
            command = _js_string_literals(literal.group())[0]
        if _JS_END_RE.match(src, value.end()):
            return command
        separator = _JS_SEPARATOR_RE.match(src, value.end())
        if not separator:
            return None
        pos = separator.end()
    return None


def _commit_target(command: str, base_cwd: Optional[str]) -> tuple[bool, Optional[str]]:
    """(is committing git command, evidence cwd). `cd <dir>`, `git -C <dir>` and relative targets resolve
    against the call's working directory in the transcript's own path rules."""
    from tokenblame.provenance import extract_git_commit_hint

    if not command:
        return (False, base_cwd)
    hint = extract_git_commit_hint(command)
    if hint is None:
        return (False, base_cwd)
    target = hint[1]
    if not target:
        return (True, base_cwd)
    target = os.path.expanduser(target) if target.startswith("~") else target
    if looks_absolute(target):
        return (True, path_flavour(target).normpath(target))
    if base_cwd and looks_absolute(base_cwd):
        mod = path_flavour(base_cwd)
        return (True, mod.normpath(mod.join(base_cwd, target)))
    return (True, None)


def _commit_tokens(text: str, committing: bool) -> list[tuple[str, str]]:
    """(token, kind) commit-creation tokens in one output text. Only a committing command's output counts
    (`[branch <hex>] msg` and full 40-hex OIDs); `git log`/`git show`/`cat` mirrors give nothing (P6)."""
    if not committing or not text:
        return []
    out = [(t, "commit_stdout") for t in COMMIT_STDOUT_RE.findall(text)] if "]" in text else []
    out += [(t, "full_oid") for t in _FULL_OID_RE.findall(text)]
    return out


def _git_fail(*texts: Any) -> bool:
    from tokenblame.provenance import _GIT_FAIL_RE

    return any(isinstance(t, str) and t and _GIT_FAIL_RE.search(t) for t in texts)


def _text_of_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(b.get("text")) for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


class _EvidenceSink:
    """Per-transcript evidence collector: dedups on (call_id, token, kind), a contest copy dominates an ok one."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str], tuple[Any, CommitEvidence]] = {}
        self.diag: Counter[str] = Counter()

    def add(self, anchor: Any, call_id: str, token: str, kind: str, cwd: Optional[str], call_ep: float,
            res_ep: float, agent: Optional[str], failed: Optional[str]) -> None:
        if not _HEX_TOKEN_RE.fullmatch(token or ""):
            return
        ev = CommitEvidence(oid_token=token, is_full_oid=len(token) == 40, evidence_kind=kind,
                            evidence_cwd=cwd, call_epoch=call_ep, result_epoch=res_ep, agent_id=agent,
                            call_id=call_id, status="contest" if failed else "ok", reason=failed or "")
        key = (call_id, token, kind)
        prev = self.items.get(key)
        if prev is None or (prev[1].status == "ok" and ev.status == "contest"):
            self.items[key] = (anchor, ev)

    def dump(self) -> tuple:
        return [(k, a, ev.to_dict()) for k, (a, ev) in self.items.items()], dict(self.diag)

    def load(self, state: tuple) -> None:
        self.items = {k: (a, CommitEvidence(**ev)) for k, a, ev in state[0]}
        self.diag = Counter(state[1])

    def torn(self, anchor: Any, line: str, idx: int) -> None:
        """A line that fails to parse but still carries a commit-format token: contest-only evidence."""
        toks = [(t, "commit_stdout") for t in extract_commit_oids_from_text(line)]
        gi = line.find('"gitOperation"')
        if gi >= 0:
            toks += [(t, "git_operation") for t in _GITOP_SHA_RE.findall(line[gi:])]
        if toks:
            self.diag["torn_lines_with_token"] += 1
        for tok, kind in toks:
            self.add(anchor, f"torn-{idx}", tok, kind, None, 0.0, 0.0, None, "torn_line")


def _attach_evidence(sink: _EvidenceSink, recs_by_anchor: dict[Any, SessionRecord],
                     fallback: Optional[SessionRecord]) -> None:
    for anchor, ev in sink.items.values():
        rec = recs_by_anchor.get(anchor) or fallback
        if rec is not None:
            rec.commit_evidence.append(ev)
    if fallback is not None and sink.diag:
        fallback.evidence_diag = {k: int(v) for k, v in sink.diag.items() if v}


def _js_string_literals(src: str) -> list[str]:
    out: list[str] = []
    for m in _JS_STR_RE.finditer(src):
        if m.group(1) is not None:
            try:
                out.append(json.loads('"' + m.group(1) + '"'))
            except ValueError:
                out.append(m.group(1))
        elif m.group(2) is not None:
            out.append(m.group(2).replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n"))
        else:
            out.append(m.group(3))
    return out


def _js_workdir(src: str) -> Optional[str]:
    vals = set()
    for m in _JS_WORKDIR_RE.finditer(src):
        lit = _JS_STR_RE.match(src, m.end())
        if lit:
            vals.update(_js_string_literals(lit.group(0)))
    return vals.pop() if len(vals) == 1 else None


# v3.1: Codex forked rollouts (session_meta.forked_from_id) open with a replay of the parent's history whose lines
# are re-stamped with the fork time (observed: the whole replay within ~1 ms of session_meta).
_LINE_TS_RE = re.compile(r'\{\s*"timestamp"\s*:\s*"([^"]+)"')
_FORK_REPLAY_WINDOW_S = 2.0

# v3.1: tool-call paths (hub cwd inference). Bounded per transcript; harvest cache only.
_TOOL_PATH_KEYS = ("file_path", "notebook_path", "path", "workdir", "cwd", "directory", "dir_path",
                   "target_file", "TargetFile", "AbsolutePath")
_TOOL_PATH_CAP = 200
_SHELL_PATH_TOKEN = r"(?P<p>\"[^\"]+\"|'[^']+'|[^\s;&|()<>]+)"
_CD_RE = re.compile(r"(?:^|[;&|(]|\s)cd\s+" + _SHELL_PATH_TOKEN)
_GIT_C_RE = re.compile(r"\bgit(?:\.exe)?\s+-C\s+" + _SHELL_PATH_TOKEN)
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+?)\s*$", re.M)


def _norm_tool_path(raw: Any, cwd: Optional[str]) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    p = raw.strip().strip("'\"")
    if not p or "\n" in p or len(p) > 1024:
        return None
    if p.startswith("~"):
        p = os.path.expanduser(p)
    if not looks_absolute(p):
        if not cwd or not looks_absolute(cwd):
            return None
        p = path_flavour(cwd).join(str(cwd), p)
    return path_flavour(p).normpath(p)


def _shell_paths(text: str) -> list[str]:
    if not text:
        return []
    return [m.group("p") for rx in (_CD_RE, _GIT_C_RE) for m in rx.finditer(text)]


def _tool_call_paths(raw_input: Any, cwd: Optional[str], shell_text: str = "") -> list[str]:
    """Paths a tool call names: file/dir arguments, `workdir`, `cd X`, `git -C X`, apply_patch file headers."""
    raws: list[Any] = []
    inp = raw_input
    if isinstance(inp, str) and inp.lstrip().startswith("{"):
        try:
            inp = json.loads(inp)
        except ValueError:
            pass
    if isinstance(inp, dict):
        raws += [inp.get(k) for k in _TOOL_PATH_KEYS if isinstance(inp.get(k), str)]
    elif isinstance(inp, str):
        raws += _PATCH_FILE_RE.findall(inp)
    raws += _shell_paths(shell_text)
    out = []
    for r in raws:
        p = _norm_tool_path(r, cwd)
        if p:
            out.append(p)
    return out


def _count_tool_paths(counts: dict[str, int], paths: list[str]) -> None:
    for p in paths:
        if p in counts or len(counts) < _TOOL_PATH_CAP:
            counts[p] = counts.get(p, 0) + 1


def _codex_output_items(out_val: Any) -> list[tuple[Optional[int], str, bool]]:
    """Normalize a Codex Gen 1/2/3 tool output into (exit_code | None, text, still_running) items.

    Gen 1/2 `function_call_output.output` is a str: JSON `{output, metadata:{exit_code}}` or headers
    (`Process exited with code N`, `Exit code: N`). Gen 3 `custom_tool_call_output.output` is a list of
    `{type:"input_text", text}` whose text is JSON `{chunk_id, exit_code, output, ...}`, `{status, value:{exit_code,
    output}}`, a still-running `{session_id, output}` (no exit code) or plain text. A bool is never an exit code."""
    def _int(v: Any) -> Optional[int]:
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    def _one(text: str) -> tuple[Optional[int], str, bool]:
        s = text.lstrip()
        if s.startswith("{"):
            try:
                j = json.loads(text)
            except ValueError:
                j = None
            if isinstance(j, dict):
                if "exit_code" in j:
                    return (_int(j.get("exit_code")), str(j.get("output") or ""), False)
                v = j.get("value")
                if isinstance(v, dict) and "exit_code" in v:
                    return (_int(v.get("exit_code")), str(v.get("output") or ""), False)
                if isinstance(v, dict) and "session_id" in v:
                    return (None, str(v.get("output") or ""), True)
                md = j.get("metadata")
                if isinstance(md, dict) and "exit_code" in md:
                    return (_int(md.get("exit_code")), str(j.get("output") or ""), False)
                if "session_id" in j:
                    return (None, str(j.get("output") or ""), True)
                return (None, text, False)
        m = _CODEX_EXIT_HDR_RE.search(text[:2000])
        if m:
            try:
                return (int(m.group(1)), text, False)
            except ValueError:
                return (None, text, False)
        return (None, text, False)

    if isinstance(out_val, str):
        return [_one(out_val)]
    if isinstance(out_val, list):
        items = []
        for it in out_val:
            if isinstance(it, dict) and isinstance(it.get("text"), str):
                items.append(_one(it["text"]))
            elif isinstance(it, str):
                items.append(_one(it))
        return items
    return []


def _codex_call_evidence(sink: _EvidenceSink, anchor: Any, cid: str, call: dict[str, Any], out_val: Any,
                         res_ep: float) -> None:
    """Emit paired evidence for one Codex shell call (Gen 1/2 function_call or Gen 3 `exec` JS cell)."""
    committing, ev_cwd = False, call.get("cwd")
    for cmd in call.get("cmds") or []:
        committing, ev_cwd = _commit_target(cmd, call.get("cwd"))
        if committing:
            break
    if not committing:
        return
    items = _codex_output_items(out_val)
    failed: Optional[str] = None
    if not isinstance(out_val, (str, list)):
        failed = "malformed_output"
    elif any(code is not None and code != 0 for code, _, _ in items):
        failed = "nonzero_exit"
    elif any(_CODEX_FAIL_TEXT_RE.search(t) for _, t, _ in items):
        failed = "script_error"
    elif _git_fail(*(t for _, t, _ in items)):
        failed = "git_fail_text"
    for code, text, running in items:
        toks = _commit_tokens(text, True)
        if not toks:
            continue
        reason = failed
        if reason is None and code is None:
            reason = "running_no_exit" if running else "no_exit_code"
            sink.diag["codex_running_no_exit" if running else "codex_plain_oid_no_exit"] += 1
        for tok, kind in toks:
            sink.add(anchor, cid, tok, kind, ev_cwd, call.get("ts", 0.0), res_ep, None, reason)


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
        # Additive tables only: `file_cache` also holds the archive of deleted transcripts, so neither its schema
        # version nor its columns move for them.
        self.conn.execute("CREATE TABLE IF NOT EXISTS file_ctime (path TEXT PRIMARY KEY, ctime_ns INTEGER NOT NULL)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS file_cursor (path TEXT PRIMARY KEY, revision TEXT NOT NULL, "
                          "mtime_ns INTEGER NOT NULL, dev INTEGER, ino INTEGER, offset INTEGER, line_no INTEGER, "
                          "sha256 TEXT, state BLOB)")
        self.conn.execute("CREATE TABLE IF NOT EXISTS source_cache (path TEXT PRIMARY KEY, state TEXT NOT NULL, "
                          "records_json TEXT NOT NULL)")
        # Records hold local days: in another time zone every log is read again, also one that is gone now and returns.
        zone = self.conn.execute("SELECT value FROM meta WHERE key = 'zone'").fetchone()
        if zone is None or zone[0] != zone_key():
            self.conn.execute("INSERT OR REPLACE INTO file_ctime SELECT path, -1 FROM file_cache")
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('zone', ?)", (zone_key(),))
        self.conn.commit()
        self.old_caches_unread = self._adopt_old_archives()

    def _adopt_old_archives(self) -> list[str]:
        """Take over, once per file, what the caches of older versions keep of deleted logs. Only a private copy of
        an old cache is opened. Returns the names of those that could not be read; they are tried again next time."""
        unread = []
        for old in sorted(self.db_path.parent.glob("harvest_cache*.sqlite"), reverse=True):  # newest version first
            key = "adopted:" + old.name
            if old.name >= self.db_path.name or self.conn.execute("SELECT 1 FROM meta WHERE key = ?",
                                                                  (key,)).fetchone():
                continue
            try:
                with _sqlite_snapshot(old) as conn:
                    rows = conn.execute("SELECT path, root_kind, mtime_ns, size, records_json, source_present "
                                        "FROM file_cache").fetchall()
                rows = [r[:5] for r in rows if not r[5] or not os.path.lexists(r[0])]
                for r in rows:
                    for d in json.loads(r[4]):
                        _cache_dict_to_record(d)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
                unread.append(old.name)
                continue
            self.conn.executemany("INSERT OR IGNORE INTO file_cache VALUES (?, ?, ?, ?, ?, 0)", rows)
            self.conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, str(len(rows))))
            self.conn.commit()
        return unread

    def forget(self) -> None:
        """`build --full`: read every live source and ask Git everything again. Archived rows of transcripts that
        are gone stay: a live row is only marked stale, never deleted."""
        self.conn.execute("UPDATE file_cache SET mtime_ns = -1 WHERE source_present = 1")
        for table in ("file_cursor", "source_cache", "repo_commits_cache", "repo_survival_cache", "git_memo"):
            if self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone():
                self.conn.execute(f"DELETE FROM {table}")
        self.conn.commit()

    def cursor_for(self, path: Path) -> JsonlCursor:
        row = self.conn.execute("SELECT dev, ino, offset, line_no, sha256, state FROM file_cursor WHERE path = ? "
                                "AND revision = ?", (str(path), _cursor_revision())).fetchone()
        return JsonlCursor(path, row)

    def put_cursor(self, cur: JsonlCursor) -> None:
        """Same transaction as the file's records: a killed build leaves both as they were."""
        if cur.row is None:
            self.conn.execute("DELETE FROM file_cursor WHERE path = ?", (str(cur.path),))
        else:
            self.conn.execute("INSERT OR REPLACE INTO file_cursor VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                              (str(cur.path), _cursor_revision(), cur.st.st_mtime_ns, *cur.row))

    def drop_old_cursors(self) -> None:
        self.conn.execute("DELETE FROM file_cursor WHERE mtime_ns < ? OR path IN "
                          "(SELECT path FROM file_cache WHERE source_present = 0)",
                          (int((time.time() - CURSOR_KEEP_SEC) * 1e9),))

    def get_source(self, path: str, state: str) -> Optional[list[dict[str, Any]]]:
        row = self.conn.execute("SELECT state, records_json FROM source_cache WHERE path = ?", (path,)).fetchone()
        return json.loads(row[1]) if row and row[0] == state else None

    def put_source(self, path: str, state: str, records: list[SessionRecord]) -> None:
        self.conn.execute("INSERT OR REPLACE INTO source_cache VALUES (?, ?, ?)",
                          (path, state, json.dumps([_record_to_cache_dict(r) for r in records])))

    def get_if_fresh(self, path: Path, st: Optional[os.stat_result] = None,
                     root_kind: Optional[str] = None) -> Optional[list[dict[str, Any]]]:
        """Cached records when mtime/size match. `st` supplies the stat (for a source stat'ed without following
        links); `root_kind`, when given, must also match, so a row written under another root or an older scheme
        is never reused."""
        if st is None:
            try:
                st = path.stat()
            except OSError:
                return None
        row = self.conn.execute(
            "SELECT mtime_ns, size, records_json, source_present, root_kind, ctime_ns FROM file_cache "
            "LEFT JOIN file_ctime USING (path) WHERE path = ?",
            (str(path),),
        ).fetchone()
        if row and root_kind is not None and row[4] != root_kind:
            return None
        # ctime: a rewrite with the same size whose mtime was put back. NULL in a cache from before this check.
        if row and row[0] == st.st_mtime_ns and row[1] == st.st_size and row[5] in (None, st.st_ctime_ns):
            if row[3] == 0:
                self.conn.execute(
                    "UPDATE file_cache SET source_present = 1 WHERE path = ?",
                    (str(path),),
                )
            records = json.loads(row[2])
            # Reparse changed providers' live traces. Keep archived sources.
            if any(r.get("observation_version") != _OBSERVATION_VERSIONS.get(r.get("provider"), 1)
                   for r in records):
                return None
            # #324: only a live Codex source can supply the missing Astra 6.3 request boundaries.
            if any(d.get("provider") == "codex" and d.get("model") == ASTRA63
                   and "astra_requests_v1" not in d for d in records):
                return None
            return records
        return None

    def put(self, path: Path, root_kind: str, records: list[SessionRecord],
            st: Optional[os.stat_result] = None) -> None:
        if st is None:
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
        self.conn.execute("INSERT OR REPLACE INTO file_ctime VALUES (?, ?)", (str(path), st.st_ctime_ns))

    def collect_purged_groups(
        self, root_kind: str, seen_paths: set[str]
    ) -> list[tuple[str, list[SessionRecord]]]:
        """Archived sessions whose log files are gone from disk: one (path, records) group per file."""
        groups: list[tuple[str, list[SessionRecord]]] = []
        rows = self.conn.execute(
            "SELECT path, records_json, source_present, mtime_ns FROM file_cache WHERE root_kind = ?",
            (root_kind,),
        ).fetchall()
        rows = [r for r in rows if r[0] not in seen_paths]
        # One file under two names (a home reached through a link) counts once: live, else its newest archive.
        folders: dict[str, str] = {}

        def real(p: str) -> str:
            d, name = os.path.split(p)
            if d not in folders:
                folders[d] = os.path.realpath(d)
            return os.path.join(folders[d], name)

        live = {real(p) for p in seen_paths} if rows else set()
        newest: dict[str, tuple[int, str]] = {}
        for p_str, _rjson, _present, mtime in rows:
            newest[real(p_str)] = max(newest.get(real(p_str), (-1, "")), (mtime, p_str))
        for p_str, rjson, present, _mtime in rows:
            if real(p_str) in live or newest[real(p_str)][1] != p_str:
                continue
            if present != 0:
                self.conn.execute(
                    "UPDATE file_cache SET source_present = 0 WHERE path = ?",
                    (p_str,),
                )
            recs = [_cache_dict_to_record(d) for d in json.loads(rjson)]
            for r in recs:  # written by a build that may have run in another time zone
                if r.epoch_sec > 0:
                    r.day, r.timestamp, _ = _to_seoul_time(r.epoch_sec)
                if r.first_request_epoch > 0:
                    r.first_request_ts = _to_seoul_time(r.first_request_epoch)[1]
            groups.append((p_str, recs))
        return groups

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
        "observation_version": _OBSERVATION_VERSIONS.get(r.provider, 1),
        **({"astra_requests_v1": r.buckets.astra_requests} if r.model == ASTRA63 else {}),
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
        **({"cache_write_1h": r.buckets.cache_write_1h, "cache_write_unsplit": r.buckets.cache_write_unsplit}
           if r.provider == "claude" else {}),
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
        "session_start_epoch": r.session_start_epoch,
        "session_end_epoch": r.session_end_epoch,
        "commit_evidence": [e.to_dict() for e in r.commit_evidence],
        "evidence_diag": r.evidence_diag,
        "first_request_epoch": r.first_request_epoch,
        "first_request_ts": r.first_request_ts,
        "tool_path_counts": r.tool_path_counts,
        **({"model_basis": r.model_basis} if r.model_basis else {}),
        **({"format_issues": r.format_issues} if r.format_issues else {}),
        **({"own_sum": r.own_sum} if r.own_sum else {}),
    }


def _cache_dict_to_record(d: dict[str, Any]) -> SessionRecord:
    requests = []
    rows = d.get("astra_requests_v1")
    if (d["model"] == ASTRA63 and isinstance(rows, list)
            and all(isinstance(row, (list, tuple)) and len(row) == len(AstraRequest._fields) for row in rows)):
        requests = [AstraRequest(*row) for row in rows]
    hour, unsplit = d.get("cache_write_1h", 0), d.get("cache_write_unsplit", 0)
    if d["provider"] == "claude" and "cache_write_1h" not in d:  # an older version, whose log may be gone
        ttl = (d.get("forensics") or {}).get("ttl") or {}
        hour, unsplit = _write_split(int(d.get("cache_write", 0)), int(ttl.get("cache_write_5m") or 0),
                                     int(ttl.get("cache_write_1h") or 0))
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
            astra_requests=requests,
            uncached_input=int(d.get("uncached_input", 0)),
            cache_write=int(d.get("cache_write", 0)),
            cache_write_1h=int(hour),
            cache_write_unsplit=int(unsplit),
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
        session_start_epoch=float(d.get("session_start_epoch") or 0.0),
        session_end_epoch=float(d.get("session_end_epoch") or 0.0),
        commit_evidence=[e for e in (CommitEvidence.from_dict(x) for x in (d.get("commit_evidence") or []))
                         if e is not None],
        evidence_diag={str(k): int(v) for k, v in (d.get("evidence_diag") or {}).items()
                       if isinstance(v, int) and not isinstance(v, bool)},
        first_request_epoch=float(d.get("first_request_epoch") or 0.0),
        first_request_ts=str(d.get("first_request_ts") or ""),
        tool_path_counts={str(k): int(v) for k, v in (d.get("tool_path_counts") or {}).items()
                          if isinstance(v, int) and not isinstance(v, bool)},
        model_basis=dict(d.get("model_basis") or {}),
        format_issues=dict(d.get("format_issues") or {}),
        own_sum=dict(d.get("own_sum") or {}),
    )


def _open_record_state(r: SessionRecord) -> tuple:
    """A record the Codex parser is still adding to, as plain values."""
    return ({**_record_to_cache_dict(r), "astra_requests_v1": []}, [tuple(q) for q in r.buckets.astra_requests],
            r.speed_tier)


def _open_record(state: tuple) -> SessionRecord:
    d, requests, tier = state
    rec = _cache_dict_to_record(d)
    # set after construction: pricing is bound once, when the whole transcript has been read
    rec.buckets.astra_requests = [AstraRequest(*q) for q in requests]
    rec.speed_tier = tier
    return rec


def claude_has_tokens(usage: dict[str, Any]) -> bool:
    its = usage.get("iterations")
    return any(usage.get(k) for k in _CLAUDE_FIELDS) or (
        isinstance(its, list) and any(isinstance(it, dict) and claude_has_tokens(it) for it in its))


def _claude_write_split(usage: dict[str, Any]) -> tuple[int, int]:
    """(one-hour cache writes, cache writes whose duration the log does not say) of one call."""
    cc = usage.get("cache_creation")
    five, hour = ((_nonneg_int(cc.get(f"ephemeral_{k}_input_tokens")) for k in ("5m", "1h"))
                  if isinstance(cc, dict) else (0, 0))
    return _write_split(_nonneg_int(usage.get("cache_creation_input_tokens")), five, hour)


def _write_split(total: int, five: int, hour: int) -> tuple[int, int]:
    return (hour, total - five - hour) if five + hour <= total else (0, total)


def claude_answer_key(answers: dict[Any, dict[str, Any]], req_id: Any, message_id: Any) -> Any:
    """The dedup key of one usage record. A requestId holds one answer unless a second, different non-empty
    message.id appears (an attempt and its fallback). A record without an id belongs to the answer open for that
    requestId, and an answer opened without an id takes the first id that arrives. `answers` is the per-file state."""
    mid = message_id if isinstance(message_id, str) and message_id else None
    st = answers.get(req_id)
    if st is None:
        answers[req_id] = {"ids": {mid: req_id} if mid else {}, "open": req_id, "keys": [req_id]}
        return req_id
    if mid:
        key = st["ids"].get(mid)
        if key is None:
            key = req_id if not st["ids"] else f"{req_id}\x00{mid}"
            st["ids"][mid] = key
            if key not in st["keys"]:
                st["keys"].append(key)
        st["open"] = key
    return st["open"]


def parse_claude_jsonl(path: Path, max_lines: Optional[int] = None,
                       skip_lines: Optional[Container[int]] = None,
                       cursor: Optional[JsonlCursor] = None) -> list[SessionRecord]:
    """Parse one Claude Code JSONL file, deduplicating streaming chunks by requestId.

    `max_lines` parses only the first N lines (a prefix), as if the file ended there; `skip_lines` ignores the given
    0-based line indexes (#378 item segments). `cursor` reads the file and may continue from a stored state."""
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
    answers: dict[Any, dict[str, Any]] = {}  # requestId -> its answers (claude_answer_key)
    call_cmd_fp: dict[str, Optional[str]] = {}  # tool_use id -> argument hash (in memory only)
    call_res_fp: dict[str, Optional[str]] = {}  # tool_use id -> result hash (in memory only)
    req_anon_calls: dict[str, list[tuple[str, str, Optional[str], str]]] = {}  # tool_use blocks without an id
    ordered: dict[str, dict[tuple, tuple[str, bool]]] = {}
    # Writer v3: shell tool_use id -> (command, call cwd, call epoch, agentId, requestId); paired evidence sink
    shell_calls: dict[str, tuple[str, Optional[str], float, Optional[str], str]] = {}
    sink = _EvidenceSink()
    life_lo = 0.0
    life_hi = 0.0
    tool_paths: dict[str, int] = {}
    tool_path_seen: set[str] = set()
    unread: dict[str, int] = {}  # record types with token counts that are not read
    no_usage: dict[str, tuple] = {}  # requestId -> a `dedup` row for an answer without a usage object
    last_line: dict[str, Any] = {}
    own_sum: dict[str, Any] = {}  # Claude Code's own sum, from the last `cost-state` line
    seen_ts = ""  # latest time on the lines that are not read otherwise

    if cursor is not None and cursor.state is not None:
        (session_id, dedup, transcript_oids, tool_id_to_label, paired_outcomes, extra, boundaries, rf_cands,
         result_ids, error_ids, req_tool_ids, call_cmd_fp, call_res_fp, req_anon_calls, ordered, shell_calls,
         life_lo, life_hi, tool_paths, tool_path_seen, unread, no_usage, last_line, own_sum, seen_ts,
         answers, sink_state) = cursor.state
        sink.load(sink_state)
        observed_results = len(paired_outcomes)

    def _state() -> tuple:
        return (session_id, dedup, transcript_oids, tool_id_to_label, paired_outcomes, extra, boundaries, rf_cands,
                result_ids, error_ids, req_tool_ids, call_cmd_fp, call_res_fp, req_anon_calls, ordered, shell_calls,
                life_lo, life_hi, tool_paths, tool_path_seen, unread, no_usage, last_line, own_sum, seen_ts,
                answers, sink.dump())

    try:
        for idx, line in enumerate(iter_jsonl_lines(path)) if cursor is None else cursor.lines(_state):
                if max_lines is not None and idx >= max_lines:
                    break
                if skip_lines is not None and idx in skip_lines:
                    continue
                line_oids =extract_commit_oids_from_text(line) if "] " in line else []
                for oid in line_oids:
                    if oid not in transcript_oids:
                        transcript_oids.append(oid)
                has_usage = '"usage"' in line
                has_tool_res = '"tool_result"' in line
                if not has_usage and ('okens"' in line or '"assistant"' in line):
                    kind = _LINE_TYPE_RE.match(line)
                    if kind is None or kind.group(1) == "assistant" or kind.group(1) not in log_format.CLAUDE_TYPES:
                        _claude_odd_line(line, unread, no_usage, last_line)
                    elif kind.group(1) == "cost-state":
                        own_sum = {"idx": idx, "at": max(life_hi, _iso_epoch(seen_ts)), "usage": _claude_own_sum(line)}
                if not has_usage and not has_tool_res:
                    at = line.rfind('"timestamp":"')
                    if at >= 0:
                        seen_ts = max(seen_ts, line[at + 13:at + 37])
                if '"compact_boundary"' in line and not has_usage:
                    try:
                        cb = json.loads(line)
                    except ValueError:
                        cb = None
                    if isinstance(cb, dict) and cb.get("subtype") == "compact_boundary":
                        boundaries.append(idx)
                        continue
                if not has_usage and not has_tool_res and not line_oids and '"gitOperation"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    sink.torn(None, line, idx)
                    continue
                if not isinstance(d, dict):
                    continue
                ln_ep = _iso_epoch(d.get("timestamp"))
                if ln_ep > 0:
                    life_lo = ln_ep if life_lo == 0.0 else min(life_lo, ln_ep)
                    life_hi = max(life_hi, ln_ep)
                msg = d.get("message")
                if not isinstance(msg, dict):
                    continue
                if has_tool_res:
                    content = msg.get("content")
                    if isinstance(content, list):
                        n_results = sum(1 for b in content if isinstance(b, dict) and b.get("type") == "tool_result")
                        for blk in content:
                            if isinstance(blk, dict) and blk.get("type") == "tool_result":
                                tid = str(blk.get("tool_use_id") or "")
                                if tid and tid in shell_calls:
                                    _claude_result_evidence(sink, shell_calls[tid], tid, blk,
                                                            d.get("toolUseResult") if n_results == 1 else None,
                                                            ln_ep, d.get("cwd"))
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
                req_id = claude_answer_key(answers, req_id, msg.get("id"))
                prev_tools = dedup[req_id][7] if req_id in dedup else []
                cur_tools = list(prev_tools)
                content = msg.get("content")
                if isinstance(content, list):
                    for position, blk in enumerate(content):
                        if isinstance(blk, dict) and blk.get("type") == "tool_use":
                            sh_id = str(blk.get("id") or "")
                            tp_key = sh_id or f"{req_id}:{_fingerprint(blk.get('input'))}"
                            if tp_key not in tool_path_seen:
                                tool_path_seen.add(tp_key)
                                _count_tool_paths(tool_paths, _tool_call_paths(
                                    blk.get("input"), d.get("cwd"), _shell_command_text(blk.get("input"))))
                            if sh_id and str(blk.get("name") or "").strip().lower() in _SHELL_TOOL_NAMES:
                                agent = d.get("agentId")
                                shell_calls.setdefault(sh_id, (
                                    _shell_command_text(blk.get("input")), d.get("cwd"), ln_ep,
                                    agent if isinstance(agent, str) and agent else None, req_id))
                            lbl = _safe_tool_label(blk.get("name"), blk.get("input"))
                            call_key = (blk["id"],) if blk.get("id") else (d.get("uuid"), position)
                            ordered.setdefault(req_id, {})[call_key] = _trace_call(lbl, blk.get("input"))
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
                                               "think_chars": 0, "think_blocks": 0, "lines": set(),
                                               "version": d.get("version")})
                line_id = d.get("uuid") or f"line-{idx}"
                if line_id not in ex["lines"] and isinstance(content, list):
                    ex["lines"].add(line_id)
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "thinking":
                            ex["think_blocks"] += 1
                            ex["think_chars"] += len(blk.get("thinking") or "")
                counted = (speed_tier, usage, d.get("timestamp") or "")
                prev = dedup.get(req_id)
                if prev is not None and claude_has_tokens(prev[2]) and not claude_has_tokens(usage):
                    counted = prev[1:4]  # an all-zero record never wipes counts already read
                dedup[req_id] = (
                    model,
                    *counted,
                    d.get("cwd"),
                    d.get("gitBranch"),
                    bool(d.get("isSidechain", False)),
                    cur_tools,
                )
    except OSError:
        return []

    for req_id, (version, row) in no_usage.items():
        if req_id not in dedup:
            dedup[req_id], extra[req_id] = row, {"version": version}
    if not dedup:
        day, iso_ts, epoch_sec = _to_seoul_time(last_line.get("timestamp"))
        return log_format.finish([], unread, session_id=session_id, provider="claude", model="claude-unknown", day=day,
                                 timestamp=iso_ts, epoch_sec=epoch_sec, cwd=last_line.get("cwd"))

    # An answer without tokens is no row of its own when its request has another answer: fold its calls into it.
    folded: dict[Any, Any] = {}
    for st in answers.values():
        keys = [k for k in st["keys"] if k in dedup]
        if len(keys) < 2:
            continue
        real = [k for k in keys if claude_has_tokens(dedup[k][2])]
        keep = real[0] if real else keys[-1]
        for k in keys:
            if k == keep or k in real:
                continue
            folded[k] = keep
            gone = dedup.pop(k)
            dedup[keep] = (*dedup[keep][:7], list(dict.fromkeys([*dedup[keep][7], *gone[7]])))
            ordered[keep] = {**ordered.get(keep, {}), **ordered.pop(k, {})}
            ids = req_tool_ids.setdefault(keep, [])
            ids += [t for t in req_tool_ids.pop(k, []) if t not in ids]
            req_anon_calls.setdefault(keep, []).extend(req_anon_calls.pop(k, []))
            if k in extra:
                ex, old = extra.setdefault(keep, extra[k]), extra.pop(k)
                if ex is not old:
                    ex["think_chars"] += old["think_chars"]
                    ex["think_blocks"] += old["think_blocks"]
                    if old["first_idx"] < ex["first_idx"]:
                        ex["first_idx"], ex["first_ts"] = old["first_idx"], old["first_ts"]

    grouped: dict[tuple[str, str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    outcomes_by_key: dict[tuple[str, str, str], list[list[tuple[str, str, Optional[str], str]]]] = {}
    # Per-key thinking counters and per-request timing rows for the TTL cliff / compaction windows
    think_by_key: dict[tuple[str, str, str], dict[str, int]] = {}
    req_rows: list[dict[str, Any]] = []
    req_key: dict[str, tuple[str, str, str]] = {}
    trace = TurnTrace()
    more_calls: list[tuple] = []  # calls inside a request that its top-level usage leaves out
    # Claude Code's own sum minus our requests up to that line
    rest = None if own_sum.get("usage") is None else {m: list(row) for m, row in own_sum["usage"].items()}
    after = 0

    def _take(call_model: str, values: tuple[int, ...]) -> None:
        if rest is not None:
            row = rest.setdefault(call_model.split("[")[0], [0, 0, 0, 0])
            row[:] = [a - b for a, b in zip(row, values)]

    for req_id, (model, speed_tier, usage, ts, cwd, branch, is_side, req_tools) in dedup.items():
        trace.append(list(ordered.get(req_id, {}).values()))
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
        rec.note_request(epoch_sec, iso_ts)
        rec.request_count += 1
        version = (extra.get(req_id) or {}).get("version")
        # Claude Code itself (a line with a version) always writes all four fields.
        need = len(_CLAUDE_FIELDS) if version else 1
        for name, problem in (log_format.token_problems(usage, _CLAUDE_FIELDS[:need], _CLAUDE_FIELDS[need:])
                              if usage else [("usage", log_format.MISSING)]):
            log_format.note(rec.format_issues, version, name, problem)
        out_det = usage.get("output_tokens_details")
        outp = _nonneg_int(usage.get("output_tokens"))
        reas = _nonneg_int(out_det.get("thinking_tokens")) if isinstance(out_det, dict) else 0
        u_in = _nonneg_int(usage.get("input_tokens"))
        c_wr = _nonneg_int(usage.get("cache_creation_input_tokens"))
        c_rd = _nonneg_int(usage.get("cache_read_input_tokens"))
        rec.buckets.uncached_input += u_in
        rec.buckets.cache_write += c_wr
        rec.buckets.cached_read += c_rd
        hour, unsplit = _claude_write_split(usage)
        rec.buckets.cache_write_1h += hour
        rec.buckets.cache_write_unsplit += unsplit
        # thinking_tokens stays the only reasoning source when reported. Only when a request carries
        # thinking text but no thinking_tokens is ~chars/4 (capped at output_tokens) moved from visible to
        # reasoning, and the request is counted as CHAR_FALLBACK; generated_output is unchanged.
        ex = extra.get(req_id) or {}
        calls = _claude_more_calls(usage, model, version, unread)
        more_calls += [(c, req_id, cwd, branch, is_side, iso_ts, epoch_sec) for c in calls]
        if own_sum and ex.get("first_idx", 0) > own_sum["idx"]:
            after += 1
        else:
            for call_model, _speed, values, _split in ((model, "", (u_in, c_wr, c_rd, outp), ()), *calls):
                _take(call_model, values)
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
                         "cw5": _nonneg_int(cc.get("ephemeral_5m_input_tokens")),
                         "cw1h": _nonneg_int(cc.get("ephemeral_1h_input_tokens")), "read": "Read" in req_tools})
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

    req_key.update({k: req_key[keep] for k, keep in folded.items()})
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
        trace.attach(rec.forensics)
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
    _attach_evidence(sink, {rid: grouped[k] for rid, k in req_key.items() if k in grouped},
                     out_recs[-1] if out_recs else None)
    if own_sum:
        out_recs[-1].own_sum = {"at": own_sum["at"], "rest": rest, "after": after}
    # Last, so that turns, tools and commit evidence stay with the requests of the transcript.
    for (call_model, speed_tier, values, (hour, unsplit)), req_id, cwd, branch, is_side, iso_ts, epoch_sec in more_calls:
        key = (call_model, req_key[req_id][1], speed_tier)
        rec = grouped.get(key)
        if rec is None:
            rec = grouped[key] = SessionRecord(
                session_id=session_id, provider="claude", model=call_model, speed_tier=speed_tier, status="MEASURED",
                bucket_fidelity="4_bucket", day=key[1], timestamp=iso_ts, epoch_sec=epoch_sec, cwd=cwd,
                git_branch=branch, is_sidechain=is_side)
            out_recs.append(rec)
        if epoch_sec > rec.epoch_sec:
            rec.epoch_sec, rec.timestamp = epoch_sec, iso_ts
        rec.note_request(epoch_sec, iso_ts)
        rec.request_count += 1
        rec.buckets.add(TokenBuckets(*values, cache_write_1h=hour, cache_write_unsplit=unsplit))
        if rec.forensics is not None and rec.forensics.get("ttl"):
            rec.forensics["ttl"]["cache_write_total"] += values[1]
    for rec in out_recs:
        rec.session_start_epoch = life_lo
        rec.session_end_epoch = life_hi
        rec.tool_path_counts = dict(tool_paths)
    return log_format.finish(out_recs, unread)


_CLAUDE_FIELDS = ("output_tokens", "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_LINE_TYPE_RE = re.compile(r'\{"type": ?"([^"\\]*)"')


def _claude_own_sum(line: str) -> Optional[dict[str, list[int]]]:
    """model -> [input, cache write, cache read, output] of a `cost-state` line; None when it cannot be read."""
    out: dict[str, list[int]] = {}
    try:
        for model, u in json.loads(line)["modelUsage"].items():
            row = [u[k] for k in ("inputTokens", "cacheCreationInputTokens", "cacheReadInputTokens", "outputTokens")]
            if any(type(n) is not int or n < 0 for n in row):
                return None
            have = out.setdefault(model.split("[")[0], [0, 0, 0, 0])
            have[:] = [a + b for a, b in zip(have, row)]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return out


def _claude_more_calls(usage: dict[str, Any], model: str, version: Any,
                       unread: dict[str, int]) -> list[tuple[str, str, tuple[int, int, int, int], tuple[int, int]]]:
    """(model, speed, tokens, `_claude_write_split`) of the calls in `usage.iterations` that the top-level usage leaves out: the advisor's,
    and a compaction by the API. `message` iterations are in the top-level numbers. Other types are only named."""
    out = []
    its = usage.get("iterations")
    for it in its if isinstance(its, list) else ():
        kind = it.get("type") if isinstance(it, dict) else "message"
        if kind == "message":
            continue
        of = it.get("model") or (model if kind == "compaction" else None)
        if (kind in ("advisor_message", "compaction") and isinstance(of, str)
                and not log_format.token_problems(it, _CLAUDE_FIELDS[:2], _CLAUDE_FIELDS[2:])):
            values = tuple(_nonneg_int(it.get(k)) for k in (*_CLAUDE_FIELDS[1:], _CLAUDE_FIELDS[0]))
            if any(values):
                out.append((of, "fast" if it.get("speed") == "fast" else "standard", values, _claude_write_split(it)))
        elif log_format.has_token_counts(it):
            log_format.note(unread, version, kind, log_format.UNKNOWN_TYPE)
    return out


def _claude_odd_line(line: str, unread: dict[str, int], no_usage: dict[str, tuple], last_line: dict[str, Any]) -> None:
    """A line that is not read otherwise: an answer without usage, or an unknown record type with token counts."""
    try:
        d = json.loads(line)
    except ValueError:
        return
    if not isinstance(d, dict):
        return
    kind, msg = d.get("type"), d.get("message")
    if kind == "assistant":
        model = msg.get("model") if isinstance(msg, dict) else None
        if d.get("version") and model and model != "<synthetic>" and "usage" not in msg:
            no_usage[d.get("requestId") or msg.get("id") or f"line-{len(no_usage)}"] = (d["version"], (
                str(model), "standard", {}, d.get("timestamp") or "", d.get("cwd"), d.get("gitBranch"),
                bool(d.get("isSidechain", False)), []))
    elif not (isinstance(kind, str) and kind in log_format.CLAUDE_TYPES) and log_format.has_token_counts(d):
        log_format.note(unread, d.get("version"), kind, log_format.UNKNOWN_TYPE)
        last_line.update(timestamp=d.get("timestamp"), cwd=d.get("cwd"))


def _claude_result_evidence(sink: _EvidenceSink, call: tuple[str, Optional[str], float, Optional[str], str],
                            tid: str, blk: dict[str, Any], tur: Any, res_ep: float, res_cwd: Any) -> None:
    """Paired Claude `Bash` tool_use -> tool_result evidence (design harvester step 1).

    Fail-closed gates: `is_error is True`, a non-dict `toolUseResult` (every observed error result is a str),
    `interrupted is True`, `timedOutAfterMs` set, git failure text. Failed calls still emit `contest` evidence.
    `persistedOutputPath` is never opened: only the inline preview is read."""
    command, call_cwd, call_ep, agent, req_id = call
    base_cwd = call_cwd if isinstance(call_cwd, str) and call_cwd else (res_cwd if isinstance(res_cwd, str) else None)
    stdout = tur.get("stdout") if isinstance(tur, dict) else None
    stderr = tur.get("stderr") if isinstance(tur, dict) else None
    content_text = _text_of_content(blk.get("content"))
    failed: Optional[str] = None
    if blk.get("is_error") is True or blk.get("isError") is True:
        failed = "is_error"
    elif not isinstance(tur, dict):
        failed = "non_dict_result"
    elif tur.get("interrupted") is True:
        failed = "interrupted"
    elif tur.get("timedOutAfterMs") is not None:
        failed = "timed_out"
    elif _git_fail(stdout, stderr, content_text):
        failed = "git_fail_text"
    committing, ev_cwd = _commit_target(command, base_cwd)
    toks: list[tuple[str, str]] = []
    gop = tur.get("gitOperation") if isinstance(tur, dict) else None
    commit = gop.get("commit") if isinstance(gop, dict) else None
    sha = commit.get("sha") if isinstance(commit, dict) else None
    if isinstance(sha, str) and _HEX_TOKEN_RE.fullmatch(sha):
        toks.append((sha, "git_operation"))
    for text in (stdout if isinstance(stdout, str) else "", content_text):
        toks += _commit_tokens(text, committing)
    for tok, kind in toks:
        cwd = ev_cwd if committing else base_cwd
        sink.add(req_id, tid, tok, kind, cwd, call_ep, res_ep, agent, failed)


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


# #324 (release324): request-aware Astra 6.3 capture. Each priced request keeps its own disjoint counts so the
# 272K-input long-context boundary and the 30m/12h write durations are applied per request, never per segment.
def _astra_tier(*sources: dict[str, Any]) -> str:
    tiers = set()
    for source in sources:
        for key in ("service_tier", "speed_tier", "speed"):
            if key in source:
                value = source[key]
                if not isinstance(value, str):
                    return "unknown"
                tier = value.strip().lower()
                tiers.add("fast" if tier == "priority" else tier)
    if not tiers:
        return "standard"
    return next(iter(tiers)) if len(tiers) == 1 else "unknown"


_ASTRA_WRITE_KEYS = frozenset({"cache_write_30m_input_tokens", "cache_write_12h_input_tokens",
                               "cache_write_input_tokens", "cache_write_ttl"})


def _astra_counts(u: dict[str, Any], tier: str) -> tuple[tuple[int, ...], Optional[AstraRequest]]:
    """Preserve available counters, but require complete request evidence for the built-in price."""
    valid = all(k in u for k in ("input_tokens", "cached_input_tokens", "output_tokens"))
    if any(k.startswith(("cache_write", "cache_creation")) and k not in _ASTRA_WRITE_KEYS for k in u):
        valid = False

    def count(key: str) -> int:
        nonlocal valid
        n = u.get(key, 0)
        if type(n) is int and 0 <= n < 2**63:
            return n
        valid = False
        return 0

    inp, cached = count("input_tokens"), count("cached_input_tokens")
    out, reasoning = count("output_tokens"), count("reasoning_output_tokens")
    short_write = count("cache_write_30m_input_tokens")
    long_write = count("cache_write_12h_input_tokens")
    writes = count("cache_write_input_tokens") if "cache_write_input_tokens" in u else short_write + long_write
    if "cache_write_ttl" in u:
        if ("cache_write_input_tokens" not in u or "cache_write_30m_input_tokens" in u
                or "cache_write_12h_input_tokens" in u):
            valid = False
        elif u["cache_write_ttl"] == "30m":
            short_write = writes
        elif u["cache_write_ttl"] == "12h":
            long_write = writes
        else:
            valid = False
    request = AstraRequest(tier, inp - cached - writes, short_write, cached, out, long_write)
    counts = inp, cached, writes, out, reasoning
    if not valid or reasoning > out or short_write + long_write != writes or not request.valid():
        return counts, None
    return counts, request


def parse_codex_rollout(path: Path, diag_out: Optional[dict[str, int]] = None,
                        max_lines: Optional[int] = None,
                        cursor: Optional[JsonlCursor] = None) -> list[SessionRecord]:
    """Parse one Codex rollout (`.jsonl` or streamed `.jsonl.zst`) without double-counting cumulative
    total_token_usage; also harvests paired commit-creation evidence (writer v3).

    A `.zst` path with no zstd reader raises ZstUnavailable (so the caller never caches an empty result);
    a corrupt frame never raises: the lines read so far are kept and `diag_out["zst_corrupt"]` is set."""
    if path.name.endswith(".zst") and _zstd_backend() is None:
        raise ZstUnavailable("no zstd reader: Python < 3.14 without `zstandard` and no `zstd` CLI on PATH")
    session_id = _rollout_stem(path)
    is_sub = False
    parent_id: Optional[str] = None
    cwd: Optional[str] = None
    git_sha: Optional[str] = None
    git_branch: Optional[str] = None
    git_origin: Optional[str] = None
    current_model = "codex-unknown"
    session_ts = ""
    prev_total: Optional[dict[str, Any]] = None
    turn_context: dict[str, Any] = {}
    astra_seen: set[tuple[Any, ...]] = set()  # #324 Astra replay markers
    grouped: dict[tuple[str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    pending_tools: list[str] = []
    trace = TurnTrace()
    pending_order: list[tuple[str, bool]] = []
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
    # Writer v3: call_id -> {cmds, cwd, ts}; evidence anchored to a pending slot resolved at the next token_count
    shell_calls: dict[str, dict[str, Any]] = {}
    sink = _EvidenceSink()
    ev_slot = 0  # evidence emitted now belongs to the record keyed at the next token_count
    anchor_keys: dict[int, tuple[str, str]] = {}
    life_lo = 0.0
    life_hi = 0.0
    diag: dict[str, int] = {}
    tool_paths: dict[str, int] = {}
    tool_path_seen: set[str] = set()
    fork_ts: Optional[float] = None  # set by a forked session_meta: replayed parent lines follow
    version: Optional[str] = None
    unread: dict[str, int] = {}  # record types with token counts that are not read

    if cursor is not None and cursor.state is not None:
        (session_id, is_sub, parent_id, cwd, git_sha, git_branch, git_origin, current_model, session_ts, prev_total,
         turn_context, astra_seen, groups, turns_by_key, pending_tools, trace.order, trace.first, pending_order,
         pending_cids, cids_by_key, codex_cmd_fp, codex_res_fp, call_id_to_label, paired_outcomes, transcript_oids,
         rf_cands, call_ok, last_key, shell_calls, ev_slot, anchor_keys, life_lo, life_hi, diag, tool_paths,
         tool_path_seen, fork_ts, version, unread, sink_state) = cursor.state
        grouped = {k: _open_record(d) for k, d in groups}
        rf_pending = [e for e in rf_cands if e[2] is None]  # the same lists: a later token_count fills in the key
        sink.load(sink_state)
        observed_results = len(paired_outcomes)

    def _state() -> tuple:
        return (session_id, is_sub, parent_id, cwd, git_sha, git_branch, git_origin, current_model, session_ts,
                prev_total, turn_context, astra_seen, [(k, _open_record_state(r)) for k, r in grouped.items()],
                turns_by_key, pending_tools, trace.order, trace.first, pending_order, pending_cids, cids_by_key,
                codex_cmd_fp, codex_res_fp, call_id_to_label, paired_outcomes, transcript_oids, rf_cands, call_ok,
                last_key, shell_calls, ev_slot, anchor_keys, life_lo, life_hi, diag, tool_paths, tool_path_seen,
                fork_ts, version, unread, sink.dump())

    try:
        for idx, line in enumerate(iter_jsonl_lines(path, diag)) if cursor is None else cursor.lines(_state):
                if max_lines is not None and idx >= max_lines:
                    break
                if fork_ts is not None:
                    # A forked rollout first replays the parent's whole history, re-stamped with the fork time;
                    # the parent's own rollout already counts it. Skip that leading run (tokens, tool calls,
                    # evidence, OIDs); only turn_context passes, for the model and cwd of the fork's own turns.
                    m_ts = _LINE_TS_RE.match(line)
                    l_ep = _iso_epoch(m_ts.group(1)) if m_ts else 0.0
                    if l_ep and l_ep - fork_ts <= _FORK_REPLAY_WINDOW_S:
                        diag["codex_fork_replay_lines"] = diag.get("codex_fork_replay_lines", 0) + 1
                        if '"turn_context"' not in line[:200]:
                            continue
                    else:
                        fork_ts = None
                if "] " in line and ("function_call_output" in line or "custom_tool_call_output" in line):
                    for oid in extract_commit_oids_from_text(line):
                        if oid not in transcript_oids:
                            transcript_oids.append(oid)
                try:
                    d = json.loads(line)
                except ValueError:
                    if "] " in line:
                        sink.torn(ev_slot, line, idx)
                    continue
                if not isinstance(d, dict):
                    continue
                ln_ep = _iso_epoch(d.get("timestamp"))
                if ln_ep > 0:
                    life_lo = ln_ep if life_lo == 0.0 else min(life_lo, ln_ep)
                    life_hi = max(life_hi, ln_ep)
                ev_type = d.get("type")
                payload = d.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("type") if ev_type == "event_msg" else ev_type
                if ("oken" in line and kind not in (log_format.CODEX_EVENTS if ev_type == "event_msg"
                                                    else log_format.CODEX_TYPES)
                        and log_format.has_token_counts(payload)):
                    log_format.note(unread, version, kind, log_format.UNKNOWN_TYPE)
                if ev_type == "session_meta":
                    version = payload.get("cli_version") or version
                    meta_id = payload.get("id") or payload.get("session_id")
                    session_id = meta_id if isinstance(meta_id, str) and meta_id else session_id
                    cwd = payload.get("cwd") or cwd
                    git_info = payload.get("git") or {}
                    if isinstance(git_info, dict):
                        # Current rollouts write commit_hash / repository_url; older ones sha / origin_url.
                        git_sha = git_info.get("commit_hash") or git_info.get("sha") or git_sha
                        git_branch = git_info.get("branch") or git_branch
                        git_origin = git_info.get("repository_url") or git_info.get("origin_url") or git_origin
                    session_ts = d.get("timestamp") or payload.get("timestamp") or session_ts
                    is_sub, parent_id = _codex_subagent_link(payload.get("source"), payload.get("parent_thread_id"))
                    if idx == 0 and payload.get("forked_from_id") and _iso_epoch(d.get("timestamp")) > 0:
                        fork_ts = _iso_epoch(d.get("timestamp"))
                elif ev_type == "turn_context":
                    turn_context = payload
                    current_model = payload.get("model") or current_model
                    cwd = payload.get("cwd") or cwd
                if ev_type == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
                    sc_id = str(payload.get("call_id") or "")
                    sc_name = str(payload.get("name") or "").strip().lower()
                    tp_key = sc_id or f"{idx}"
                    if tp_key not in tool_path_seen:
                        tool_path_seen.add(tp_key)
                        tp_in = payload.get("arguments") if payload.get("type") == "function_call" else payload.get("input")
                        if payload.get("type") == "custom_tool_call" and sc_name == "exec" and isinstance(tp_in, str):
                            wd = _js_workdir(tp_in)
                            lits = _js_string_literals(tp_in)
                            _count_tool_paths(tool_paths, ([_norm_tool_path(wd, cwd)] if wd and _norm_tool_path(wd, cwd) else [])
                                              + [p for p in (_norm_tool_path(x, cwd) for lit in lits for x in _shell_paths(lit)) if p])
                        else:
                            _count_tool_paths(tool_paths, _tool_call_paths(tp_in, cwd, _shell_command_text(tp_in)))
                    if sc_id and payload.get("type") == "custom_tool_call" and sc_name == "exec":
                        js = payload.get("input")
                        if isinstance(js, str):
                            wd = _js_workdir(js)
                            shell_calls.setdefault(sc_id, {"cmds": _js_string_literals(js),
                                                           "cwd": wd or cwd, "ts": ln_ep})
                    elif sc_id and payload.get("type") == "function_call" and sc_name in _CODEX_SHELL_FN_NAMES:
                        args = payload.get("arguments")
                        if isinstance(args, str) and args.lstrip().startswith("{"):
                            try:
                                args = json.loads(args)
                            except ValueError:
                                pass
                        wd = args.get("workdir") if isinstance(args, dict) else None
                        shell_calls.setdefault(sc_id, {"cmds": [_shell_command_text(args)],
                                                       "cwd": wd if isinstance(wd, str) and wd else cwd,
                                                       "ts": ln_ep})
                if ev_type == "response_item" and payload.get("type") in ("function_call", "custom_tool_call"):
                    lbl = _safe_tool_label(payload.get("name"), payload.get("arguments") or payload.get("input"))
                    pending_order.append(_trace_call(lbl, payload.get("arguments") or payload.get("input")))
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
                    if cid and cid in shell_calls:
                        _codex_call_evidence(sink, ev_slot, cid, shell_calls[cid], payload.get("output"), ln_ep)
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
                    problems = []
                    if info and not isinstance(total_u, dict):  # repeats cannot be told apart without the total
                        problems = [("total_token_usage", log_format.MISSING)]
                        total_u, last_u = {}, None
                    elif not isinstance(total_u, dict) or total_u == prev_total:
                        continue
                    astra = current_model == ASTRA63
                    identifiable = False
                    if astra:
                        # #324: a replay may differ in ancillary fields or arrive after a later snapshot.
                        marker = (total_u.get("input_tokens"), total_u.get("output_tokens"))
                        if not all(type(n) is int for n in marker):
                            marker = (total_u.get("total_tokens"),)
                        identifiable = all(type(n) is int and n >= 0 for n in marker)
                        if identifiable:
                            if marker in astra_seen:
                                continue
                            astra_seen.add(marker)
                    if isinstance(last_u, dict) and last_u:
                        u = last_u
                    elif prev_total is None:
                        u = total_u
                    elif astra:
                        # #324: a cumulative delta can span multiple calls. Retain tokens only.
                        u = {k: max(0, n - prev_total.get(k, 0)) for k, n in total_u.items()
                             if type(n) is int and type(prev_total.get(k, 0)) is int}
                    else:
                        u = {
                            k: max(0, _nonneg_int(total_u.get(k)) - _nonneg_int(prev_total.get(k)))
                            for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens", "reasoning_output_tokens")
                        }
                    problems = problems or log_format.token_problems(
                        u if u is last_u else total_u,
                        ("input_tokens", "output_tokens", *(("cached_input_tokens",) if version else ())),
                        ("cached_input_tokens",) * (not version) + ("cache_write_input_tokens", "reasoning_output_tokens"))
                    if u is last_u or not problems:
                        prev_total = total_u
                    if problems:
                        u = {}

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
                            is_sidechain=is_sub,
                            parent_session_id=parent_id,
                        )
                        grouped[key] = rec
                        turns_by_key[key] = []
                    if epoch_sec > 0 and (rec.epoch_sec == 0 or epoch_sec > rec.epoch_sec):
                        rec.epoch_sec = epoch_sec
                        rec.timestamp = iso_ts
                    rec.note_request(epoch_sec, iso_ts)
                    rec.request_count += 1
                    for name, problem in problems:
                        log_format.note(rec.format_issues, version, name, problem)
                    if astra:
                        tier = _astra_tier(turn_context, payload, info, u)
                        counts, request = _astra_counts(u, tier)
                        inp, cached, cwrite, outp, reas = counts
                        if identifiable and u is last_u and request is not None:
                            rec.buckets.astra_requests.append(request)
                    else:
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
                    trace.append(pending_order)
                    pending_order.clear()
                    pending_cids.clear()
                    for entry in rf_pending:
                        entry[2] = key
                    rf_pending.clear()
                    last_key = key
                    anchor_keys[ev_slot] = key
                    ev_slot += 1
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
        if rec.model == ASTRA63:
            rec.bind_astra_pricing()
        rec.forensics = _build_forensics(
            turns_by_key[key],
            rec,
            tool_errors=tool_errors,
            tool_successes=tool_successes,
            observed_results=observed_results,
            turn_calls=[_turn_calls(ids, call_id_to_label, paired_outcomes, codex_cmd_fp, codex_res_fp)
                        for ids in cids_by_key.get(key, [])],
        )
        trace.attach(rec.forensics)
    for call_id, cand, cand_key in rf_cands:
        rec = grouped.get(cand_key or last_key)  # type: ignore[arg-type]
        if rec is not None and call_ok.get(call_id):
            _add_result_candidate(rec, cand)
    out_recs = list(grouped.values())
    if out_recs and transcript_oids:
        out_recs[-1].transcript_oids = transcript_oids
    for k, v in diag.items():
        sink.diag[k] += v
    if diag_out is not None:
        diag_out.update(diag)
    _attach_evidence(sink, {slot: grouped[k] for slot, k in anchor_keys.items() if k in grouped},
                     grouped.get(last_key) if last_key is not None else (out_recs[-1] if out_recs else None))
    for rec in out_recs:
        rec.session_start_epoch = life_lo
        rec.session_end_epoch = life_hi
        rec.tool_path_counts = dict(tool_paths)
    day, iso_ts, epoch_sec = _to_seoul_time(session_ts)
    return log_format.finish(out_recs, unread, session_id=session_id, provider="codex", model=current_model, day=day,
                             timestamp=iso_ts, epoch_sec=epoch_sec, cwd=cwd)


def parse_gemini_cli_chat(path: Path) -> list[SessionRecord]:
    """Parse one Gemini CLI chat JSON file."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(d, dict):
        return []
    if d and "messages" not in d:
        return _store_not_read("gemini_cli", log_format.LOG_FILE, log_format.NOTHING_KNOWN, path.stem)
    session_id = d.get("sessionId") or path.stem
    grouped: dict[tuple[str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    paired_outcomes: dict[str, tuple[str, str]] = {}
    gem_id_to_label: dict[str, str] = {}
    trace = TurnTrace()
    gem_cmd_fp: dict[str, Optional[str]] = {}
    gem_res_fp: dict[str, Optional[str]] = {}
    ids_by_key: dict[tuple[str, str], list[list[str]]] = {}
    observed_results = 0
    transcript_oids: list[str] = []
    unread: dict[str, int] = {}
    # One answer without counts is normal; a chat in which no answer has them is a changed format.
    has_tokens = any(isinstance(m, dict) and isinstance(m.get("tokens"), dict) for m in d.get("messages", []))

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
        if m.get("type") not in ("gemini", "user", "info", "error", "warning") and "tokens" not in m:
            if log_format.has_token_counts({k: v for k, v in m.items() if k not in ("content", "toolCalls")}):
                log_format.note(unread, None, m.get("type"), log_format.UNKNOWN_TYPE)
        if mod and not isinstance(tok, dict) and not has_tokens:
            tok = {}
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
        rec.note_request(epoch_sec, iso_ts)
        rec.request_count += 1
        for name, problem in (log_format.token_problems(tok, ("input", "output", "cached"), ("tool", "thoughts"))
                              if has_tokens else [("tokens", log_format.MISSING)]):
            log_format.note(rec.format_issues, None, name, problem)
        inp, cached, outp, tool, thoughts = (_nonneg_int(tok.get(k))
                                             for k in ("input", "cached", "output", "tool", "thoughts"))
        u_in = max(0, inp - cached)
        gen_out = outp + tool + thoughts
        rec.buckets.uncached_input += u_in
        rec.buckets.cached_read += cached
        rec.buckets.visible_output += outp + tool
        rec.buckets.reasoning_output += thoughts
        t_labels: list[str] = []
        t_ids: list[str] = []
        order = []
        for tc_idx, tc in enumerate(m.get("toolCalls") or []):
            if isinstance(tc, dict):
                lbl = _safe_tool_label(tc.get("name"), tc.get("args"))
                order.append(_trace_call(lbl, tc.get("args")))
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
        trace.append(order)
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
        if rec.model == ASTRA63:
            rec.bind_astra_pricing()
        rec.forensics = _build_forensics(
            turns_by_key[key],
            rec,
            tool_errors=tool_errors,
            tool_successes=tool_successes,
            observed_results=observed_results,
            turn_calls=[_turn_calls(ids, gem_id_to_label, paired_outcomes, gem_cmd_fp, gem_res_fp)
                        for ids in ids_by_key.get(key, [])],
        )
        trace.attach(rec.forensics)
    out_recs = list(grouped.values())
    if out_recs and transcript_oids:
        out_recs[-1].transcript_oids = transcript_oids
    day, iso_ts, epoch_sec = _to_seoul_time(d.get("startTime"))
    return log_format.finish(out_recs, unread, session_id=session_id, provider="gemini_cli", model="gemini-unknown",
                             day=day, timestamp=iso_ts, epoch_sec=epoch_sec)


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


def _antigravity_summary_rows(conn: sqlite3.Connection) -> tuple[list[tuple], list[tuple]]:
    rows = conn.execute(
        "SELECT conversation_id, workspace_uris, parent_conversation_id, nesting_depth, step_count, "
        "agent_name FROM conversation_summaries"
    ).fetchall()
    try:
        parent_rows = conn.execute("SELECT conversation_id, parent_id FROM conversation_parents").fetchall()
    except sqlite3.Error:
        parent_rows = []
    return rows, parent_rows


def load_antigravity_summaries(db_path: Optional[Path]) -> dict[str, dict[str, Any]]:
    """Load Antigravity workspace_uris and parent-subagent hierarchy read-only (from a private snapshot copy)."""
    if not db_path or not db_path.exists():
        return {}
    try:
        with _sqlite_snapshot(db_path) as conn:
            rows, parent_rows = _antigravity_summary_rows(conn)
    except (sqlite3.Error, OSError):
        return {}
    return _antigravity_meta_from_rows(rows, parent_rows)


def _antigravity_meta_from_rows(rows: list[tuple], parent_rows: list[tuple]) -> dict[str, dict[str, Any]]:
    """Summary rows -> {conversation id: meta}. Values are untrusted: a non-text id, parent or workspace list is
    ignored, and a non-numeric depth or step count reads as 0."""
    home_key = path_key(str(Path.home()))  # Windows: a decoded `C:/<profile>` must equal `C:\<profile>`

    def _is_home(p: Optional[str]) -> bool:
        return bool(p) and path_key(p) == home_key

    def _text(v: Any) -> str:
        return v if isinstance(v, str) else ""
    raw_meta: dict[str, dict[str, Any]] = {}
    for row in rows:
        if len(row) != 6 or not _text(row[0]):
            continue
        cid, ws_raw, parent_id, depth, steps, agent_name = row
        ws_paths: list[str] = []
        if isinstance(ws_raw, str) and ws_raw:
            try:
                ws_arr = json.loads(ws_raw)
            except ValueError:
                ws_arr = None
            if isinstance(ws_arr, list):
                for item in ws_arr:
                    dec = _decode_file_uri(item) if isinstance(item, str) else None
                    if dec:
                        ws_paths.append(dec)
        non_home = [p for p in ws_paths if not _is_home(p)]
        picked_cwd = non_home[0] if non_home else (ws_paths[0] if ws_paths else None)
        raw_meta[cid] = {
            "cwd": picked_cwd,
            "parent_id": _text(parent_id),
            "nesting_depth": _nonneg_int(depth),
            "step_count": _nonneg_int(steps),
            "agent_name": _text(agent_name),
        }
    for prow in parent_rows:
        if len(prow) != 2 or not _text(prow[0]):
            continue
        cid_s, pid_s = prow[0], _text(prow[1])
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


def _nonneg_int(v: Any) -> int:
    """A token count from untrusted JSON: a non-negative int, else 0 (bool, NaN, inf, text and junk count 0)."""
    if isinstance(v, bool):
        return 0
    try:
        return max(0, int(v))
    except (TypeError, ValueError, OverflowError):
        return 0


def _hashable(v: Any) -> Any:
    """`v` when it is a JSON scalar, else a stable text form (a list or dict must not break a set key)."""
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    return json.dumps(v, sort_keys=True, default=str)


def parse_antigravity_transcript(
    path: Path,
    conv_meta: Optional[dict[str, dict[str, Any]]] = None,
    *,
    single_file: bool = False,
    opener: Optional[Callable[[], Any]] = None,
    models_db: Optional[Callable[[], contextlib.AbstractContextManager[sqlite3.Connection]]] = None,
) -> list[SessionRecord]:
    """Parse Antigravity exact token steps when exposed, else separated ESTIMATED_TRANSCRIPT.

    `single_file=True` reads `transcript.jsonl` only: the `transcript_full.jsonl` twin is never opened, neither
    for commit OIDs nor for the byte estimate. `opener` (a no-argument callable returning a text file) replaces
    `path.open` for every read, so a caller can enforce where the bytes come from; `models_db` does the same for
    the conversation database that names a request's model (see `agy_models`)."""
    conv_id = path.parent.parent.parent.name

    def _open_text():
        if opener is not None:
            return opener()
        return path.open("r", encoding="utf-8", errors="replace")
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
    trace = TurnTrace()
    models: Optional[SessionModels] = None
    paired_outcomes: dict[str, tuple[str, str]] = {}
    observed_results = 0
    transcript_oids: list[str] = []
    # Generic tool results have no model. Bind to the preceding token step in
    # the same day, and use the step index to reconcile the full transcript.
    step_keys: dict[int, tuple[str, str]] = {}
    active_key: Optional[tuple[str, str]] = None
    unread: dict[str, int] = {}  # record types with token counts that are not read
    oids_by_day: dict[str, list[str]] = {}

    def capture_oids(line: str, step: dict, key: Optional[tuple[str, str]]) -> None:
        if "] " not in line:
            return
        for oid in extract_commit_oids_from_text(line):
            if oid in transcript_oids:
                continue
            transcript_oids.append(oid)
            day = _to_seoul_time(step.get("created_at"))[0]
            oids_by_day.setdefault(day, []).append(oid)
            if key and day == key[1] and key in grouped:
                grouped[key].transcript_oids.append(oid)

    try:
        with _open_text() as f:
            for line in f:
                turns += 1
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                if first_ts is None:
                    first_ts = d.get("created_at")
                counts = "oken" in line and {k: v for k, v in d.items() if k not in ("content", "thinking", "tool_calls")}
                if counts and not any("_tokens" in k for k in d) and log_format.has_token_counts(counts):
                    log_format.note(unread, None, d.get("type"), log_format.UNKNOWN_TYPE)
                if any("_tokens" in k for k in d):
                    in_t = _nonneg_int(d.get("input_tokens"))
                    cr_t = _nonneg_int(d.get("cache_read_tokens"))
                    out_t = _nonneg_int(d.get("output_tokens"))
                    step_sig = (_hashable(d.get("step_index")), _hashable(d.get("created_at")), in_t, cr_t, out_t)
                    if step_sig in seen_tok_steps:
                        continue
                    seen_tok_steps.add(step_sig)
                    raw_mod = d.get("model")
                    mod = raw_mod if isinstance(raw_mod, str) and raw_mod else "antigravity-ide"
                    if is_placeholder_model(mod):
                        mod = "antigravity-ide"
                    basis = None
                    if not names_public_model(mod):
                        if models is None:
                            db = path.parents[4] / "conversations" / (conv_id + ".db")
                            try:
                                models = SessionModels(models_db or (lambda: _sqlite_snapshot(db)))
                            except ConfinementError:
                                models = SessionModels(None)
                        found, basis = models.resolve(d.get("step_index"), in_t, cr_t, out_t)
                        mod = found or mod
                    day, iso_ts, epoch_sec = _to_seoul_time(d.get("created_at") or first_ts)
                    key = (mod, day)
                    active_key = key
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
                    rec.note_request(epoch_sec, iso_ts)
                    rec.request_count += 1
                    for name, problem in log_format.token_problems(
                            d, ("input_tokens", "output_tokens", "cache_read_tokens")):
                        log_format.note(rec.format_issues, None, name, problem)
                    if basis:
                        rec.model_basis[basis] = rec.model_basis.get(basis, 0) + 1
                    rec.buckets.uncached_input += in_t
                    rec.buckets.cached_read += cr_t
                    rec.buckets.visible_output += out_t
                    t_labels: list[str] = []
                    t_calls: list[tuple[str, str, Optional[str], str]] = []
                    order = []
                    tcs = d.get("tool_calls")
                    for tc in tcs if isinstance(tcs, list) else []:
                        if isinstance(tc, dict):
                            tc_args = tc.get("args") or tc.get("arguments")
                            lbl = _safe_tool_label(tc.get("name") or tc.get("tool_name"), tc_args)
                            order.append(_trace_call(lbl, tc_args))
                            if lbl:
                                t_labels.append(lbl)
                                # no paired results in this transcript: arguments only, outcome unknown
                                t_calls.append((lbl, _fingerprint(tc_args) or "", None, "unknown"))
                    trace.append(order)
                    turns_by_key[key].append((rec.request_count, in_t, cr_t, out_t, t_labels))
                    calls_by_key.setdefault(key, []).append(t_calls)
                if active_key and isinstance(d.get("step_index"), int):
                    step_keys[d["step_index"]] = active_key
                capture_oids(line, d, active_key)
    except OSError:
        return []

    if turns == 0:
        return []
    if not grouped:
        with contextlib.suppress(OSError), _open_text() as f:
            if log_format.nothing_known("antigravity", f):
                log_format.note(unread, None, log_format.LOG_FILE, log_format.NOTHING_KNOWN)

    full_path = path.with_name("transcript_full.jsonl")
    if not single_file and full_path.exists() and full_path != path:
        try:
            with full_path.open("r", encoding="utf-8", errors="replace") as ff:
                for line in ff:
                    if "] " in line:
                        try:
                            step = json.loads(line)
                        except ValueError:
                            continue
                        if not isinstance(step, dict):
                            continue
                        index = step.get("step_index")
                        capture_oids(line, step, step_keys.get(index) if isinstance(index, int) else None)
        except OSError:
            pass

    if grouped:
        for key, rec in grouped.items():
            rec.forensics = _build_forensics(turns_by_key[key], rec, turn_calls=calls_by_key.get(key, []))
            trace.attach(rec.forensics)
        return log_format.finish(list(grouped.values()), unread)

    # Legacy unexposed conversation: measure UTF-8 byte volume into separated ESTIMATED_TRANSCRIPT
    use_full = not single_file and full_path.exists()
    in_bytes = 0
    out_bytes = 0
    # A token-less transcript used to be stamped as ONE record at its first line's time, so a conversation
    # spanning several days landed wholly on its first day. Bytes are grouped by each step's own created_at
    # day, with the latest step time per day: the same (day, latest step) anchor the token parsers use.
    per_day: dict[str, list[Any]] = {}  # day -> [in_bytes, out_bytes, latest_epoch, iso_ts, lines]
    cur_ts = first_ts
    try:
        with (full_path.open("r", encoding="utf-8", errors="replace") if use_full else _open_text()) as vf:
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
            for rec in day_recs:
                rec.transcript_oids = oids_by_day.get(rec.day, [])
            return log_format.finish(day_recs, unread)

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

    return log_format.finish([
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
    ], unread)


def _agy_copy_fingerprint(recs: list[SessionRecord]) -> tuple:
    """What two copies of one conversation must share to be the same history (metadata and OIDs excluded)."""
    if any(r.model_basis for r in recs):  # one copy may have found model names that the other could not look up
        days: dict[str, list[int]] = {}
        for r in recs:
            row = days.setdefault(r.day, [0] * 5)
            for i, n in enumerate((r.buckets.uncached_input, r.buckets.cache_write, r.buckets.cached_read,
                                   r.buckets.generated_output, r.request_count)):
                row[i] += n
        return tuple(sorted((d, *row) for d, row in days.items()))
    return tuple(sorted(
        (r.model, r.day, r.status, r.bucket_fidelity, r.buckets.uncached_input, r.buckets.cache_write,
         r.buckets.cached_read, r.buckets.visible_output, r.buckets.reasoning_output, r.request_count,
         r.estimated_input_tokens, r.estimated_output_tokens)
        for r in recs))


def _agy_copy_weight(recs: list[SessionRecord]) -> tuple[int, int, int]:
    return (sum(r.buckets.total_measured_tokens for r in recs if r.status == "MEASURED"),
            sum(r.estimated_input_tokens + r.estimated_output_tokens for r in recs),
            sum(r.request_count for r in recs))


def _reconcile_antigravity_copies(groups: list[dict[str, Any]], stats: dict[str, Any]) -> list[SessionRecord]:
    """One history per Antigravity conversation id across the IDE, CLI and per-agent stores, live or archived.

    Groups are per source file, in store order (IDE, CLI, per-agent; live before archived). A conversation with
    one copy passes through unchanged, all its model/day segments together. With several copies: a measured copy
    beats any token-less one; identical copies collapse to the first; differing measured histories are a
    conflict: the copy with the most measured tokens is kept (first on a tie) and the id is flagged in
    `antigravity_copy_conflicts` / `_ids`, never summed. Different ids are never merged, whatever their parent
    links say."""
    by_conv: dict[str, list[int]] = {}
    for i, g in enumerate(groups):
        if g["records"]:
            by_conv.setdefault(g["records"][0].session_id, []).append(i)
    drop: set[int] = set()
    for conv, idxs in by_conv.items():
        if len(idxs) < 2:
            continue
        measured = [i for i in idxs if any(r.status == "MEASURED" for r in groups[i]["records"])]
        cands = measured or idxs
        stats["antigravity_copies_tokenless_superseded"] += len(idxs) - len(cands)
        drop.update(i for i in idxs if i not in cands)
        fps = {_agy_copy_fingerprint(groups[i]["records"]) for i in cands}
        if len(fps) == 1:
            keep = min(cands, key=lambda i: sum(n for r in groups[i]["records"] for k, n in r.model_basis.items()
                                                if k != FROM_DATABASE))  # the first of the best-named copies
            stats["antigravity_copies_identical_collapsed"] += len(cands) - 1
        else:
            keep = max(cands, key=lambda i: (_agy_copy_weight(groups[i]["records"]), -i))
            stats["antigravity_copy_conflicts"] += 1
            if len(stats["antigravity_copy_conflict_ids"]) < 50:
                stats["antigravity_copy_conflict_ids"].append(conv)
        drop.update(i for i in cands if i != keep)
    return [r for i, g in enumerate(groups) if i not in drop for r in g["records"]]


LogGroup = tuple[str, list[SessionRecord]]  # (path of the log file, its records)


def _log_extent(recs: list[SessionRecord]) -> tuple[float, float, int, int]:
    """(first request, or 0 when an old cache did not keep it; last request; requests; tokens) of one log."""
    first = [r.first_request_epoch for r in recs]
    return (min(first) if all(first) else 0.0, max(r.epoch_sec for r in recs), sum(r.request_count for r in recs),
            sum(r.buckets.total_measured_tokens for r in recs))


def _same_log(a_path: str, a: list[SessionRecord], b_path: str, b: list[SessionRecord]) -> bool:
    """Two files of one session: one log under two paths, or two logs (a sub-agent's, a resumed session's)?"""
    if a[0].is_sidechain != b[0].is_sidechain:
        return False
    if _rollout_stem(Path(a_path)) == _rollout_stem(Path(b_path)):
        return True
    (a0, a1, an, at), (b0, b1, bn, bt) = _log_extent(a), _log_extent(b)
    if a[0].is_sidechain:  # sub-agents of one session can start in the same instant
        return (a1, an, at) == (b1, bn, bt)
    return (a0 > 0 and a0 == b0) or (a1 > 0 and a1 == b1) or (a1, an, at) == (b1, bn, bt)


def _merge_archives(live: list[LogGroup], archived: list[LogGroup]) -> tuple[list[LogGroup], list[LogGroup]]:
    """Count a moved or decompressed log once. An archived log that is live under another path, or archived twice,
    gives way to the copy that holds more of it; if neither holds all of it, each (model, day) comes from the copy
    with more. Logs that share no time are parts of one session, and both count. The cache keeps every row."""
    if not archived:
        return live, []
    logs: dict[tuple[str, str], list[list[Any]]] = {}  # session -> [path, records, index in `live` or None]
    for i, (path, recs) in enumerate(live):
        if recs:
            logs.setdefault((recs[0].provider, recs[0].session_id), []).append([path, recs, i])
    live = list(live)
    for path, recs in sorted((g for g in archived if g[1]), key=lambda g: (_log_extent(g[1])[2:], g[0]), reverse=True):
        others = logs.setdefault((recs[0].provider, recs[0].session_id), [])
        for other in others:
            if not recs or not other[1] or not _same_log(path, recs, other[0], other[1]):
                continue
            (a0, a1, an, at), (b0, b1, bn, bt) = _log_extent(recs), _log_extent(other[1])
            if a1 < b0 or 0 < b1 < a0:
                continue
            # An old version may have counted the same requests differently (a0 is 0): then the other copy wins.
            more = an > bn or (an == bn and at > bt and a0 > 0)
            if not more and b0 <= (a0 or b0) and b1 >= a1:
                recs = []
            elif more and a0 <= b0 and a1 >= b1:
                other[1] = []
            else:
                mine, theirs = {}, {}
                for side, rows in ((mine, recs), (theirs, other[1])):
                    for r in rows:  # two archived days can be one day in another time zone
                        side.setdefault((r.model, r.day, r.speed_tier), []).append(r)
                lost = {k for k in mine.keys() & theirs.keys()
                        if _log_extent(mine[k])[2:] <= _log_extent(theirs[k])[2:]}
                recs = [r for k, rows in mine.items() if k not in lost for r in rows]
                other[1] = [r for k, rows in theirs.items() if k in lost or k not in mine for r in rows]
            if other[2] is not None:
                live[other[2]] = (other[0], other[1])
        if recs:
            others.append([path, recs, None])
    return live, sorted(((p, recs) for found in logs.values() for p, recs, i in found if i is None and recs),
                        key=lambda g: g[0])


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


_COPY_PREFIX = "tokenblame-sqlite-"  # of the temporary folders with a copy of an agent's database


def _remove_left_copies(older_than_sec: float = 3600.0) -> None:
    """Delete the copies that a build left behind because it was ended from outside: only folders of this user with our
    own prefix, and none that a build of the last hour may still use."""
    for folder in Path(tempfile.gettempdir()).glob(_COPY_PREFIX + "*"):
        with contextlib.suppress(OSError):
            st = os.lstat(folder)
            mine = not hasattr(os, "getuid") or st.st_uid == os.getuid()
            if stat.S_ISDIR(st.st_mode) and mine and st.st_mtime < time.time() - older_than_sec:
                shutil.rmtree(folder, ignore_errors=True)


def _copy_private(src: Path, dst: Path) -> None:
    if not stat.S_ISREG(os.stat(src).st_mode):  # a pipe may never end
        raise OSError(f"not a regular file: {src}")
    with open(src, "rb") as f, open_private_copy(dst) as out:
        shutil.copyfileobj(f, out)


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
    tmp = Path(tempfile.mkdtemp(prefix=_COPY_PREFIX))
    try:
        dst = tmp / src.name
        for _ in range(_SNAPSHOT_ATTEMPTS):
            for old in tmp.iterdir():
                old.unlink()
            before = _sqlite_source_state(src)
            _copy_private(src, dst)
            for suf in _SQLITE_SIDE_FILES:
                sp = src.with_name(src.name + suf)
                if sp.exists():
                    try:
                        _copy_private(sp, dst.with_name(dst.name + suf))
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


# --- Confined reads for the opt-in per-agent Antigravity sessions root (`TOKENBLAME_AGY_SESSIONS_ROOT`) ---------
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
AGY_SESSIONS_LOGS = (".system_generated", "logs")
AGY_SESSIONS_TRANSCRIPT = "transcript.jsonl"
AGY_SESSIONS_DB = "conversation_summaries.db"


class ConfinementError(Exception):
    """A source beneath the bound root is a link, a special file, or otherwise cannot be shown to stay inside it.
    Deliberately not an OSError, so no parser treats it as an ordinary read failure and caches an empty result."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def confined_reads_supported() -> bool:
    """fd-relative, no-follow opens: without them containment cannot be enforced, and the root is refused."""
    return (bool(_O_NOFOLLOW and _O_DIRECTORY) and os.open in os.supports_dir_fd
            and os.stat in os.supports_dir_fd and os.scandir in os.supports_fd)


class ConfinedRoot:
    """One directory, bound once by file descriptor. Everything beneath it is reached one component at a time
    with `openat(..., O_NOFOLLOW)` from that descriptor, so a symlink, a special file, `..` or a component swapped
    after discovery can never lead a read outside it: the check holds through the actual read. Only regular files
    are opened, with O_NONBLOCK so a FIFO cannot stall the build. Use as a context manager (closes the fd)."""

    def __init__(self, root: Path):
        if not confined_reads_supported():
            raise ConfinementError("unsupported_platform")
        root = Path(root)
        if not root.is_absolute():
            raise ConfinementError("root_not_absolute")
        try:
            st = os.lstat(root)
        except FileNotFoundError:
            raise ConfinementError("root_missing") from None
        except OSError:
            raise ConfinementError("root_unreadable") from None
        if stat.S_ISLNK(st.st_mode):
            raise ConfinementError("root_is_link")
        if not stat.S_ISDIR(st.st_mode):
            raise ConfinementError("root_not_directory")
        real = os.path.realpath(root)  # ancestors may be links (macOS /var, /tmp); the root itself is not
        try:
            self.fd = os.open(real, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC)
        except OSError:
            raise ConfinementError("root_unreadable") from None
        fst = os.fstat(self.fd)
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):  # swapped between the check and the open
            os.close(self.fd)
            raise ConfinementError("root_changed")
        self.path = Path(real)

    def __enter__(self) -> "ConfinedRoot":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    @staticmethod
    def _name_ok(name: str) -> bool:
        return bool(name) and name not in (".", "..") and "/" not in name and "\0" not in name and (
            os.sep not in name) and (not os.altsep or os.altsep not in name)

    def _kind(self, dir_fd: int, name: str) -> str:
        """'dir', 'file', 'missing', or a refusal reason ('link', 'not_regular')."""
        if not self._name_ok(name):
            return "bad_name"
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unreadable"
        if stat.S_ISLNK(st.st_mode):
            return "link"
        if stat.S_ISDIR(st.st_mode):
            return "dir"
        if stat.S_ISREG(st.st_mode):
            return "file"
        return "not_regular"

    def _open_dir(self, dir_fd: int, name: str) -> int:
        if not self._name_ok(name):
            raise ConfinementError("bad_name")
        try:
            fd = os.open(name, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC, dir_fd=dir_fd)
        except OSError as exc:
            reason = "link_or_not_directory" if exc.errno in (errno.ELOOP, errno.ENOTDIR) else "unreadable"
            raise ConfinementError(reason) from None
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            os.close(fd)
            raise ConfinementError("link_or_not_directory")
        return fd

    def _walk(self, parts: tuple[str, ...]) -> int:
        """fd of root/parts[0]/... (caller closes); every hop is a no-follow directory open."""
        fd = os.dup(self.fd)
        try:
            for name in parts:
                nxt = self._open_dir(fd, name)
                os.close(fd)
                fd = nxt
        except BaseException:
            os.close(fd)
            raise
        return fd

    def open_regular(self, parts: tuple[str, ...]) -> tuple[int, os.stat_result]:
        """(fd, fstat) of the regular file root/parts; a link, FIFO, device or socket is refused."""
        dfd = self._walk(parts[:-1])
        try:
            if not self._name_ok(parts[-1]):
                raise ConfinementError("bad_name")
            try:
                fd = os.open(parts[-1], os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=dfd)
            except FileNotFoundError:
                raise
            except OSError:
                raise ConfinementError("link") from None
        finally:
            os.close(dfd)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ConfinementError("not_regular")
        return fd, st

    def open_text(self, parts: tuple[str, ...]):
        try:
            fd, _st = self.open_regular(parts)
        except FileNotFoundError:
            raise ConfinementError("vanished") from None
        return os.fdopen(fd, "r", encoding="utf-8", errors="replace")

    def path_of(self, parts: tuple[str, ...]) -> Path:
        return self.path.joinpath(*parts)

    def transcripts(self, refused: Counter) -> list[tuple[str, str, os.stat_result]]:
        """(session dir, conversation, lstat) of every `<sid>/brain/<conv>/.system_generated/logs/transcript.jsonl`
        that is a regular file reached only through real directories. Links and special files are counted in
        `refused` and skipped; plain files where a directory belongs are not sessions and are ignored."""
        found: list[tuple[str, str, os.stat_result]] = []
        try:
            with os.scandir(self.fd) as it:
                sids = sorted(e.name for e in it)
        except OSError:
            refused["unreadable"] += 1
            return found
        for sid in sids:
            k = self._kind(self.fd, sid)
            if k in ("file", "missing"):
                continue
            if k != "dir":
                refused[k] += 1
                continue
            try:
                sid_fd = self._open_dir(self.fd, sid)
            except ConfinementError as exc:
                refused[exc.reason] += 1
                continue
            try:
                kb = self._kind(sid_fd, "brain")
                if kb in ("missing", "file"):
                    continue
                if kb != "dir":
                    refused[kb] += 1
                    continue
                brain_fd = self._open_dir(sid_fd, "brain")
                try:
                    try:
                        with os.scandir(brain_fd) as it:
                            convs = sorted(e.name for e in it)
                    except OSError:
                        refused["unreadable"] += 1
                        convs = []
                    for conv in convs:
                        st = self._transcript_stat(brain_fd, conv, refused)
                        if st is not None:
                            found.append((sid, conv, st))
                finally:
                    os.close(brain_fd)
            except ConfinementError as exc:
                refused[exc.reason] += 1
            finally:
                os.close(sid_fd)
        return found

    def _transcript_stat(self, brain_fd: int, conv: str, refused: Counter) -> Optional[os.stat_result]:
        fd = os.dup(brain_fd)
        try:
            for name in (conv, *AGY_SESSIONS_LOGS):
                k = self._kind(fd, name)
                if k in ("missing", "file") and name == conv:
                    return None
                if k == "missing":
                    return None
                if k != "dir":
                    refused[k] += 1
                    return None
                nxt = self._open_dir(fd, name)
                os.close(fd)
                fd = nxt
            k = self._kind(fd, AGY_SESSIONS_TRANSCRIPT)
            if k == "missing":
                return None
            if k != "file":
                refused[k] += 1
                return None
            return os.stat(AGY_SESSIONS_TRANSCRIPT, dir_fd=fd, follow_symlinks=False)
        except ConfinementError as exc:
            refused[exc.reason] += 1
            return None
        finally:
            os.close(fd)

    def summaries(self, sid: str, refused: Counter) -> dict[str, dict[str, Any]]:
        """Meta from `<sid>/conversation_summaries.db`, {} when absent. The DB and its `-wal` / `-journal` (part of
        the database's committed content; `-shm` is never read) are copied from no-follow fds into a private temp
        dir and only the copy is opened (`PRAGMA query_only`). A linked or special DB or companion refuses the
        metadata (counted as `db_refused`); the transcripts are still counted."""
        try:
            with self.database((sid, AGY_SESSIONS_DB)) as conn:
                rows, parent_rows = _antigravity_summary_rows(conn)
        except FileNotFoundError:
            return {}
        except ConfinementError as exc:
            refused["db_unstable" if exc.reason == "db_unstable" else "db_refused"] += 1
            return {}
        except (sqlite3.Error, OSError):
            refused["db_unreadable"] += 1
            return {}
        return _antigravity_meta_from_rows(rows, parent_rows)

    @contextlib.contextmanager
    def database(self, parts: tuple[str, ...]) -> Iterator[sqlite3.Connection]:
        """The SQLite database root/parts as a private copy made from no-follow fds (see `summaries`)."""
        dir_fd = self._walk(parts[:-1])
        tmp = Path(tempfile.mkdtemp(prefix=_COPY_PREFIX))
        try:
            names = [parts[-1]] + [parts[-1] + suf for suf in _SQLITE_SIDE_FILES]
            kinds = [self._kind(dir_fd, n) for n in names]
            if kinds[0] == "missing":
                raise FileNotFoundError(parts[-1])
            if kinds[0] != "file" or any(k not in ("file", "missing") for k in kinds[1:]):
                raise ConfinementError("db_refused")
            for _ in range(_SNAPSHOT_ATTEMPTS):
                before = self._db_state(dir_fd, names)
                for old in tmp.iterdir():
                    old.unlink()
                for n in names:
                    self._copy_regular(dir_fd, n, tmp / n)
                if self._db_state(dir_fd, names) == before:
                    break
            else:
                raise ConfinementError("db_unstable")
            conn = sqlite3.connect(sqlite_uri(tmp / parts[-1]), uri=True)
            try:
                conn.execute("PRAGMA query_only = ON")
                yield conn
            finally:
                conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            os.close(dir_fd)

    def _db_state(self, sid_fd: int, names: list[str]) -> tuple[Any, ...]:
        """Like `_sqlite_source_state`, through no-follow opens: DB mtime/size and each companion's header."""
        out: list[Any] = []
        for i, n in enumerate(names):
            try:
                fd = os.open(n, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=sid_fd)
            except FileNotFoundError:
                out.append(None)
                continue
            except OSError:
                raise ConfinementError("db_refused") from None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ConfinementError("db_refused")
                out.append((st.st_mtime_ns, st.st_size) if i == 0 else os.pread(fd, 32, 0))
            finally:
                os.close(fd)
        return tuple(out)

    def _copy_regular(self, dir_fd: int, name: str, dst: Path) -> None:
        try:
            fd = os.open(name, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_CLOEXEC, dir_fd=dir_fd)
        except FileNotFoundError:
            return  # an optional companion that is not there (or was checkpointed away)
        except OSError:
            raise ConfinementError("db_refused") from None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ConfinementError("db_refused")
            with os.fdopen(os.dup(fd), "rb") as src, open_private_copy(dst) as out:
                shutil.copyfileobj(src, out)
        finally:
            os.close(fd)


@contextlib.contextmanager
def open_private_copy(dst: Path):
    """A new 0600 file in a private temp dir (never an existing path)."""
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as f:
        yield f


def _unknown_log(agent: str, path: Path) -> bool:
    try:
        return log_format.nothing_known(agent, iter_jsonl_lines(path))
    except (OSError, ZstUnavailable, ValueError):
        return False  # said elsewhere


def _store_not_read(provider: str, field: str, problem: str, session_id: Optional[str] = None) -> list[SessionRecord]:
    issues: dict[str, int] = {}
    log_format.note(issues, None, field, problem)
    return log_format.finish([], issues, session_id=session_id or f"{provider}-db", provider=provider,
                             model=f"{provider}-unknown", day="unknown", timestamp="")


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
    versions: dict[str, Any] = {}
    unread: dict[str, tuple[dict[str, int], Any]] = {}  # session -> its unread record types, time of the first
    try:
        with _sqlite_snapshot(db_path) as conn:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not {"session_v2", "session_message", "session_part"} <= tables:
                return []
            ver = "version" if any(r[1] == "version" for r in conn.execute("PRAGMA table_info(session_v2)")) else "NULL"
            for sid, directory, parent, version in conn.execute(
                    f"SELECT id, directory, parent_id, {ver} FROM session_v2"):
                sessions[str(sid)] = (directory if isinstance(directory, str) else None, parent or None)
                versions[str(sid)] = version
            others = conn.execute("SELECT session_id, type, time_created, data FROM session_message "
                                  "WHERE type NOT IN ('assistant', 'user', 'system', 'synthetic') "
                                  "AND data LIKE '%oken%'").fetchall()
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
            known = conn.execute("SELECT count(*) = 0 OR sum(type IN ('assistant', 'user', 'system', 'synthetic')) > 0 "
                                 "FROM session_message").fetchone()[0]
            if not known:
                return _store_not_read("opencode", "database", log_format.NOTHING_KNOWN)
    except (sqlite3.Error, OSError):
        return []

    grouped: dict[tuple[str, str, str], SessionRecord] = {}
    turns_by_key: dict[tuple[str, str, str], list[tuple[int, int, int, int, list[str]]]] = {}
    outs_by_key: dict[tuple[str, str, str], list[list[tuple[str, str, Optional[str], str]]]] = {}
    traces: dict[str, TurnTrace] = {}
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
        sid = str(sid)
        times = d.get("time") if isinstance(d.get("time"), dict) else {}
        tok = d.get("tokens") if isinstance(d.get("tokens"), dict) else None
        if tok is None and (d.get("error") or not times.get("completed")):
            continue  # a failed or unfinished answer has no counts
        cache = tok.get("cache") if tok and isinstance(tok.get("cache"), dict) else {}
        if tok is None:
            tok, problems = {}, [("tokens", log_format.MISSING)]
        else:
            problems = log_format.token_problems(tok, ("input", "output"), ("reasoning",)) + (
                [(f"cache.{k}", p) for k, p in log_format.token_problems(cache, ("read", "write"))]
                if cache else [("cache", log_format.MISSING)])
        day, iso_ts, epoch_sec = _to_seoul_time(times.get("created") or t_created)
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
        rec.note_request(epoch_sec, iso_ts)
        rec.request_count += 1
        for name, problem in problems:
            log_format.note(rec.format_issues, versions.get(sid), name, problem)
        u_in, outp, reas = (_nonneg_int(tok.get(k)) for k in ("input", "output", "reasoning"))
        c_rd, c_wr = _nonneg_int(cache.get("read")), _nonneg_int(cache.get("write"))
        rec.buckets.uncached_input += u_in
        rec.buckets.cache_write += c_wr
        rec.buckets.cached_read += c_rd
        rec.buckets.visible_output += outp
        rec.buckets.reasoning_output += reas
        labels: list[str] = []
        t_calls: list[tuple[str, str, Optional[str], str]] = []
        order = []
        for name, status, inp, res_fp in parts.get(str(mid), []):
            tool_in = _opencode_tool_input(inp)
            lbl = _safe_tool_label(name, tool_in)
            order.append(_trace_call(lbl, tool_in))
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
        traces.setdefault(sid, TurnTrace()).append(order)
    for key, rec in grouped.items():
        s_err, s_ok = errors.get(key[0], Counter()), successes.get(key[0], Counter())
        rec.forensics = _build_forensics(turns_by_key[key], rec, tool_errors=s_err, tool_successes=s_ok,
                                         observed_results=sum(s_err.values()) + sum(s_ok.values()),
                                         turn_calls=outs_by_key[key])
        traces[key[0]].attach(rec.forensics)
    for sid, kind, t_created, raw in others:
        try:
            counts = log_format.has_token_counts(json.loads(raw))
        except (TypeError, ValueError):
            continue
        if counts:
            log_format.note(unread.setdefault(str(sid), ({}, t_created))[0], versions.get(str(sid)), kind,
                            log_format.UNKNOWN_TYPE)
    out_recs = log_format.finish(list(grouped.values()))
    for sid, (issues, t_created) in unread.items():
        own = [r for r in out_recs if r.session_id == sid]
        day, iso_ts, epoch_sec = _to_seoul_time(t_created)
        new = log_format.finish(own, issues, session_id=sid, provider="opencode", model="opencode-unknown", day=day,
                                timestamp=iso_ts, epoch_sec=epoch_sec, cwd=sessions.get(sid, (None, None))[0])
        out_recs += [] if own else new
    return out_recs


def _opencode_records(cache: IncrementalCache, db: Path) -> list[SessionRecord]:
    """`parse_opencode_db`, skipped while the store, its journal and its write-ahead log are the same files with the
    same sizes and times (a commit appends to the log or rewrites the store)."""
    def state() -> str:
        seen: list[Any] = [_cursor_revision()]
        for suf in ("", "-wal", "-journal"):
            try:
                st = os.stat(str(db) + suf)
                seen.append((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
            except OSError:
                seen.append(None)
        return json.dumps(seen)
    before = state()
    cached = cache.get_source(str(db), before)
    if cached is not None:
        return [_cache_dict_to_record(d) for d in cached]
    recs = parse_opencode_db(db)
    if recs and state() == before:  # an empty answer can also mean that the store could not be read
        cache.put_source(str(db), before, recs)
    return recs


def _codex_threads(conn: sqlite3.Connection) -> list[tuple]:
    have_cols = {r[1] for r in conn.execute("PRAGMA table_info(threads)")}
    src_col = "source" if "source" in have_cols else "NULL"
    return conn.execute("SELECT id, model, tokens_used, created_at, cwd, git_sha, git_branch, git_origin_url, "
                        f"{src_col} FROM threads").fetchall()


def _files_below(root: Path, suffix: str) -> list[Path]:
    """`root.rglob("*" + suffix)`: one directory walk, links to directories not followed."""
    out = []
    for top, dirs, files in os.walk(root):
        out += [Path(top, n) for n in (*files, *dirs) if os.path.normcase(n).endswith(suffix)]
    return out


def _codex_rollout_files(sessions_dir: Path, stats: dict[str, Any]) -> list[Path]:
    """Codex rollouts: `*.jsonl` plus `*.jsonl.zst` (most rollouts on disk are compressed). A stem present in
    both forms is read once, from the plain `.jsonl` (the one that may still be appended); `.zst` files are
    skipped, never cached as empty, when no zstd decoder is available."""
    plain = {_rollout_stem(p): p for p in _files_below(sessions_dir, ".jsonl")}
    zst = {_rollout_stem(p): p for p in _files_below(sessions_dir, ".jsonl.zst")}
    dup = set(plain) & set(zst)
    stats["codex_zst_files"] = len(zst)
    stats["codex_zst_shadowed_by_jsonl"] = len(dup)
    out = list(plain.values())
    if zst and _zstd_backend() is None:
        # not cached as empty: a later run with a reader parses them (the session falls back to SQLite)
        stats["codex_zst_skipped_no_backend"] = len(zst) - len(dup)
        stats["codex_zst_skipped"] = stats.get("codex_zst_skipped", 0) + len(zst) - len(dup)
    else:
        out += [p for s, p in zst.items() if s not in dup]
    return sorted(out)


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
    agy_sessions_root: Optional[Path] = None,
) -> tuple[list[SessionRecord], dict[str, Any]]:
    """Harvest local agent stores using retention-safe incremental archive.

    Antigravity has two stores: the IDE (`~/.gemini/antigravity/brain`) and the CLI
    (`~/.gemini/antigravity-cli/brain`). Both are read-only: files opened for reading, and each
    `conversation_summaries.db` read from a private snapshot copy opened with `PRAGMA query_only` (never in place).
    An opt-in third store (`TOKENBLAME_AGY_SESSIONS_ROOT`, an absolute directory of per-agent data dirs
    `<root>/<sid>/brain`, each with its own optional `conversation_summaries.db`) uses the same transcript schema;
    it is read only through a `ConfinedRoot` (no links, no special files, `transcript.jsonl` alone, never the
    `transcript_full.jsonl` twin). Copies of one conversation id across the three stores, live or archived, are
    reconciled to one history (`_reconcile_antigravity_copies`).
    OpenCode (`~/.local/share/opencode/opencode.db`) is read with a `file:...?mode=ro` URI on every build; it is
    never written or migrated."""
    _remove_left_copies()
    if use_default_roots:
        agy_sessions_root = agy_sessions_root or agy_sessions_root_setting()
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

    pairs = path_map()
    with contextlib.closing(IncrementalCache(cache_db)) as cache:
        records, stats = _harvest(cache, claude_root, codex_root, gemini_root, agy_root, agy_db, agy_cli_root,
                                  agy_cli_db, opencode_db, agy_sessions_root)
    if pairs:  # the cache keeps the paths of the logs, so a changed map needs no new read
        for r in records:
            r.cwd = map_path(r.cwd, pairs)
            paths: Counter = Counter()
            for p, n in r.tool_path_counts.items():
                paths[map_path(p, pairs)] += n
            r.tool_path_counts = dict(paths)
            r.commit_evidence = [replace(e, evidence_cwd=map_path(e.evidence_cwd, pairs)) for e in r.commit_evidence]
            r.result_candidates = [{**c, "path": map_path(c["path"], pairs)} for c in r.result_candidates]
            if outside_path_map(r.cwd):  # its repository is not here: a commit id it names must not link by itself
                r.transcript_oids, r.git_sha = [], None
    return records, stats


def _harvest(cache: IncrementalCache, claude_root: Optional[Path], codex_root: Optional[Path],
             gemini_root: Optional[Path], agy_root: Optional[Path], agy_db: Optional[Path],
             agy_cli_root: Optional[Path], agy_cli_db: Optional[Path], opencode_db: Optional[Path],
             agy_sessions_root: Optional[Path]) -> tuple[list[SessionRecord], dict[str, Any]]:
    records: list[SessionRecord] = []
    stats = {
        "cache_hits": 0,
        "cache_misses": 0,
        "codex_sqlite_only": 0,
        "codex_zst_parsed": 0,   # compressed rollouts (.jsonl.zst) parsed this run
        "codex_zst_skipped": 0,  # compressed rollouts left unread: no zstd reader available (fall back to SQLite)
        "codex_zst_errors": 0,   # compressed rollouts that failed to decompress
        "retained_purged_files": 0,
        "retained_purged_records": 0,
        "opencode_sessions": 0,
        "antigravity_sessions_refused": {},              # reason -> count (links, special files, bad root)
        "antigravity_copies_identical_collapsed": 0,     # same conversation, identical copy in another store
        "antigravity_copies_tokenless_superseded": 0,    # token-less copy dropped for a measured one
        "antigravity_copy_conflicts": 0,                 # same conversation, differing measured histories
        "antigravity_copy_conflict_ids": [],             # first 50 such conversation ids
        "old_caches_unread": cache.old_caches_unread,    # file names of older versions' caches
    }

    def _collect(root_kind: str, files: list[Path], parser_fn) -> list[SessionRecord]:
        groups: list[LogGroup] = []
        seen_paths: set[str] = set()
        for p in files:
            p_str = str(p)
            seen_paths.add(p_str)
            is_zst = p_str.endswith(".jsonl.zst")
            try:
                st: Optional[os.stat_result] = p.stat()  # before reading: an append during the read is not "fresh"
            except OSError:
                st = None
            cached = cache.get_if_fresh(p, st=st)
            if cached is not None:
                if is_zst:
                    seen_paths.add(p_str[: -len(".zst")])
                stats["cache_hits"] += 1
                groups.append((p_str, [_cache_dict_to_record(c) for c in cached]))
            else:
                stats["cache_misses"] += 1
                zdiag: dict[str, int] = {}
                cur: Optional[JsonlCursor] = None
                if root_kind in ("claude", "codex") and not is_zst and st is not None and st.st_size >= CURSOR_MIN_BYTES:
                    try:
                        cur = cache.cursor_for(p)
                        st = cur.st
                    except OSError:
                        cur = None  # unreadable: the parser's own handling decides
                try:
                    if cur is not None:
                        parsed = parser_fn(p, cursor=cur)
                    else:
                        parsed = parser_fn(p, diag_out=zdiag) if is_zst else parser_fn(p)
                except SourceChanged:
                    parsed, cur, st = parser_fn(p), None, None  # cut while reading: use it, remember nothing
                except ZstUnavailable:
                    stats["codex_zst_skipped"] += 1  # not cached: a later run with a reader parses it
                    continue
                except Exception:
                    if not is_zst:
                        raise
                    stats["codex_zst_errors"] += 1
                    continue
                if is_zst and zdiag.get("zst_corrupt"):
                    stats["codex_zst_errors"] += 1
                    if not parsed:
                        continue  # nothing recovered: not cached, so a repaired file is read next run
                if is_zst:
                    stats["codex_zst_parsed"] += 1
                    # Codex compresses rollouts in place (x.jsonl -> x.jsonl.zst): the old cache row for the plain
                    # twin is the same session, so it must not come back as a "purged" archive (double count).
                    # Only once the zst itself is read; if it is unreadable the cached plain record is kept.
                    seen_paths.add(p_str[: -len(".zst")])
                if st is not None:
                    cache.put(p, root_kind, parsed, st=st)
                if cur is not None:
                    cache.put_cursor(cur)
                groups.append((p_str, parsed))
            if not groups[-1][1] and root_kind != "gemini_cli" and _unknown_log(root_kind, p):  # said in every build
                records.extend(_store_not_read(root_kind, log_format.LOG_FILE, log_format.NOTHING_KNOWN, _rollout_stem(p)))
        groups, purged = _merge_archives(groups, cache.collect_purged_groups(root_kind, seen_paths))
        stats["retained_purged_files"] += len(purged)
        stats["retained_purged_records"] += sum(len(recs) for _p, recs in purged)
        collected = [r for _p, recs in (*groups, *purged) for r in recs]
        records.extend(collected)
        return collected

    def _collect_groups(root_kind: str, items: list[tuple[Path, Optional[os.stat_result], Any]], parser_fn,
                        strict_kind: bool = False) -> list[dict[str, Any]]:
        """One group per source file (live first, then purged archives), NOT added to `records`: the caller
        reconciles copies across stores first. `items` are (path, stat or None, tag); `parser_fn(path, tag)`.
        `strict_kind` reuses only cache rows written under this exact `root_kind`."""
        groups: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        for p, st, tag in items:
            seen_paths.add(str(p))
            cached = cache.get_if_fresh(p, st=st, root_kind=root_kind if strict_kind else None)
            if cached is not None:
                stats["cache_hits"] += 1
                recs = [_cache_dict_to_record(c) for c in cached]
            else:
                stats["cache_misses"] += 1
                if st is None:
                    try:
                        st = p.stat()  # before reading, as above
                    except OSError:
                        pass
                try:
                    recs = parser_fn(p, tag)
                except ConfinementError as exc:  # changed into a link/special file after discovery: not cached
                    refused = stats["antigravity_sessions_refused"]
                    refused[exc.reason] = refused.get(exc.reason, 0) + 1
                    continue
                cache.put(p, root_kind, recs, st=st)
            groups.append({"kind": root_kind, "source": str(p), "live": True, "tag": tag, "records": recs})
        for p_str, recs in cache.collect_purged_groups(root_kind, seen_paths):
            stats["retained_purged_files"] += 1
            stats["retained_purged_records"] += len(recs)
            groups.append({"kind": root_kind, "source": p_str, "live": False, "tag": None, "records": recs})
        return groups

    def _agy_sessions_groups(root: Path) -> list[dict[str, Any]]:
        """The opt-in per-agent store, read only through a `ConfinedRoot`: `<sid>/brain/<conv>/.system_generated/
        logs/transcript.jsonl` (single-file parse: the `transcript_full.jsonl` twin is never opened) and
        `<sid>/conversation_summaries.db`. The cache kind is bound to the root, so another root's archive is never
        recovered and rows from the unscoped round-1 kind are never reused. A live copy's metadata comes from its
        own `<sid>` DB on every build, cache hit or not (a cleared field clears)."""
        refused: Counter = Counter()
        try:
            bound = ConfinedRoot(root)
        except ConfinementError as exc:
            if exc.reason != "root_missing":
                refused[exc.reason] += 1
            stats["antigravity_sessions_refused"] = dict(sorted(refused.items()))
            return []
        with bound:
            kind = "antigravity_sessions:" + hashlib.sha256(str(bound.path).encode("utf-8")).hexdigest()[:16]
            found = bound.transcripts(refused)
            items = [(bound.path_of((sid, "brain", conv, *AGY_SESSIONS_LOGS, AGY_SESSIONS_TRANSCRIPT)), st,
                      (sid, conv)) for sid, conv, st in found]
            sess_meta = {sid: bound.summaries(sid, refused) for sid in sorted({sid for sid, _c, _s in found})}

            def _parse(p: Path, tag: tuple[str, str]) -> list[SessionRecord]:
                sid, conv = tag
                parts = (sid, "brain", conv, *AGY_SESSIONS_LOGS, AGY_SESSIONS_TRANSCRIPT)
                return parse_antigravity_transcript(p, sess_meta[sid], single_file=True,
                                                    opener=lambda: bound.open_text(parts),
                                                    models_db=lambda: bound.database(
                                                        (sid, "conversations", conv + ".db")))

            stats["antigravity_sessions_refused"] = {}
            groups = _collect_groups(kind, items, _parse, strict_kind=True)
        for reason, n in stats["antigravity_sessions_refused"].items():
            refused[reason] += n
        stats["antigravity_sessions_refused"] = dict(sorted(refused.items()))
        for g in groups:
            if not g["live"]:
                continue  # an archived copy keeps the metadata it was parsed with
            sid, conv = g["tag"]
            m = sess_meta[sid].get(conv) or {}
            parent = m.get("parent_id") or None
            for r in g["records"]:
                r.cwd = m.get("cwd")
                r.parent_session_id = parent
                r.is_sidechain = bool(parent)
        return groups

    if claude_root and claude_root.exists():
        _collect("claude", sorted(_files_below(claude_root, ".jsonl")), parse_claude_jsonl)

    rollout_tokens: Counter[str] = Counter()
    if codex_root:
        sessions_dir = codex_root / "sessions"
        if sessions_dir.exists():
            codex_recs = _collect("codex", _codex_rollout_files(sessions_dir, stats), parse_codex_rollout)
            for r in codex_recs:
                rollout_tokens[r.session_id] += r.buckets.total_measured_tokens

        codex_db = codex_root / "state_5.sqlite"
        if codex_db.exists():
            try:
                try:
                    with contextlib.closing(sqlite3.connect(sqlite_uri(codex_db, "mode=ro"), uri=True)) as conn:
                        rows = _codex_threads(conn)
                except sqlite3.OperationalError:  # a read-only folder cannot take the `-shm` file: read a copy
                    with _sqlite_snapshot(codex_db) as conn:
                        rows = _codex_threads(conn)
                # Compare the same thread IDs, summing all their model/day rows once.
                # Report aggregates only. The ratio is descriptive, never a conversion factor.
                overlap = {row[0]: int(row[2]) for row in rows
                           if row[0] in rollout_tokens and row[2] is not None}
                sql_total = sum(overlap.values())
                measured_total = sum(rollout_tokens[tid] for tid in overlap)
                only = sorted(int(row[2]) for row in rows if row[0] not in rollout_tokens and row[2])
                stats["codex_sqlite_diagnostics"] = {
                    "overlap_threads": len(overlap),
                    "overlap_sqlite_tokens": sql_total,
                    "overlap_rollout_tokens": measured_total,
                    "sqlite_to_rollout_ratio": sql_total / measured_total if measured_total else None,
                    "sqlite_only_min": only[0] if only else None,
                    "sqlite_only_median": median(only) if only else None,
                    "sqlite_only_p95": only[(95 * len(only) - 1) // 100] if only else None,
                    "sqlite_only_max": only[-1] if only else None,
                }
                for tid, mod, tok_used, created_at, cwd, gsha, gbranch, gorig, tsrc in rows:
                    if tid in rollout_tokens or not tok_used:
                        continue
                    day, iso_ts, epoch_sec = _to_seoul_time(created_at)
                    t_sub, t_parent = _codex_subagent_link(tsrc)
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
                            is_sidechain=t_sub,
                            parent_session_id=t_parent,
                            sqlite_reported_total=int(tok_used),
                        )
                    )
            except (sqlite3.Error, OSError) as exc:
                # Not silent: threads whose rollout was pruned are only in this db (see totals.codex_roles).
                stats["codex_sqlite_error"] = f"{type(exc).__name__}: {exc}"

    if gemini_root and gemini_root.exists():
        _collect("gemini_cli", sorted(gemini_root.glob("*/chats/*.json")), parse_gemini_cli_chat)

    if opencode_db and Path(opencode_db).is_file():
        oc_recs = _opencode_records(cache, Path(opencode_db))
        stats["opencode_sessions"] = len({r.session_id for r in oc_recs})
        records.extend(oc_recs)

    # Antigravity: every store's copies are reconciled together (live and archived) before any is emitted.
    agy_groups: list[dict[str, Any]] = []
    for kind, a_root, a_db in (("antigravity", agy_root, agy_db), ("antigravity_cli", agy_cli_root, agy_cli_db)):
        if not a_root or not a_root.exists():
            continue
        agy_meta = load_antigravity_summaries(a_db)
        groups = _collect_groups(
            kind,
            [(p, None, None) for p in sorted(a_root.glob("*/.system_generated/logs/transcript.jsonl"))],
            lambda p, _tag, _meta=agy_meta: parse_antigravity_transcript(p, _meta),
        )
        if agy_meta:
            for g in groups:
                for r in g["records"]:
                    m = agy_meta.get(r.session_id)
                    if m:
                        if m.get("cwd") and not r.cwd:
                            r.cwd = m["cwd"]
                        if m.get("parent_id") and not r.parent_session_id:
                            r.parent_session_id = m["parent_id"]
                            r.is_sidechain = True
        agy_groups.extend(groups)

    if agy_sessions_root:
        agy_groups.extend(_agy_sessions_groups(Path(agy_sessions_root)))

    records.extend(_reconcile_antigravity_copies(agy_groups, stats))

    cache.drop_old_cursors()
    return records, stats
