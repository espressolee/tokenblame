"""Offline observations. Only fixed categories and normalized model names may leave the collector."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import shlex
from typing import Any

from tokenblame.config import command_name
from tokenblame.schema import ASTRA63, MODEL_RATE_CARD_PER_1M, _GEMINI4_ALIAS, normalize_model_id


def encode_order(order: list[list[str]]) -> str:
    return json.dumps(order, separators=(",", ":"))


def order_digest(order: list[list[str]]) -> str:
    return hashlib.sha256(encode_order(order).encode("utf-8")).hexdigest()


def tool_category(label: Any) -> str:
    name = str(label).partition(":")[0].lower()
    if name in {"bash", "exec_command", "shell", "local_shell", "shell_command", "terminal", "run_command",
                "run_shell_command", "container.exec"}:
        return "shell"
    if name in {"read", "read_file", "read_many_files", "notebookread", "view_image"}:
        return "read"
    if name in {"write", "edit", "multiedit", "notebookedit", "apply_patch", "write_file", "replace"}:
        return "write"
    if name in {"glob", "grep", "ls", "list_directory", "search_file_content"}:
        return "search"
    if name in {"webfetch", "websearch", "web_fetch", "google_web_search"}:
        return "web"
    return "other"


def _is_test(words: list[str]) -> bool:
    while words and (words[0] in ("env", "time", "command") or re.match(r"^[A-Za-z_]\w*=", words[0])):
        words = words[1:]
    if words[:2] == ["uv", "run"]:
        words = words[2:]
    if not words:
        return False
    exe = command_name(words[0])
    args = words[1:]
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", exe):
        while args and args[0] in ("-B", "-I", "-q", "-u"):
            args = args[1:]
        return args[:2] in (["-m", "pytest"], ["-m", "unittest"])
    if exe in {"npm", "pnpm", "yarn", "bun"} and args[:1] == ["run"]:
        args = args[1:]
    return (exe in {"pytest", "py.test", "unittest", "jest", "vitest", "verify"}
            or (exe in {"cargo", "go", "make", "npm", "pnpm", "yarn", "bun", "mvn", "gradle",
                        "dotnet", "swift"} and args[:1] in (["test"], ["verify"])))


def invokes_test(command: str) -> bool:
    """Match an executable and exact subcommand, never substrings, output or filenames.

    Inspect simple shell commands separated by unquoted &&, ||, ;, | or newline.
    No expansion, evaluation, nested shells or here documents. An invocation need not succeed.
    """
    if "<<" in command:
        return False
    lexer = shlex.shlex(command, posix=False, punctuation_chars=";&|\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    words: list[str] = []
    try:
        for word in lexer:
            if word.strip("\n") in ("&&", "||", ";", "|", ""):
                if _is_test(words):
                    return True
                words = []
            else:
                words.append(word.strip("'\""))
    except ValueError:
        return False
    return _is_test(words)


class TurnTrace:
    """One trace per source session, including empty turns, before model/day segmentation."""

    def __init__(self) -> None:
        self.order: list[list[str]] = []
        self.first: int | None = None

    def append(self, calls: list[tuple[str, bool]]) -> None:
        self.order.append([name for name, _ in calls])
        if self.first is None and any(test for _, test in calls):
            self.first = len(self.order)

    def attach(self, fx: dict | None) -> None:
        if fx is not None:
            fx.update(tool_order=self.order, tool_order_digest=order_digest(self.order), first_test_turn=self.first)


def model_pair(raw: str) -> tuple[str, str] | None:
    """Canonical id and display name. Unknown names and arbitrary trailer text stay unmapped."""
    text = raw.strip().lower()
    if text.startswith("claude "):
        text = text.removesuffix(" (1m context)")
    key = normalize_model_id("-".join(text.split()))
    # Reuse the pricing aliases, but never expose arbitrary user pricing keys.
    alias = _GEMINI4_ALIAS.fullmatch(key)
    if alias:
        key = alias[1]
    known = key in MODEL_RATE_CARD_PER_1M or key == ASTRA63
    if known and key.startswith("claude-"):
        key = re.sub(r"-\d{8}$", "", key)
        key = re.sub(r"^claude-([\d-]+)-([a-z]+)$", r"claude-\2-\1", key)
    claude = re.fullmatch(r"claude-(opus|sonnet|haiku|fable)-(\d{1,2})(?:-(\d{1,2}))?", key)
    if claude:
        family, major, minor = claude.groups()
        return key, f"Claude {family.title()} {major}" + (f".{minor}" if minor else "")
    if key.startswith("gpt-") and (known or re.fullmatch(
            r"gpt-\d{1,2}(?:\.\d{1,2})?(?:-(?:codex|astra|mini|nano))?", key)):
        version, _, variant = key[4:].partition("-")
        if variant in ("mini", "nano"):
            return key, "GPT-" + key[4:]
        return key, ("GPT-" + version + " " + variant.replace("-", " ").title()).rstrip()
    # Some Gemini 3 traces carry effort levels even without a rate card entry.
    if key.startswith("gemini-"):
        if not known:
            key = re.sub(r"-(?:minimal|low|medium|high|xhigh|max|default)$", "", key)
        if key in MODEL_RATE_CARD_PER_1M or re.fullmatch(
                r"gemini-\d{1,2}(?:\.\d{1,2})?-(?:pro|flash|flash-lite)", key):
            return key, key.replace("-", " ").title()
    return None


def record_review_rounds(commits: list[dict], path: Path | None) -> None:
    """Offline JSON array of {oid, pr OR item, rounds_to_merge}. Only explicit final counts qualify."""
    reviews: dict[str, tuple[int | None, str | None]] = {}
    if path is not None:
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise ValueError("cannot read review metadata JSON") from exc
        if not isinstance(rows, list):
            raise ValueError("review metadata must be an array")
        for row in rows:
            oid = row.get("oid") if isinstance(row, dict) else None
            if not isinstance(oid, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", oid):
                raise ValueError("review metadata requires a full lowercase commit oid")
            count = row.get("rounds_to_merge")
            links = [row[k] for k in ("pr", "item") if k in row]
            valid = (len(links) == 1 and ((type(links[0]) is int and links[0] > 0)
                                         or (isinstance(links[0], str) and links[0].strip())))
            if oid in reviews:
                reviews[oid] = None, "ambiguous_metadata"
            elif not valid or type(count) is not int or not 0 <= count < 2**63:
                reviews[oid] = None, "invalid_metadata"
            else:
                reviews[oid] = count, None
    for c in commits:
        c["rounds_to_merge"], c["rounds_reason"] = reviews.get(c["oid"], (None, "missing_metadata"))

