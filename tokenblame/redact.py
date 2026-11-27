"""Privacy-sealed `--shareable` anonymizer for public portfolio / viral sharing."""
from __future__ import annotations

from collections import Counter
import copy
import hashlib
import os
import re
from typing import Any, Optional

GENERIC_LANES = frozenset({
    "Projects", "Non-Git", "Orca", "Programme", "Lanes", "Unmapped", "Unknown", "unspecified", ""
})
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


def _hash_token(prefix: str, raw: str, salt: str, length: int = 8) -> str:
    digest = hashlib.sha256(f"{salt}:{prefix}:{raw}".encode("utf-8", errors="replace")).hexdigest()
    return f"{prefix}-{digest[:length]}"


def _sanitize_forensics(fx: Any) -> Optional[dict[str, Any]]:
    if not isinstance(fx, dict):
        return None
    clean_counts: dict[str, int] = {}
    for k, v in (fx.get("tool_counts") or {}).items():
        ks = str(k)
        if SAFE_TOOL_RE.fullmatch(ks):
            clean_counts[ks] = int(v)
    clean_spikes = []
    for sp in fx.get("top_spikes") or []:
        if not isinstance(sp, dict):
            continue
        tools = [str(t) for t in (sp.get("tools") or []) if SAFE_TOOL_RE.fullmatch(str(t))]
        clean_spikes.append({
            "turn": int(sp.get("turn") or 0),
            "out": int(sp.get("out") or 0),
            "fresh_in": int(sp.get("fresh_in") or 0),
            "cache_read": int(sp.get("cache_read") or 0),
            "tools": tools,
        })
    lw = fx.get("loop_warning")
    if lw is not None and not re.fullmatch(r"RETRY_LOOP\([A-Za-z0-9_.:-]+ x\d+\)", str(lw)):
        lw = "RETRY_LOOP(redacted)"
    return {
        "top_spikes": clean_spikes,
        "tool_counts": clean_counts,
        "loop_warning": lw,
    }


def build_shareable_ir(ir: dict[str, Any], salt: Optional[str] = None) -> dict[str, Any]:
    """Produce a deep-redacted IR preserving exact 4-bucket, survival, and spike metrics."""
    eff_salt = salt or os.urandom(16).hex()
    out = copy.deepcopy(ir)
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
        s["linked_oids"] = [_hash_token("c", str(o), eff_salt, 8) for o in (s.get("linked_oids") or [])]
        s["reverted_oids"] = [_hash_token("c", str(o), eff_salt, 8) for o in (s.get("reverted_oids") or [])]
        s["linked_episodes"] = [_hash_token("ep", str(e), eff_salt, 6) for e in (s.get("linked_episodes") or [])]
        s["forensics"] = _sanitize_forensics(s.get("forensics"))

    def scrub_episode(ep: dict[str, Any]) -> None:
        ep["episode_id"] = _hash_token("ep", str(ep.get("episode_id") or ""), eff_salt, 6)
        ep["line"] = map_lane(ep.get("line")) or "lane-redacted"
        ep["handoff_item"] = None
        ep["task"] = "[redacted outcome summary]"
        ep["shas"] = [_hash_token("c", str(o), eff_salt, 8) for o in (ep.get("shas") or [])]

    def scrub_commit(c: dict[str, Any]) -> None:
        h_oid = _hash_token("c", str(c.get("oid") or ""), eff_salt, 8)
        c["oid"] = h_oid
        c["short_oid"] = h_oid
        c["repo_root"] = None
        c["repos"] = [map_repo(r) or "repo" for r in (c.get("repos") or [])]
        c["lanes"] = [map_lane(ln) or "Projects" for ln in (c.get("lanes") or [])]
        c["subject"] = "[redacted commit subject]"
        if c.get("reverted_by"):
            c["reverted_by"] = _hash_token("c", str(c["reverted_by"]), eff_salt, 8)

    for b in out.get("futile_burn", []):
        scrub_session(b)

    for rrow in out.get("repo_leaderboard", []):
        rrow["repo_name"] = map_repo(rrow.get("repo_name")) or "repo-redacted"
        rrow["lane"] = map_lane(rrow.get("lane")) or "Projects"
        wl = rrow.get("worst_loop")
        if wl is not None and not re.fullmatch(r"RETRY_LOOP\([A-Za-z0-9_.:-]+ x\d+\)", str(wl)):
            rrow["worst_loop"] = "RETRY_LOOP(redacted)"

    for ep in out.get("burden_episodes", []):
        scrub_episode(ep)

    for fd in out.get("feed", []):
        for c in fd.get("commit_list", []):
            scrub_commit(c)
        for ep in fd.get("episode_list", []):
            scrub_episode(ep)
        for s in fd.get("session_list", []):
            scrub_session(s)

    return out
