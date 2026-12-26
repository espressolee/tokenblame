"""Privacy-sealed `--shareable` anonymizer for public portfolio / viral sharing."""
from __future__ import annotations

from collections import Counter
import copy
import hashlib
import os
import re
from typing import Any, Optional

from tokenblame import log_format
from tokenblame.observations import order_digest, tool_category

GENERIC_LANES = frozenset({
    "Projects", "Non-Git", "Workspace", "Unmapped", "Unknown", "unspecified", ""
})
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


_MCP_PUBLIC_NAME = "mcp"
_CUSTOM_PUBLIC_NAME = "custom"
_PUBLIC_PROVIDERS = frozenset({"claude", "codex", "opencode", "gemini_cli", "antigravity"})
_PUBLIC_PLANS = frozenset({
    "claude max", "claude pro", "claude team",
    "chatgpt pro", "chatgpt plus", "chatgpt team",
    "gemini ultra", "gemini pro",
    "pro plan", "max plan", "plus plan",
    "pro", "max", "plus", "team", "ultra", "free",
})


def _public_provider(provider: Any) -> Optional[str]:
    if provider is None:
        return None
    s = str(provider).strip().lower()
    if not s:
        return None
    return s if s in _PUBLIC_PROVIDERS else _CUSTOM_PUBLIC_NAME


def _public_plan(plan: Any) -> Optional[str]:
    if plan is None:
        return None
    s = str(plan).strip()
    if not s:
        return None
    return s if s.lower() in _PUBLIC_PLANS else None

# Tool names that may appear verbatim in a shareable report: the agents' standard built-in
# shell / file / search / web tools. Everything else (MCP servers, plugins, user tools) can name
# a customer, vendor or internal system, so it is folded into `mcp` or `custom`.
_STANDARD_TOOLS = frozenset(n.lower() for n in (
    "Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "NotebookRead", "Glob", "Grep", "LS",
    "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite", "ExitPlanMode", "BashOutput", "KillShell",
    "Skill", "SlashCommand",
    "shell", "local_shell", "shell_command", "exec_command", "container.exec", "terminal", "run_command",
    "run_shell_command", "apply_patch", "update_plan", "view_image",
    "read_file", "write_file", "replace", "list_directory", "glob", "search_file_content",
    "read_many_files", "web_fetch", "google_web_search", "save_memory",
))


def _public_tool_name(name: Any) -> Optional[str]:
    """Shareable tool label (allowlist): standard tools pass, `mcp*` -> `mcp`, the rest -> `custom`.

    `Bash:<verb>` / `shell:<verb>` labels pass only when <verb> is one of the harvester's
    fixed command verbs (or `cmd`).
    """
    text = str(name)
    if not SAFE_TOOL_RE.fullmatch(text):
        return None
    low = text.lower()
    if low in _STANDARD_TOOLS:
        return text
    head, sep, verb = text.partition(":")
    if sep and head.lower() in _STANDARD_TOOLS:
        from tokenblame.harvesters import _SAFE_CMD_VERBS

        if verb in _SAFE_CMD_VERBS or verb == "cmd":
            return text
    if low.startswith("mcp"):
        return _MCP_PUBLIC_NAME
    return _CUSTOM_PUBLIC_NAME


_LOOP_LBL = r"[A-Za-z0-9_.:-]+"
_LOOP_RES = {
    "RETRY_LOOP": re.compile(rf"RETRY_LOOP\(({_LOOP_LBL})( x\d+)\)"),
    "FAILURE_LOOP": re.compile(rf"FAILURE_LOOP\(({_LOOP_LBL})( x\d+, err=\d+/\d+)\)"),
    "ITERATION_LOOP": re.compile(rf"ITERATION_LOOP\(({_LOOP_LBL})( x\d+, ok=\d+/\d+)\)"),
}


def _safe_loop_warning(lw: Any) -> Optional[str]:
    """Keep a well-formed loop label (kind preserved, tool name allowlisted); else redact to its kind."""
    if lw is None:
        return None
    text = str(lw)
    for kind, rx in _LOOP_RES.items():
        m = rx.fullmatch(text)
        if m:
            label = _public_tool_name(m.group(1)) or _CUSTOM_PUBLIC_NAME
            return f"{kind}({label}{m.group(2)})"
    for kind in ("FAILURE_LOOP", "ITERATION_LOOP"):
        if text.startswith(kind + "("):
            return f"{kind}(redacted)"
    return "RETRY_LOOP(redacted)"


def _hash_token(prefix: str, raw: str, salt: str, length: int = 8) -> str:
    digest = hashlib.sha256(f"{salt}:{prefix}:{raw}".encode("utf-8", errors="replace")).hexdigest()
    return f"{prefix}-{digest[:length]}"


# A plain model id (`claude-opus-5-5`, `gemini-2.5-pro`, `qwen3:8b`, `x@2025`). Anything else, such as a local model
# file path, a URL or a `vendor/name` id, can carry a user, host or directory name and is replaced when shared.
# So is anything longer than 128 characters: known ids stay below 60.
_PLAIN_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@+-]{0,127}$")
# Shapes that a plain id regex still lets through but that carry personal or secret bytes:
# an email address, or a credential with a well-known vendor prefix (`sk-...`, `ghp_...`, a JWT, ...).
# Prefixes match case-insensitively (`SK-...`, `Ghp_...`): over-scrubbing a model id costs a readable label only.
# `ASIA` and a short `pypi-` match only as they are issued, so that `asia-northeast1` and `pypi-publish` stay labels.
_EMAIL_LIKE_RE = re.compile(r"[^@\s]+@[^@\s]*\.[A-Za-z]{2,}")
_SECRET_LIKE_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sk|pk|rk)[-_]"
    r"|gh[pousr]_|github_pat_|glpat-|xox[abprs]-|AKIA[0-9A-Z]{8}|AIza[0-9A-Za-z_-]{8}"
    r"|(?:^|[^A-Za-z0-9])(?:hf|npm)_[A-Za-z0-9]{8}|eyJ[A-Za-z0-9_-]{8,}\."
    r"|whsec_|(?-i:ASIA[0-9A-Z]{8}|pypi-AgE)|pypi-[A-Za-z0-9_-]{30}",
    re.IGNORECASE,
)


def looks_sensitive_identifier(text: str) -> bool:
    """True when an id-shaped string looks like an email address or a credential token."""
    return bool(_EMAIL_LIKE_RE.search(text) or _SECRET_LIKE_RE.search(text))


def is_plain_model_id(text: str) -> bool:
    """A model id that may be shown verbatim: plain id characters and no email/credential shape."""
    return bool(text) and bool(_PLAIN_MODEL_RE.fullmatch(text)) and not looks_sensitive_identifier(text)


def _model_ids(obj: Any, found: set[str]) -> None:
    """Every model id in the IR: values of `model` keys and keys of `by_model` / `*_by_model` maps, at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "model" and isinstance(v, str):
                found.add(v)
            elif isinstance(k, str) and k.endswith("by_model") and isinstance(v, dict):
                found.update(str(m) for m in v)
            _model_ids(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _model_ids(v, found)


def _replace_text(obj: Any, mapping: list[tuple[str, str]]) -> Any:
    """Replace each unsafe id wherever it occurs in a string value or a dict key (longest id first)."""
    if isinstance(obj, str):
        for raw, alias in mapping:
            if raw in obj:
                obj = obj.replace(raw, alias)
        return obj
    if isinstance(obj, list):
        return [_replace_text(v, mapping) for v in obj]
    if isinstance(obj, dict):
        return {(_replace_text(k, mapping) if isinstance(k, str) else k): _replace_text(v, mapping)
                for k, v in obj.items()}
    return obj


def _scrub_model_ids(out: dict[str, Any], salt: str) -> dict[str, Any]:
    found: set[str] = set()
    _model_ids(out, found)
    unsafe = sorted((m for m in found if m and not is_plain_model_id(m)), key=len, reverse=True)
    if not unsafe:
        return out
    return _replace_text(out, [(m, _hash_token("local-model", m, salt, 6)) for m in unsafe])


def _sanitize_forensics(fx: Any) -> Optional[dict[str, Any]]:
    if not isinstance(fx, dict):
        return None
    clean_counts: dict[str, int] = {}
    for k, v in (fx.get("tool_counts") or {}).items():
        ks = _public_tool_name(k)
        if ks:
            clean_counts[ks] = clean_counts.get(ks, 0) + int(v)
    clean_spikes = []
    for sp in fx.get("top_spikes") or []:
        if not isinstance(sp, dict):
            continue
        tools = [t for t in (_public_tool_name(t) for t in (sp.get("tools") or [])) if t]
        clean_spikes.append({
            "turn": int(sp.get("turn") or 0),
            "out": int(sp.get("out") or 0),
            "fresh_in": int(sp.get("fresh_in") or 0),
            "cache_read": int(sp.get("cache_read") or 0),
            "tools": tools,
        })
    lw = fx.get("loop_warning")
    lw = _safe_loop_warning(lw)
    result = {
        "top_spikes": clean_spikes,
        "tool_counts": clean_counts,
        "loop_warning": lw,
    }
    order = fx.get("tool_order")
    if isinstance(order, list) and all(isinstance(turn, list) for turn in order):
        public = [[tool_category(name) for name in turn] for turn in order]
        first = fx.get("first_test_turn")
        result.update(tool_order=public, tool_order_digest=order_digest(public),
                      first_test_turn=first if type(first) is int and 1 <= first <= len(order) else None)
    return result


# The only parts of `harvest_stats` that leave this machine: numbers under these names. A new field stays home.
_PUBLIC_STATS = frozenset({
    "cache_hits", "cache_misses", "codex_sqlite_only", "codex_zst_parsed", "codex_zst_skipped", "codex_zst_errors",
    "codex_zst_files", "codex_zst_shadowed_by_jsonl", "codex_zst_skipped_no_backend", "retained_purged_files",
    "retained_purged_records", "opencode_sessions", "antigravity_copies_identical_collapsed",
    "antigravity_copies_tokenless_superseded", "antigravity_copy_conflicts",
})
_PUBLIC_SQLITE_STATS = frozenset({
    "overlap_threads", "overlap_sqlite_tokens", "overlap_rollout_tokens", "sqlite_to_rollout_ratio",
    "sqlite_only_min", "sqlite_only_median", "sqlite_only_p95", "sqlite_only_max",
})
REFUSED_REASONS = frozenset({
    "bad_name", "db_refused", "db_unreadable", "db_unstable", "link", "link_or_not_directory", "not_regular",
    "root_changed", "root_is_link", "root_missing", "root_not_absolute", "root_not_directory", "root_unreadable",
    "unreadable", "unsupported_platform", "vanished",
})


def _public_numbers(raw: Any, names: frozenset[str]) -> dict[str, Any]:
    return {k: v for k, v in (raw.items() if isinstance(raw, dict) else ())
            if k in names and (v is None or type(v) in (int, float))}


def _public_harvest_stats(raw: Any) -> dict[str, Any]:
    out = _public_numbers(raw, _PUBLIC_STATS)
    for key, names in (("antigravity_sessions_refused", REFUSED_REASONS),
                       ("codex_sqlite_diagnostics", _PUBLIC_SQLITE_STATS)):
        if isinstance(raw, dict) and isinstance(raw.get(key), dict):
            out[key] = _public_numbers(raw[key], names)
    return out


def build_shareable_ir(ir: dict[str, Any], salt: Optional[str] = None) -> dict[str, Any]:
    """Produce a deep-redacted IR preserving exact 4-bucket, survival, and spike metrics."""
    eff_salt = salt or os.urandom(16).hex()
    out = copy.deepcopy(ir)
    if "harvest_stats" in out:
        out["harvest_stats"] = _public_harvest_stats(out["harvest_stats"])
    (out.get("totals") or {}).pop("claude_background", None)
    if (out.get("totals") or {}).get("codex_sqlite_diagnostics") is not None:
        out["totals"]["codex_sqlite_diagnostics"] = _public_numbers(out["totals"]["codex_sqlite_diagnostics"],
                                                                    _PUBLIC_SQLITE_STATS)
    out["schema"] = "gwl-token-ledger-shareable/2.0"
    out["shareable_redacted"] = True

    # Rank repos by activity so aliases are stable and readable (`repo-01`, `repo-02`, ...)
    repo_freq: Counter[str] = Counter()
    lane_freq: Counter[str] = Counter()

    for b in out.get("futile_burn", []):
        if b.get("repo_name"):
            repo_freq[str(b["repo_name"])] += 1
        if b.get("lane") and str(b["lane"]) not in GENERIC_LANES:
            lane_freq[str(b["lane"])] += 1

    for br in ((out.get("bloat") or {}).get("top_sessions") or []):
        if isinstance(br, dict):
            if br.get("repo_name"):
                repo_freq[str(br["repo_name"])] += 1
            if br.get("lane") and str(br["lane"]) not in GENERIC_LANES:
                lane_freq[str(br["lane"])] += 1

    for rrow in out.get("repo_leaderboard", []):
        if rrow.get("repo_name"):
            repo_freq[str(rrow["repo_name"])] += 1
        if rrow.get("lane") and str(rrow["lane"]) not in GENERIC_LANES:
            lane_freq[str(rrow["lane"])] += 1

    for ep in out.get("burden_episodes", []):
        if ep.get("line") and str(ep["line"]) not in GENERIC_LANES:
            lane_freq[str(ep["line"])] += 1

    for fd in out.get("feed", []):
        for c in fd.get("commit_list", []):
            for r in c.get("repos", []):
                if r:
                    repo_freq[str(r)] += 1
            for ln in c.get("lanes", []):
                if ln and str(ln) not in GENERIC_LANES:
                    lane_freq[str(ln)] += 1
        for ep in fd.get("episode_list", []):
            if ep.get("line") and str(ep["line"]) not in GENERIC_LANES:
                lane_freq[str(ep["line"])] += 1
        for s in fd.get("session_list", []):
            if s.get("repo_name"):
                repo_freq[str(s["repo_name"])] += 1
            if s.get("lane") and str(s["lane"]) not in GENERIC_LANES:
                lane_freq[str(s["lane"])] += 1

    repo_alias = {
        name: f"repo-{idx:02d}"
        for idx, (name, _) in enumerate(repo_freq.most_common(), start=1)
    }
    lane_alias = {
        name: f"lane-{idx:02d}"
        for idx, (name, _) in enumerate(lane_freq.most_common(), start=1)
    }

    def map_repo(r: Optional[str]) -> Optional[str]:
        if not r:
            return None
        return repo_alias.get(str(r), _hash_token("repo", str(r), eff_salt, 4))

    def map_lane(ln: Optional[str]) -> Optional[str]:
        if not ln:
            return ln
        s_ln = str(ln)
        if s_ln in GENERIC_LANES:
            return s_ln
        return lane_alias.get(s_ln, _hash_token("lane", s_ln, eff_salt, 4))

    def scrub_session(s: dict[str, Any]) -> None:
        s["session_id"] = _hash_token("sess", str(s.get("session_id") or ""), eff_salt, 8)
        s["provider"] = _public_provider(s.get("provider")) or _CUSTOM_PUBLIC_NAME
        if s.get("host_tag"):
            s["host_tag"] = _hash_token("host", str(s["host_tag"]), eff_salt, 6)
        if s.get("parent_session_id"):
            s["parent_session_id"] = _hash_token("sess", str(s["parent_session_id"]), eff_salt, 8)
        s["cwd"] = None
        s["canonical_repo_root"] = None
        s["git_origin_url"] = None
        s["git_branch"] = None
        s["git_sha"] = _hash_token("c", str(s["git_sha"]), eff_salt, 8) if s.get("git_sha") else None
        s["repo_name"] = map_repo(s.get("repo_name"))
        s["lane"] = map_lane(s.get("lane"))
        s["provenance_oids"] = [_hash_token("c", str(o), eff_salt, 8) for o in (s.get("provenance_oids") or [])]
        for field in ("patch_id_oids", "exact_oids"):
            if field in s:
                s[field] = [_hash_token("c", str(o), eff_salt, 8) for o in (s[field] or [])]
        s["linked_oids"] = [_hash_token("c", str(o), eff_salt, 8) for o in (s.get("linked_oids") or [])]
        s["reverted_oids"] = [_hash_token("c", str(o), eff_salt, 8) for o in (s.get("reverted_oids") or [])]
        s["linked_episodes"] = [_hash_token("ep", str(e), eff_salt, 6) for e in (s.get("linked_episodes") or [])]
        s["result_files"] = [_hash_token("rf", str(p), eff_salt, 8) for p in (s.get("result_files") or [])]
        s.pop("result_candidates", None)
        s["forensics"] = _sanitize_forensics(s.get("forensics"))

    def scrub_episode(ep: dict[str, Any]) -> None:
        ep["episode_id"] = _hash_token("ep", str(ep.get("episode_id") or ""), eff_salt, 6)
        ep["line"] = map_lane(ep.get("line")) or "lane-redacted"
        ep["handoff_item"] = None
        ep["task"] = "[redacted outcome summary]"
        ep["shas"] = [_hash_token("c", str(o), eff_salt, 8) for o in (ep.get("shas") or [])]

    def scrub_commit(c: dict[str, Any]) -> None:
        for field in ("git_trailer_model", "survival_snapshot"):
            c.pop(field, None)
        for field in ("surviving_lines", "rounds_to_merge"):
            if field in c and type(c[field]) is not int:
                c[field] = None
        if c.get("rounds_reason") not in (None, "invalid_metadata", "missing_metadata", "ambiguous_metadata"):
            c["rounds_reason"] = "invalid_metadata"
        h_oid = _hash_token("c", str(c.get("oid") or ""), eff_salt, 8)
        c["oid"] = h_oid
        c["short_oid"] = h_oid
        c["repo_root"] = None
        c.pop("repo_roots", None)  # v3: every local clone path of a multi-clone commit
        c["repos"] = [map_repo(r) or "repo" for r in (c.get("repos") or [])]
        c["lanes"] = [map_lane(ln) or "Projects" for ln in (c.get("lanes") or [])]
        c["subject"] = "[redacted commit subject]"
        if c.get("reverted_by"):
            c["reverted_by"] = _hash_token("c", str(c["reverted_by"]), eff_salt, 8)

    for mrow in out.get("models", []):
        if isinstance(mrow, dict):
            mrow["provider"] = _public_provider(mrow.get("provider")) or _CUSTOM_PUBLIC_NAME

    for b in out.get("futile_burn", []):
        scrub_session(b)

    for rrow in out.get("repo_leaderboard", []):
        rrow["repo_name"] = map_repo(rrow.get("repo_name")) or "repo-redacted"
        rrow["lane"] = map_lane(rrow.get("lane")) or "Projects"
        rrow["worst_loop"] = _safe_loop_warning(rrow.get("worst_loop"))

    for ep in out.get("burden_episodes", []):
        scrub_episode(ep)

    for fd in out.get("feed", []):
        for c in fd.get("commit_list", []):
            scrub_commit(c)
        for ep in fd.get("episode_list", []):
            scrub_episode(ep)
        for s in fd.get("session_list", []):
            scrub_session(s)

    # The Tier-2 RETRY_LOOP list names sessions and repositories
    for f in ((out.get("loop_inflation") or {}).get("retry_loop") or {}).get("top") or []:
        f["session_id"] = _hash_token("sess", str(f.get("session_id") or ""), eff_salt, 8)
        f["repo"] = map_repo(f.get("repo"))
        # v2.4 windowed RETRY_LOOP: the tool label is allowlisted and the reason is rebuilt from safe parts
        if "label" in f or "kind" in f:
            lbl = (_public_tool_name(f.get("label")) or _CUSTOM_PUBLIC_NAME) if f.get("label") else None
            f["label"] = lbl
            cnt = int(f.get("count") or 0)
            f["reason"] = (f"{cnt} consecutive {lbl} failures in window" if f.get("kind") == "consecutive_failures"
                           else f"burst {lbl} x{cnt} in window, no success or edit" if lbl else None)

    if isinstance(out.get("quota"), dict):
        q = out["quota"]
        q["plan"] = _public_plan(q.get("plan"))
        if isinstance(q.get("filters"), dict):
            q["filters"]["provider"] = _public_provider(q["filters"].get("provider"))

    if isinstance(out.get("bloat"), dict):
        bl = out["bloat"]
        for br in bl.get("top_sessions") or []:
            if not isinstance(br, dict):
                continue
            br["session_id"] = _hash_token("sess", str(br.get("session_id") or ""), eff_salt, 8)
            br["provider"] = _public_provider(br.get("provider")) or _CUSTOM_PUBLIC_NAME
            br["repo_name"] = map_repo(br.get("repo_name"))
            br["lane"] = map_lane(br.get("lane"))
            if br.get("host_tag"):
                br["host_tag"] = _hash_token("host", str(br["host_tag"]), eff_salt, 6)

    if isinstance(out.get("surviving_efficiency"), dict):
        se = out["surviving_efficiency"]
        for mr in se.get("models") or []:
            if isinstance(mr, dict):
                mr["provider"] = _public_provider(mr.get("provider")) or _CUSTOM_PUBLIC_NAME
        for mr in (se.get("by_model") or {}).values():
            if isinstance(mr, dict):
                mr["provider"] = _public_provider(mr.get("provider")) or _CUSTOM_PUBLIC_NAME

    for w in (out.get("totals") or {}).get("format_warnings") or []:
        w["agent"] = _public_provider(w.get("agent")) or _CUSTOM_PUBLIC_NAME
        if w["problem"] == log_format.UNKNOWN_TYPE:
            w["field"] = log_format.HIDDEN  # a type name is text from the log; field names are our own
        if not re.fullmatch(r"[\d.]+", w["version"] or ""):
            w["version"] = None

    if isinstance(out.get("imported_ledgers"), dict):
        il = out["imported_ledgers"]
        il["host_tags"] = [_hash_token("host", str(h), eff_salt, 6) for h in (il.get("host_tags") or [])]

    # A model id that is a path, URL or `vendor/name` (e.g. a local OpenCode model file) becomes `local-model-<hash>`
    return _scrub_model_ids(out, eff_salt)
