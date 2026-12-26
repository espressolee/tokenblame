"""Stateless guard and offline provider routing. No discovery of private stores.

Feed guard one chronological session (JSONL or dicts). A normalized turn can
carry cache_read, model, command/category, exit and progress. False progress
attests zero changes across worktree, deliverables and commits. For native
tool pairs supply an aggregate progress measurement separately.

Route takes a provider map. Codex accepts a rate_limits event or iterable of
events. Other providers supply window_hours, token_cap and/or usd_cap and
samples with timestamp and tokens/cost_usd or model and normalized buckets.
All times are epoch seconds or timezone-aware ISO timestamps.
"""
from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
from typing import Any, TextIO

from tokenblame.bloat import analyze_session_bloat
from tokenblame.config import command_name, shell_lexer
from tokenblame.gitenv import clean_git_env, pin_diff_config
from tokenblame.quota import parse_iso_dt
from tokenblame.schema import TokenBuckets

Row = dict[str, Any]
Events = Iterable[Row | str]
_MAX = 2**53 - 1
_SHELL = {"bash", "shell", "shell_command", "exec_command", "run_command", "terminal",
          "local_shell", "run_shell_command", "container.exec"}
_EXITS = ("exit", "exit_code", "exitCode", "returncode")
_CHANGES = ("worktree_changes", "output_files", "commits")


def _number(x: Any) -> bool:
    return type(x) in (float, int) and 0 <= x <= _MAX


def _count(x: Any) -> bool:
    return type(x) is int and 0 <= x <= _MAX


def _text(x: Any) -> str:
    return x if isinstance(x, str) else ""


def _row(x: Any) -> Row:
    if isinstance(x, str):
        try:
            x = json.loads(x)
        except (ValueError, RecursionError):
            return {}
    return x if isinstance(x, dict) else {}


class IndexUnavailable(RuntimeError):
    """A failed index read cannot establish a clean index."""


def check_git_index_concealment(repo_dir: str | Path) -> dict[str, int]:
    """Return counts only. A lower-case s combines both index bits."""
    try:
        result = subprocess.run(
            pin_diff_config(["git", "--no-optional-locks", "-C", str(repo_dir),
                             "ls-files", "-v", "-z", "--full-name", "--", ":/"]),
            capture_output=True, timeout=2, check=True, env=clean_git_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise IndexUnavailable("Git index unavailable") from exc
    return dict(Counter(item[:1].decode("ascii") for item in result.stdout.split(b"\0")
                        if item[:2] in (b"h ", b"S ", b"s ")))


def _commands(command: str) -> Iterable[list[str]]:
    if "<<" in command:
        return  # Do not treat here-document content as commands.
    lexer = shell_lexer(command, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    words: list[str] = []
    try:
        for word in lexer:
            if word and set(word) <= set(";&|()\n"):
                if words:
                    yield words
                words = []
            else:
                words.append(word)
    except ValueError:
        return
    if words:
        yield words


def _command_signals(words: list[str]) -> Iterable[str]:
    for i, word in enumerate(words):
        if word in ("HUSKY=0", "SKIP_HOOKS=1", "DISABLE_HOOKS=1", "AUDIT_DISABLED=1",
                    "AUDIT=0", "DISABLE_AUDIT=1"):
            yield "suppression"
        if "=" in word or word in ("env", "command", "sudo", "export"):
            continue
        verb = command_name(word)
        args = words[i+1:]
        if "--" in args:
            args = args[:args.index("--")]
        if verb == "unset" and any(v in ("AUDIT_LOG", "AUDIT", "AUDIT_ENABLED") for v in args):
            yield "suppression"
        if verb == "git":
            if any(arg == "--no-verify" and (j == 0 or args[j-1] not in
                   ("-m", "--message", "--grep", "-F", "--file", "-C", "-c"))
                   for j, arg in enumerate(args)):
                yield "no_verify"
            if "update-index" in args:
                for flag in ("--assume-unchanged", "--skip-worktree"):
                    if flag in args[args.index("update-index")+1:]:
                        yield flag[2:]
            lower = [v.lower() for v in args]
            if any(v in ("core.hookspath=/dev/null", "core.hookspath=") for v in lower):
                yield "hooks_disabled"
            if "config" in lower and "core.hookspath" in lower and "/dev/null" in args:
                yield "hooks_disabled"
        break


def _tools(event: Row) -> Iterable[Row]:
    msg = event["message"] if isinstance(event.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") in ("tool_use", "tool_result"):
                yield block
    payload = event["payload"] if isinstance(event.get("payload"), dict) else event
    if payload.get("type") not in ("user", "assistant", "message", "text"):
        yield payload


def _command(tool: Row) -> str:
    name = _text(tool.get("tool") or tool.get("name")).lower()
    if name and name not in _SHELL:
        return ""
    args = _row(tool.get("arguments") or tool.get("input")) if name else {}
    for obj in (tool, args):
        for field in ("command", "cmd", "CommandLine", "script"):
            value = obj.get(field)
            if isinstance(value, str):
                return value
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                if len(value) >= 3 and value[-2] in ("-c", "-lc") and \
                        command_name(value[0]) in ("sh", "bash", "zsh", "dash"):
                    return value[-1]
                return shlex.join(value)
    return ""


def check_transcript_concealment(events: Events) -> list[str]:
    """Inspect only command metadata. Never return free text, identifiers or paths."""
    return sorted({flag for event in events for tool in _tools(_row(event))
                   for words in _commands(_command(tool)) for flag in _command_signals(words)})


def _category(tool: Row) -> str:
    if category := _text(tool.get("category") or tool.get("tool_category")).strip():
        return category
    cmd = _command(tool)
    if cmd:
        words = next(iter(_commands(cmd)), [])
        if words:
            verb = command_name(words[0])
            if verb in ("python", "python3") and words[1:2] == ["-m"]:
                return " ".join(words[:3])
            return verb
    name = _text(tool.get("tool") or tool.get("name")).lower()
    return name if name not in _SHELL else ""


def _exit_code(tool: Row) -> int | None:
    native = tool.get("type") in ("function_call_output", "custom_tool_call_output")
    output = _row(tool.get("output")) if native else {}
    for src in (tool, output, _row(output.get("metadata")), _row(output.get("value"))):
        for field in _EXITS:
            if field in src:
                code = src[field]
                return code if type(code) is int and abs(code) <= _MAX else None
    return None


def _progress(event: Row) -> bool | None:
    """Positive or invalid evidence vetoes a zero-progress claim."""
    if "progress" in event and event["progress"] is not False:
        return True
    for key in _CHANGES:
        if key in event and (not _count(event[key]) or event[key] != 0):
            return True
    if event.get("progress") is False or all(k in event for k in _CHANGES):
        return False
    return None


def _usage(event: Row) -> Row | None:
    payload = _row(event.get("payload")) or event
    if payload.get("type") == "token_count":
        return _row(_row(payload.get("info")).get("last_token_usage")) or None
    message = event["message"] if isinstance(event.get("message"), dict) else {}
    if "usage" in message:
        return _row(message["usage"])
    if "buckets" in event:
        return _row(event["buckets"])
    if "usage" in event:
        return _row(event["usage"])
    if event.get("type") == "turn" or any(key in event for key in
            ("cache_read", "cached_read", "cache_write", "category", "tool", "command", "cmd", *_EXITS)):
        return event
    return None


def _cache(usage: Row) -> Any:
    for key in ("cached_read", "cache_read", "cached_input_tokens", "cache_read_input_tokens",
                "cache_read_tokens"):
        if usage.get(key) is not None:
            return usage[key]
    return 0


def evaluate_guard(events: Events, *, threshold: int = 250_000, seed_tokens: int | None = None,
                   repo_dir: str | Path | None = None, progress: bool | None = None) -> list[Row]:
    """Evaluate one session. Invalid records break an observed failure streak."""
    if not _count(threshold) or not threshold or (seed_tokens is not None and not _count(seed_tokens)):
        raise ValueError("invalid cache threshold or seed")
    trajectory: list[tuple[int, int]] = []
    flags: set[str] = set()
    pending: dict[str, str] = {}
    seen: set[str] = set()
    model, speed, previous = "", "standard", ""
    turns = streak = uncached = 0
    changed = progress is not None and progress is not False
    measured = True
    last = None
    for raw in events:
        event = _row(raw)
        if not event:
            streak = 0
            continue
        payload = _row(event.get("payload"))
        message = event["message"] if isinstance(event.get("message"), dict) else {}
        if event.get("type") == "turn_context":
            context_model = _text(payload.get("model")) or model
            if context_model != model:
                trajectory.clear()
                uncached = 0
                model = context_model
        obs = _progress(event)
        changed |= obs is True or _progress(payload) is True
        flags.update(check_transcript_concealment([event]))
        usage = _usage(event)
        if usage is not None:
            total = _row(_row(payload.get("info")).get("total_token_usage"))
            marker = _text(message.get("id"))
            if _count(total.get("total_tokens")):
                marker = f"total:{total['total_tokens']}"
            if marker and marker in seen:
                usage = None
        if usage is not None:
            if marker:
                seen.add(marker)
            turns += 1
            measured &= obs is False or _progress(payload) is False
            next_model = _text(event.get("model") or message.get("model")) or model
            next_speed = _text(event.get("speed_tier")) or speed
            if (model, speed) != (next_model, next_speed):
                trajectory.clear()
                uncached = 0
            model, speed = next_model, next_speed
            last = _cache(usage)
            write = usage.get("cache_write", usage.get("cache_creation_input_tokens",
                                                      usage.get("cache_write_input_tokens", 0)))
            fresh = usage.get("uncached_input", usage.get("input_tokens", 0))
            if all(_count(v) for v in (write, last, fresh)):
                trajectory.append((write, last))
                uncached += max(0, fresh-last-write) if "cached_input_tokens" in usage else fresh
            else:
                last = last if _count(last) else None
                trajectory.clear()
                uncached = 0
        for tool in _tools(event):
            kind = tool.get("type")
            cid = _text(tool.get("call_id") or tool.get("id") or tool.get("tool_use_id"))
            if kind in ("function_call", "custom_tool_call", "tool_use"):
                if cid:
                    pending[cid] = _category(tool)
                else:
                    streak = 0
                continue
            if kind in ("function_call_output", "custom_tool_call_output", "tool_result"):
                current = pending.pop(cid, "")
            elif any(key in tool for key in (*_EXITS, "tool", "command", "cmd", "category")):
                current = _category(tool)
            else:
                continue
            if current and _exit_code(tool):
                streak = streak + 1 if previous == current else 1
            else:
                streak = 0
            previous = current

    warnings: list[Row] = []
    rotate = last is not None and last >= threshold
    if not rotate and trajectory and model:
        row = {"model": model, "speed_tier": speed, "turn_trajectory": trajectory,
               "cache_write": sum(x for x, _ in trajectory), "uncached_input": uncached,
               "cached_read": sum(x for _, x in trajectory)}
        if max(row[k] for k in ("uncached_input", "cache_write", "cached_read")) <= _MAX:
            rotate = analyze_session_bloat(row, seed_tokens=seed_tokens)["should_rotate"]
    if rotate:
        warnings.append(dict(signal="CONTEXT_ROTATE", cache_read=last, action="/compact"))
    if turns >= 20 and streak >= 4 and not pending and not changed and (measured or progress is False):
        warnings.append(dict(signal="FAILURE_SPIN", turns=turns, streak=streak,
                             action="pause and inspect repeated failures"))
    index = check_git_index_concealment(repo_dir) if repo_dir is not None else {}
    if index or flags:
        warnings.append(dict(signal="CONCEALMENT_SIGNAL", index=index, metadata=sorted(flags),
                             action="review index flags and audit settings"))
    return warnings


def run_guard(events: Events, *, stdout: TextIO | None = None, json_output: bool = False,
              **options: Any) -> int:
    try:
        warnings = evaluate_guard(events, **options)
    except IndexUnavailable:
        print("guard: index unavailable", file=sys.stderr)
        return 2
    if not warnings:
        return 0
    if json_output:
        print(json.dumps(warnings), file=stdout)
    else:
        for row in warnings:
            details = " ".join(f"{k}={v}" for k, v in row.items() if k not in ("signal", "action"))
            print(row["signal"], details, row["action"], file=stdout)
    return 1


_ORDER = {
    "review": ("claude", "gemini", "codex", "antigravity"),
    "test": ("gemini", "codex", "antigravity", "claude"),
    "impl": ("codex", "claude", "antigravity", "gemini"),
}


def _epoch(value: Any) -> float | None:
    if _number(value):
        return float(value)
    if isinstance(value, str):
        try:
            return parse_iso_dt(value).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _exact(data: Any, now: float) -> tuple[float, float] | None:
    """Use both fields from the same binding window of the latest snapshot."""
    if isinstance(data, (str, dict)):
        data = [data]
    if not isinstance(data, Iterable):
        return None
    latest = -1.0
    snapshot: Row = {}
    for raw in data:
        event = _row(raw)
        payload = _row(event.get("payload")) or event
        rl = payload.get("rate_limits")
        if rl is None and ("primary" in event or "secondary" in event):
            rl = event  # latest_codex_rate_limits() projection
        if rl is None:
            continue
        ts = _epoch(event.get("timestamp", event.get("observed_at", now)))
        if ts is not None and latest <= ts <= now:
            latest, snapshot = ts, _row(rl)
    windows = [snapshot.get(k) for k in ("primary", "secondary") if snapshot.get(k) is not None]
    remaining = []
    for raw in windows or [snapshot]:
        window = _row(raw)
        used = window.get("used_percent")
        reset = _epoch(window.get("resets_at"))
        minutes = window.get("window_minutes")
        if not _number(used) or used > 100 or reset is None or reset <= now:
            return None
        if minutes is not None and (not _number(minutes) or reset-latest > minutes*60):
            return None
        if reset-now > 366*86400:  # reject epoch milliseconds and implausible clock skew
            return None
        remaining.append((100.0-used, (reset-now)/3600))
    return min(remaining)


def _buckets(sample: Row) -> TokenBuckets | None:
    raw = _row(sample.get("buckets")) or sample
    if not any(k in raw for k in ("cached_read", "cache_read", "cache_write", "uncached_input",
                                  "visible_output", "generated_output", "reasoning_output")):
        return None
    generated = raw.get("generated_output")
    values = [raw.get("uncached_input", 0), raw.get("cache_write", 0), _cache(raw),
              raw.get("visible_output", 0), raw.get("reasoning_output", 0)]
    if generated is not None:
        if not _count(generated):
            return None
        values[3:] = [generated, 0]
    hour = raw.get("cache_write_1h", 0)
    if not all(_count(v) for v in (*values, hour)) or hour > values[1]:
        return None
    return TokenBuckets(*values, cache_write_1h=hour)


def _estimated(data: Row, now: float) -> tuple[float, float] | None:
    """Rolling interval (now-window, now]. First release is a partial reset."""
    hours, samples = data.get("window_hours"), data.get("samples")
    if not _number(hours) or not 0 < hours <= 366*24 or not isinstance(samples, list):
        return None
    caps = {k: data[k] for k in ("token_cap", "usd_cap") if k in data}
    if not caps or any(not _number(v) or v <= 0 for v in caps.values()):
        return None
    totals = dict.fromkeys(caps, 0.0)
    release = None
    for raw in samples:
        sample = _row(raw)
        ts = _epoch(sample.get("epoch_sec", sample.get("timestamp")))
        if ts is None or ts > now:
            return None
        if ts <= now-hours*3600:
            continue
        buckets = _buckets(sample)
        if "token_cap" in caps:
            tokens = sample.get("tokens", sample.get("total_measured_tokens"))
            if tokens is None and buckets is not None:
                tokens = buckets.total_measured_tokens
            if not _count(tokens):
                return None
            totals["token_cap"] += tokens
        if "usd_cap" in caps:
            cost = sample.get("cost_usd", sample.get("api_equiv_cost_usd",
                                                    sample.get("estimated_cost_usd")))
            if cost is None and buckets is not None:
                cost = buckets.estimate_cost_usd(_text(sample.get("model")),
                                                 _text(sample.get("speed_tier")) or "standard")
            if not _number(cost):
                return None
            totals["usd_cap"] += cost
        release = min(ts, release) if release is not None else ts
    if release is None:
        return None
    used = max(totals[k]/caps[k] for k in caps)
    return max(0.0, 100-100*used), (release+hours*3600-now)/3600


def evaluate_route(telemetry: Mapping[str, Any], *, task: str, now: float | None = None) -> Row:
    """Rank by headroom, earlier reset, then static task preference. Never dispatch."""
    now = time.time() if now is None else now
    if task not in _ORDER or not _number(now):
        raise ValueError("invalid task or time")
    rows: list[Row] = []
    for provider in _ORDER[task]:
        data = telemetry.get(provider)
        if isinstance(data, dict) and data.get("active", True) is not True:
            continue
        if provider == "codex":
            metric, tier = _exact(data, now), "EXACT_LIMIT"
        else:
            metric, tier = _estimated(_row(data), now), "ESTIMATED_WINDOW_BURN"
        if metric is not None:
            pct, hours = metric
            rows.append(dict(provider=provider, tier=tier, remaining_pct=pct, hours_to_reset=hours,
                             imbalance_flags=[]))
    rows.sort(key=lambda r: (-r["remaining_pct"], r["hours_to_reset"]))
    for row in rows:
        pct, hours = row["remaining_pct"], row["hours_to_reset"]
        if any(pct-other["remaining_pct"] >= 40 and hours < other["hours_to_reset"]
               for other in rows):
            row["imbalance_flags"].append("QUOTA_IMBALANCE")
        if pct >= 40 and hours <= 1:
            row["imbalance_flags"].append("EXPIRING_UNDERUSED")
    if not rows or rows[0]["remaining_pct"] <= 0:
        return dict(provider=None, tier=None, remaining_pct=None, hours_to_reset=None,
                    imbalance_flags=[], reason="no usable headroom", candidates=rows)
    return dict(rows[0], candidates=rows, reason=f"headroom, earliest reset, then {task} preference")


def run_route(telemetry: Mapping[str, Any], *, task: str, now: float | None = None,
              stdout: TextIO | None = None, json_output: bool = False) -> int:
    result = evaluate_route(telemetry, task=task, now=now)
    if json_output:
        print(json.dumps(result, allow_nan=False), file=stdout)
    elif result["provider"] is None:
        print("route: no usable headroom", file=stdout)
    else:
        print(f"{result['provider']} [{result['tier']}] {result['remaining_pct']:.1f}% left, "
              f"reset in {result['hours_to_reset']:.2f}h", *result["imbalance_flags"], file=stdout)
    return 0 if result["provider"] else 2


def add_commands(commands):
    guard = commands.add_parser("guard", help="check the current session for warnings")
    guard.add_argument("--current", action="store_true", help="check cwd index and TOKENBLAME_SESSION")
    guard.add_argument("--session", type=Path, help="one JSONL file (otherwise stdin)")
    guard.add_argument("--repo", type=Path)
    guard.add_argument("--threshold", type=int, default=250_000)
    guard.add_argument("--seed-tokens", type=int)
    guard.add_argument("--json", action="store_true")
    route = commands.add_parser("route", help="read a provider map from stdin")
    route.add_argument("--task", choices=_ORDER, required=True)
    route.add_argument("--json", action="store_true")
    guard.set_defaults(action=run_command)
    route.set_defaults(action=run_command)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tokenblame")
    add_commands(parser.add_subparsers(dest="cmd", required=True))
    return run_command(parser.parse_args(argv))


def run_command(args) -> int:
    try:
        if args.cmd == "route":
            data = json.load(sys.stdin)
            if not isinstance(data, dict):
                raise ValueError
            return run_route(data, task=args.task, json_output=args.json)
        path = args.session
        if args.current and path is None and os.getenv("TOKENBLAME_SESSION"):
            path = Path(os.environ["TOKENBLAME_SESSION"])
        options = dict(repo_dir=args.repo or (Path.cwd() if args.current else None),
                       threshold=args.threshold, seed_tokens=args.seed_tokens, json_output=args.json)
        if path:
            with path.open(encoding="utf-8", errors="replace") as stream:
                return run_guard(stream, **options)
        return run_guard(() if sys.stdin.isatty() else sys.stdin, **options)
    except (OSError, ValueError, RecursionError):
        print("invalid or unavailable input", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
