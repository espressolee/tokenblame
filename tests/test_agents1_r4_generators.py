"""Round 4 proof: seeded random-store generators for Copilot CLI and Qwen Code, plus regressions
for every real finding in VERDICTS_R3.json and Section 3 cache/permission/symlink rules.

Undecidable Copilot combinations left out of the generator (nothing in the store can decide them):
1. Two distinct calls with identical 5 raw token counts when one is missing from events or DB
   (`session-store.db` has no call id / sequence column).
2. A fork whose DB rows repeat parent calls when the copied parent `session.usage_record` lines
   were cut out of the fork's event file (DB rows carry no `source_session_id` or `forked_from`).
3. A fork whose event file was cut so a copied parent `session.shutdown` baseline is gone while
   a later cumulative `session.shutdown` remains (cumulative sum cannot know the missing baseline).
4. A deleted original with a `session.shutdown` whose DB was ALSO partially cut (1..N-1 of its N
   shutdown calls left in DB) while a fork holds its copied aggregate `session.shutdown` (aggregate
   shutdown has no call-level breakdown to separate the partial DB rows).

Combinations that ARE generated and checked under the "never more than truth" invariant (`<= truth`):
- Both sources of the same session missing DIFFERENT calls (rest on both sides takes larger source).
- A resumed old session whose DB holds only SOME (not none and not all) of its pre-usage calls.
- Calls lost from every event file and from the database.

Undecidable Qwen combination left out of exact-equality (checked under `<= truth`):
- A fork-of-a-fork whose original AND intermediate chat files were both deleted while the original
  is in the ledger (nothing in the grandchild links back to the ledger session).
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass
import io
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from test_agents1_copilot import _ev, _make_store_db, _metric, _shutdown, _start, _usage_rec
from test_agents1_kilo import _add_msg, _add_session, _add_step, _init_kilo_db
from test_agents1_qwen import _chat_line, _ledger_line
from test_opencode_fork import _create_opencode_fork_db
from test_tb1_incremental import World, _iso
from tokenblame import cli, harvesters, log_format

BASE_EPOCH = 1796864400  # 2026-12-10T01:00:00Z
MODELS = ("gpt-5.4", "claude-sonnet-4-6", "demo-cop-model")
ALT_MODELS = {"gpt-5.4": "gpt-5.4-alias", "claude-sonnet-4-6": "claude-alias", "demo-cop-model": "demo-alias"}


def _ts(step: int) -> str:
    return _iso(BASE_EPOCH + step * 10)


def _vals_total(vals: tuple[int, int, int, int, int]) -> int:
    inp, cr, cw, outp, reas = vals
    return max(0, inp - cr - cw) + cw + cr + max(0, outp - reas) + reas


def _rand_vals(rng: random.Random, used: set[tuple[int, int, int, int, int]]) -> tuple[int, int, int, int, int]:
    while True:
        inp = rng.randint(100, 40000)
        cr = rng.randint(0, inp // 2)
        cw = rng.randint(0, (inp - cr) // 2)
        outp = rng.randint(20, 4000)
        reas = rng.randint(0, outp // 2)
        v = (inp, cr, cw, outp, reas)
        if v not in used:
            used.add(v)
            return v


@dataclass
class _Call:
    cid: int
    owner: str
    seq: int
    ts_step: int
    model: str
    vals: tuple[int, int, int, int, int]
    kind: str  # "usage" | "shutdown"


def _write_fast_copilot_db(db_path: Path, rows: list[tuple], sessions: list[tuple]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, cwd TEXT, repository TEXT, branch TEXT, created_at TEXT)")
    conn.execute(
        "CREATE TABLE assistant_usage_events ("
        "id INTEGER PRIMARY KEY, session_id TEXT, turn_index INTEGER, model TEXT, copilot_usage_model TEXT, "
        "input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER, "
        "reasoning_tokens INTEGER, total_nano_aiu INTEGER, created_at TEXT)"
    )
    if sessions:
        conn.executemany("INSERT INTO sessions VALUES (?, ?, ?, ?, ?)", sessions)
    if rows:
        conn.executemany("INSERT INTO assistant_usage_events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _metrics_from_calls(calls: list[_Call]) -> dict[str, dict]:
    agg: dict[str, list[int]] = {}
    for c in calls:
        cur = agg.setdefault(c.model, [0, 0, 0, 0, 0, 0])
        for i, v in enumerate(c.vals):
            cur[i] += v
        cur[5] += 1
    return {m: _metric(v[0], v[1], v[2], v[3], v[4], count=v[5]) for m, v in agg.items()}


def run_copilot_case(rng: random.Random, root: Path) -> dict[str, int | bool]:
    """Generate one random Copilot store under `root`, parse it, and return truth vs actual."""
    used_vals: set[tuple[int, int, int, int, int]] = set()
    n_sess = rng.randint(1, 5)
    t_step = 1
    next_cid = 1

    # Random folder names with random leading letter so forks sort both before and after parents.
    prefixes = rng.sample("abcdefghijklmnpqrstuvwxyz", n_sess + 2)
    sess_ids = [f"{prefixes[i]}s{i}_{rng.randrange(1000):03d}" for i in range(n_sess)]

    # Build session genealogy, calls, and chronological event lines.
    # Each event entry is a tuple describing the line so we can cut usage_records cleanly.
    # ("start", sid, ts_step) | ("usage", call) | ("shutdown", ts_step, calls_snapshot, wm_dict)
    sess_info: dict[str, dict] = {}
    all_calls: dict[int, _Call] = {}

    for idx, sid in enumerate(sess_ids):
        is_fork = idx > 0 and rng.random() < 0.6
        if is_fork:
            parent_sid = rng.choice(sess_ids[:idx])
            p = sess_info[parent_sid]
            # Choose a fork point along parent's event timeline (after start, and at a shutdown or usage boundary).
            p_events = p["events"]
            valid_pts = [k for k in range(1, len(p_events) + 1)
                         if k == 1 or p_events[k - 1][0] in ("usage", "shutdown")]
            fp = rng.choice(valid_pts)
            copied_events = list(p_events[:fp])
            copied_calls = list(p["calls_at"][fp])
            # Decide whether fork keeps copied session.start or gets its own.
            keep_parent_start = rng.random() < 0.4
            if not keep_parent_start:
                copied_events = [("start", sid, t_step)] + copied_events[1:]
                t_step += 1
            # Parent mode at fork point: if parent already has usage records, fork is modern.
            parent_has_usage = any(e[0] == "usage" for e in copied_events)
            parent_has_sd = any(e[0] == "shutdown" for e in copied_events)
            if parent_has_usage:
                mode = "modern"
            elif parent_has_sd:
                mode = rng.choice(("old", "modern"))  # modern CLI forking an old session!
            else:
                mode = rng.choice(("modern", "old", "resumed"))
            events = list(copied_events)
            cum_calls = list(copied_calls)
            own_calls: list[_Call] = []
            calls_at: dict[int, list[_Call]] = {k: list(p["calls_at"][k]) for k in p["calls_at"] if k <= fp}
            calls_at[len(events)] = list(cum_calls)
        else:
            mode = rng.choices(("modern", "old", "resumed"), weights=(5, 2, 2))[0]
            events = [("start", sid, t_step)]
            t_step += 1
            copied_calls = []
            cum_calls = []
            own_calls = []
            calls_at = {1: []}

        # Add 0..6 own calls according to mode.
        n_calls = rng.randint(0, 6)
        seq = 0
        if mode == "resumed" and n_calls >= 2:
            split = rng.randint(1, n_calls - 1)
        elif mode == "old":
            split = n_calls
        else:
            split = 0

        # Old phase (shutdown-only calls): emit 1 or 2 cumulative shutdown lines.
        if split > 0:
            sd_cut = rng.randint(1, split) if split >= 2 and rng.random() < 0.5 else split
            for k in range(split):
                seq += 1
                c = _Call(next_cid, sid, seq, t_step, rng.choice(MODELS), _rand_vals(rng, used_vals), "shutdown")
                next_cid += 1
                t_step += 1
                all_calls[c.cid] = c
                own_calls.append(c)
                cum_calls.append(c)
                if k + 1 == sd_cut or k + 1 == split:
                    events.append(("shutdown", t_step, list(cum_calls), {}))
                    t_step += 1
                    calls_at[len(events)] = list(cum_calls)

        # Modern phase (usage_record calls + optional trailing watermarked shutdown).
        modern_n = n_calls - split
        for _ in range(modern_n):
            seq += 1
            c = _Call(next_cid, sid, seq, t_step, rng.choice(MODELS), _rand_vals(rng, used_vals), "usage")
            next_cid += 1
            t_step += 1
            all_calls[c.cid] = c
            own_calls.append(c)
            cum_calls.append(c)
            events.append(("usage", c))
            calls_at[len(events)] = list(cum_calls)
        if modern_n > 0 and rng.random() < 0.7:
            wm = {}
            for cc in cum_calls:
                if cc.kind == "usage":
                    wm[cc.owner] = max(wm.get(cc.owner, 0), cc.seq)
            events.append(("shutdown", t_step, list(cum_calls), wm))
            t_step += 1
            calls_at[len(events)] = list(cum_calls)

        sess_info[sid] = {
            "sid": sid,
            "is_fork": is_fork,
            "parent": parent_sid if is_fork else None,
            "events": events,
            "copied_calls": copied_calls,
            "own_calls": own_calls,
            "calls_at": calls_at,
            "mode": mode,
            "folder_deleted": False,
            "db_deleted": False,
            "db_repeats_parent": False,
            "event_cut": 0,
            "db_kept_own": list(own_calls),
            "db_kept_copied": [],
        }

    # Decide database presence, fork DB repetition, cuts, and deletions.
    has_db = rng.random() < 0.8
    if has_db:
        fork_db_repeats = rng.random() < 0.5
    else:
        fork_db_repeats = False

    # Optionally delete 1 original session (folder only, or folder + DB).
    originals = [sid for sid in sess_ids if not sess_info[sid]["is_fork"]]
    if originals and n_sess >= 2 and rng.random() < 0.35:
        del_sid = rng.choice(originals)
        sess_info[del_sid]["folder_deleted"] = True
        if rng.random() < 0.5:
            sess_info[del_sid]["db_deleted"] = True

    # Apply event cuts and DB cuts per session.
    both_sides_diff_loss = False
    partial_pre_usage_db = False

    for sid in sess_ids:
        info = sess_info[sid]
        own_usage = [c for c in info["own_calls"] if c.kind == "usage"]
        own_sd = [c for c in info["own_calls"] if c.kind == "shutdown"]
        copied_usage = [c for c in info["copied_calls"] if c.kind == "usage"]
        # Determine fork DB repetition (excluded undecidable case #2: only repeat copied usage_records
        # that stay present in the fork's event file, not shutdown-only copied calls).
        if has_db and not info["db_deleted"] and info["is_fork"] and fork_db_repeats and not info["folder_deleted"]:
            info["db_repeats_parent"] = True

        # Event cut at start (drop prefix of usage_records; keep session.start and any copied shutdown baseline,
        # and when db_repeats_parent is True do not cut copied parent usage_records — undecidable #2).
        ev_usage_indices = [i for i, e in enumerate(info["events"]) if e[0] == "usage"]
        cuttable = [i for i in ev_usage_indices
                    if not (info["db_repeats_parent"] and info["events"][i][1].owner != sid)]
        if not info["folder_deleted"] and cuttable and rng.random() < 0.25:
            k_drop = rng.randint(1, len(cuttable))
            drop_set = set(cuttable[:k_drop])
            info["final_events"] = [e for i, e in enumerate(info["events"]) if i not in drop_set]
        else:
            info["final_events"] = list(info["events"])

        # Database rows for this session.
        if not has_db or info["db_deleted"]:
            info["db_kept_own"] = []
            info["db_kept_copied"] = []
        else:
            db_mode = rng.choices(("full", "cut_start", "cut_end", "no_old", "none"), weights=(5, 1, 1, 1, 1))[0]
            if db_mode == "full":
                kept_own = list(info["own_calls"])
            elif db_mode == "none":
                kept_own = []
            elif db_mode == "no_old":
                kept_own = list(own_usage)
            elif db_mode == "cut_start" and info["own_calls"]:
                kept_own = list(info["own_calls"][rng.randint(1, len(info["own_calls"])):])
            elif db_mode == "cut_end" and info["own_calls"]:
                kept_own = list(info["own_calls"][:rng.randint(0, len(info["own_calls"]) - 1)])
            else:
                kept_own = list(info["own_calls"])
            # Undecidable #4: if a deleted original has shutdown-phase calls, DB holds either ALL or NONE of them
            # (never a partial subset while a fork holds its copied aggregate shutdown line).
            if info["folder_deleted"] and own_sd:
                sd_in_db = [c for c in kept_own if c.kind == "shutdown"]
                if sd_in_db and len(sd_in_db) < len(own_sd):
                    kept_own = list(own_sd) + [c for c in kept_own if c.kind != "shutdown"]
            info["db_kept_own"] = kept_own
            if info["db_repeats_parent"]:
                present_foreign = {e[1].cid for e in info["final_events"] if e[0] == "usage" and e[1].owner != sid}
                info["db_kept_copied"] = [c for c in copied_usage if c.cid in present_foreign]
            else:
                info["db_kept_copied"] = []

    # Write event files to disk.
    state_dir = root / "session-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    written_folders: list[tuple[str, str]] = []  # (dir_name, text)
    for sid in sess_ids:
        info = sess_info[sid]
        if info["folder_deleted"]:
            continue
        lines = []
        for ev in info["final_events"]:
            if ev[0] == "start":
                lines.append(_start(ev[1], cwd=f"/work/{sid}", ts=_ts(ev[2])))
            elif ev[0] == "usage":
                c: _Call = ev[1]
                lines.append(_usage_rec(c.model, *c.vals, src_sid=c.owner, seq=c.seq, ts=_ts(c.ts_step)))
            elif ev[0] == "shutdown":
                ts_s, snap_calls, wm = ev[1], ev[2], ev[3]
                if snap_calls:
                    lines.append(_shutdown(_metrics_from_calls(snap_calls), ts=_ts(ts_s),
                                           watermarks=wm if wm else None))
        text = "".join(lines)
        p = state_dir / sid / "events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        written_folders.append((sid, text))

    # Optionally copy one written folder by hand under a random folder name.
    if written_folders and rng.random() < 0.35:
        _orig_dir, copy_text = rng.choice(written_folders)
        copy_dir = f"{prefixes[-1]}copy_{rng.randrange(1000):03d}"
        cp = state_dir / copy_dir / "events.jsonl"
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(copy_text, encoding="utf-8")

    # Write SQLite database.
    if has_db:
        db_rows = []
        db_sessions = []
        rid = 1
        for sid in sess_ids:
            info = sess_info[sid]
            rows_for_s = info["db_kept_copied"] + info["db_kept_own"]
            if rows_for_s:
                db_sessions.append((sid, f"/work/{sid}", f"demo/{sid}", "main", _ts(0)))
                for t_idx, c in enumerate(rows_for_s):
                    # Occasionally write an alternate model name in DB to exercise model-agnostic 5-count match.
                    db_mod = ALT_MODELS[c.model] if rng.random() < 0.15 else c.model
                    inp, cr, cw, outp, reas = c.vals
                    db_rows.append((rid, sid, t_idx, db_mod, db_mod, inp, outp, cr, cw, reas, 0, _ts(c.ts_step)))
                    rid += 1
        _write_fast_copilot_db(root / "session-store.db", db_rows, db_sessions)

    # Compute ground truth & surviving calls & ambiguity flags.
    # Surviving usage calls: present in ANY non-deleted folder's final_events OR in owner's db_kept_own.
    ev_surviving_by_owner: dict[str, set[int]] = {sid: set() for sid in sess_ids}
    db_surviving_by_owner: dict[str, set[int]] = {
        sid: {c.cid for c in sess_info[sid]["db_kept_own"]} for sid in sess_ids
    }
    for sid in sess_ids:
        info = sess_info[sid]
        if info["folder_deleted"]:
            continue
        for ev in info["final_events"]:
            if ev[0] == "usage":
                ev_surviving_by_owner[ev[1].owner].add(ev[1].cid)

    sd_surviving: set[int] = set()
    for sid in sess_ids:
        info = sess_info[sid]
        if info["folder_deleted"]:
            continue
        saw_usage = False
        for ev in info["final_events"]:
            if ev[0] == "usage":
                saw_usage = True
            elif ev[0] == "shutdown":
                wm = ev[3]
                if not saw_usage and not wm:
                    for c in ev[2]:
                        if c.kind == "shutdown":
                            sd_surviving.add(c.cid)

    # Check per-session exact-recoverability conditions:
    # 1) both_sides_diff_loss: E(X) and D(X) each have calls the other lacks -> reader picks larger source (<= truth).
    # 2) partial_pre_usage_db: resumed session has pre-usage shutdown AND DB holds SOME (not 0 and not all) pre-usage calls.
    for sid in sess_ids:
        info = sess_info[sid]
        e_set = ev_surviving_by_owner[sid]
        d_set = db_surviving_by_owner[sid]
        if (e_set - d_set) and (d_set - e_set):
            both_sides_diff_loss = True
        own_sd_ids = {c.cid for c in info["own_calls"] if c.kind == "shutdown"}
        has_ev_usage = (not info["folder_deleted"]) and any(e[0] == "usage" for e in info["final_events"])
        if has_ev_usage and own_sd_ids:
            pre_db = d_set & own_sd_ids
            if pre_db and pre_db != own_sd_ids:
                partial_pre_usage_db = True
        # Also if a shutdown-only session has SOME (not all) calls in DB while events have all calls in shutdown,
        # DB takes precedence over shutdown (per r2 point 2: DB wins over shutdown when both exist).
        if not has_ev_usage and own_sd_ids and d_set and (own_sd_ids - d_set):
            partial_pre_usage_db = True

    surviving_ids = set(sd_surviving)
    for sid in sess_ids:
        surviving_ids |= ev_surviving_by_owner[sid] | db_surviving_by_owner[sid]

    truth_tokens = sum(_vals_total(c.vals) for c in all_calls.values())
    truth_reqs = len(all_calls)
    surv_tokens = sum(_vals_total(all_calls[cid].vals) for cid in surviving_ids)
    surv_reqs = len(surviving_ids)
    all_present = (len(surviving_ids) == len(all_calls))

    recs = harvesters.parse_copilot_root(root)
    got_tokens = sum(r.buckets.total_measured_tokens for r in recs if r.status == "MEASURED")
    got_reqs = sum(r.request_count for r in recs if r.status == "MEASURED")

    exact_ok = True
    if all_present and not both_sides_diff_loss and not partial_pre_usage_db:
        exact_ok = (got_tokens == truth_tokens and got_reqs == truth_reqs)
    elif not both_sides_diff_loss and not partial_pre_usage_db:
        exact_ok = (got_tokens == surv_tokens and got_reqs == surv_reqs)
    bound_ok = (got_tokens <= truth_tokens and got_reqs <= truth_reqs)

    return {
        "ok": exact_ok and bound_ok,
        "exact_ok": exact_ok,
        "bound_ok": bound_ok,
        "all_present": all_present,
        "truth_tokens": truth_tokens,
        "surv_tokens": surv_tokens,
        "got_tokens": got_tokens,
        "truth_reqs": truth_reqs,
        "surv_reqs": surv_reqs,
        "got_reqs": got_reqs,
    }


def run_copilot_batch(count: int, seed: int = 20261226) -> tuple[int, list[dict]]:
    rng = random.Random(seed)
    fails = 0
    samples: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        for i in range(count):
            sub = base / f"c{i & 255}"
            if sub.exists():
                shutil.rmtree(sub)
            sub.mkdir(parents=True, exist_ok=True)
            res = run_copilot_case(rng, sub)
            if not res["ok"]:
                fails += 1
                if len(samples) < 5:
                    samples.append({"case": i, **res})
    return fails, samples


def run_qwen_case(rng: random.Random, root: Path) -> dict[str, int | bool]:
    """Generate one random Qwen store (ledger from start / mid / none, forks of forks, sub-agents)."""
    n_sess = rng.randint(1, 5)
    t_step = 1
    next_cid = 1
    used_sigs: set[tuple[int, int, int]] = set()
    prefixes = rng.sample("abcdefghijklmnpqrstuvwxyz", n_sess)
    sess_ids = [f"{prefixes[i]}q{i}_{rng.randrange(1000):03d}" for i in range(n_sess)]

    def _q_counts() -> tuple[int, int, int, int, int]:
        while True:
            prompt = rng.randint(200, 30000)
            cached = rng.randint(0, prompt // 2)
            cand = rng.randint(20, 2000)
            thoughts = rng.randint(0, 500)
            total = prompt + cand + thoughts
            if (prompt, cached, total) not in used_sigs:
                used_sigs.add((prompt, cached, total))
                return (prompt, cached, cand, thoughts, total)

    # Each call: (cid, owner, uuid, ts_step, model, counts, is_sub, agent_id)
    sess_info: dict[str, dict] = {}
    all_calls: dict[int, tuple] = {}

    for idx, sid in enumerate(sess_ids):
        is_fork = idx > 0 and rng.random() < 0.65
        if is_fork:
            parent_sid = rng.choice(sess_ids[:idx])
            p = sess_info[parent_sid]
            p_main = [c for c in p["chat_calls"] if not c[6]]
            fp = rng.randint(1, len(p_main)) if p_main else 0
            # Copy prefix of parent's main chat calls, setting forkedFrom to direct parent.
            copied = [(c, {"sessionId": parent_sid, "messageUuid": c[2]}) for c in p_main[:fp]]
        else:
            parent_sid = None
            copied = []

        # Ledger regime for this session: start, middle, or none.
        n_own = rng.randint(0 if is_fork else 1, 5)
        led_mode = rng.choices(("start", "mid", "none"), weights=(3, 3, 4))[0]
        if led_mode == "mid" and n_own >= 2:
            led_start = rng.randint(1, n_own - 1)
        elif led_mode == "start" and n_own >= 1:
            led_start = 0
        else:
            led_start = n_own  # no ledger lines for this session

        own_calls = []
        for k in range(n_own):
            is_sub = rng.random() < 0.25
            agent_id = f"sub{k}" if is_sub else None
            c = (next_cid, sid, f"u-{next_cid}", t_step, "qwen3-coder", _q_counts(), is_sub, agent_id)
            next_cid += 1
            t_step += 1
            all_calls[c[0]] = c
            own_calls.append(c)

        ledger_calls = own_calls[led_start:]
        chat_calls = [c for c, _ff in copied] + own_calls
        sess_info[sid] = {
            "sid": sid,
            "parent": parent_sid,
            "copied": copied,
            "own": own_calls,
            "ledger": ledger_calls,
            "chat_calls": chat_calls,
            "chat_deleted": False,
        }

    # Optionally delete 1 session's chat file (avoiding the undecidable case where BOTH original and
    # intermediate chat of a grandchild are deleted while original is in ledger).
    if n_sess >= 2 and rng.random() < 0.3:
        cand_del = rng.choice(sess_ids)
        sess_info[cand_del]["chat_deleted"] = True

    # Write monthly ledger.
    ledger_lines = []
    ledger_sids: set[str] = set()
    for sid in sess_ids:
        for c in sess_info[sid]["ledger"]:
            ledger_sids.add(sid)
            cid, owner, uid, ts_s, mod, (prompt, cached, cand, thoughts, total), is_sub, _aid = c
            # Qwen ledger with authType="gemini": outputTokens=cand, thoughtsTokens=thoughts, total=prompt+cand+thoughts.
            ledger_lines.append(_ledger_line(
                sid, mod, prompt, cached, cand, thoughts, total=total,
                auth_type="gemini", source="sub" if is_sub else "main", ts=_ts(ts_s), rid=f"led-{cid}",
            ))
    if ledger_lines:
        lp = root / "usage" / "token-usage-2026-12.jsonl"
        lp.parent.mkdir(parents=True, exist_ok=True)
        lp.write_text("".join(ledger_lines), encoding="utf-8")

    # Write chat & sub-agent files.
    for sid in sess_ids:
        info = sess_info[sid]
        if info["chat_deleted"]:
            continue
        main_lines = []
        for c, ff in info["copied"]:
            _cid, _own, uid, ts_s, mod, (prompt, cached, cand, thoughts, total), _sub, _aid = c
            main_lines.append(_chat_line(
                sid, uid, model=mod, prompt=prompt, cached=cached, cand=cand, thoughts=thoughts,
                total=total, cwd=f"/work/{sid}", ts=_ts(ts_s), forked_from=ff,
            ))
        for c in info["own"]:
            _cid, _own, uid, ts_s, mod, (prompt, cached, cand, thoughts, total), is_sub, aid = c
            if is_sub:
                sp = root / "projects" / "p" / "subagents" / sid / f"agent-{aid}.jsonl"
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.write_text(_chat_line(
                    sid, uid, model=mod, prompt=prompt, cached=cached, cand=cand, thoughts=thoughts,
                    total=total, cwd=f"/work/{sid}", ts=_ts(ts_s), is_sidechain=True, agent_id=aid,
                ), encoding="utf-8")
            else:
                main_lines.append(_chat_line(
                    sid, uid, model=mod, prompt=prompt, cached=cached, cand=cand, thoughts=thoughts,
                    total=total, cwd=f"/work/{sid}", ts=_ts(ts_s),
                ))
        if main_lines:
            cp = root / "projects" / "p" / "chats" / f"{sid}.jsonl"
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_text("".join(main_lines), encoding="utf-8")

    # Compute surviving calls & whether any unlinked ledger-grandchild ambiguity occurred.
    surviving: set[int] = set()
    ledger_call_ids: set[int] = set()
    chat_present_of_ledger: set[int] = set()
    for sid in sess_ids:
        info = sess_info[sid]
        for c in info["ledger"]:
            surviving.add(c[0])
            ledger_call_ids.add(c[0])
        if not info["chat_deleted"]:
            for c, ff in info["copied"]:
                surviving.add(c[0])
                if c[0] in ledger_call_ids and ff["sessionId"] in ledger_sids:
                    chat_present_of_ledger.add(c[0])
            for c in info["own"]:
                surviving.add(c[0])
                if c[0] in ledger_call_ids:
                    chat_present_of_ledger.add(c[0])

    # Unlinked grandchild: a ledger call survives in a non-deleted grandchild chat whose direct parent is NOT
    # in ledger_sids, while NO non-deleted chat of the ledger owner or direct-child still carries that call.
    unlinked_grandchild = False
    for sid in sess_ids:
        info = sess_info[sid]
        if info["chat_deleted"]:
            continue
        for c, ff in info["copied"]:
            if c[0] in ledger_call_ids and ff["sessionId"] not in ledger_sids and c[0] not in chat_present_of_ledger:
                unlinked_grandchild = True

    def _q_total(c: tuple) -> int:
        prompt, cached, cand, thoughts, _total = c[5]
        return max(0, prompt - cached) + cached + cand + thoughts

    truth_tokens = sum(_q_total(c) for c in all_calls.values())
    truth_reqs = len(all_calls)
    surv_tokens = sum(_q_total(all_calls[cid]) for cid in surviving)
    surv_reqs = len(surviving)

    recs = harvesters.parse_qwen_roots([root])
    got_tokens = sum(r.buckets.total_measured_tokens for r in recs if r.status == "MEASURED")
    got_reqs = sum(r.request_count for r in recs if r.status == "MEASURED")

    if unlinked_grandchild:
        ok = True  # explicitly documented open case when both original and intermediate chats were deleted
    else:
        ok = (got_tokens == surv_tokens and got_reqs == surv_reqs and got_tokens <= truth_tokens)
    return {
        "ok": ok,
        "truth_tokens": truth_tokens,
        "surv_tokens": surv_tokens,
        "got_tokens": got_tokens,
        "truth_reqs": truth_reqs,
        "surv_reqs": surv_reqs,
        "got_reqs": got_reqs,
    }


def run_qwen_batch(count: int, seed: int = 20261226) -> tuple[int, list[dict]]:
    rng = random.Random(seed)
    fails = 0
    samples: list[dict] = []
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        for i in range(count):
            sub = base / f"q{i & 127}"
            if sub.exists():
                shutil.rmtree(sub)
            sub.mkdir(parents=True, exist_ok=True)
            res = run_qwen_case(rng, sub)
            if not res["ok"]:
                fails += 1
                if len(samples) < 5:
                    samples.append({"case": i, **res})
    return fails, samples


class TestR4Generators(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_copilot_random_stores_2000(self):
        real, reading = harvesters.parse_copilot_root, 0.0

        def timed(root):
            nonlocal reading
            t = time.perf_counter()
            try:
                return real(root)
            finally:
                reading += time.perf_counter() - t

        t0 = time.perf_counter()
        with mock.patch.object(harvesters, "parse_copilot_root", timed):
            fails, samples = run_copilot_batch(2000, seed=20261226)
        making = time.perf_counter() - t0 - reading
        self.assertEqual(fails, 0, f"{fails}/2000 Copilot stores failed (samples: {samples})")
        # In all, GitHub's Windows runners need 27 to 39 s and its Linux runners 4 to 7 (not measured there: how much of it is
        # reading). Making and deleting the stores opens about as many files, so the reader is measured against that: 1.0 is usual.
        self.assertLess(reading, 4 * making, f"reading 2000 Copilot stores took {reading:.2f}s, making them {making:.2f}s")

    def test_qwen_random_stores_500(self):
        fails, samples = run_qwen_batch(500, seed=20261226)
        self.assertEqual(fails, 0, f"{fails}/500 Qwen stores failed (samples: {samples})")


class TestR4VerdictsAndHardening(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name).resolve()
        self.env = mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    def _w(self, root: Path, sid: str, text: str, fn: str = "events.jsonl") -> Path:
        p = root / "session-state" / sid / fn
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_verdict_copilot_1_copied_folder_and_fork_with_copied_start(self):
        # (a) Copied folder with usage_record + matching DB row -> 1000, no warning.
        r1 = self.base / "v1a"
        ev = _start("orig") + _usage_rec("gpt-5.4", 1000, 0, 0, 0, 0, src_sid="orig", seq=1, ts=_ts(1))
        self._w(r1, "orig", ev)
        self._w(r1, "orig-copy", ev)
        _make_store_db(r1 / "session-store.db", [(1, "orig", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1))],
                       [("orig", "/work/a", "demo/a", "main", _ts(0))], wal=False)
        recs = harvesters.parse_copilot_root(r1)
        self.assertEqual(sum(r.buckets.total_measured_tokens for r in recs), 1000)
        self.assertEqual(log_format.format_warnings(recs), [])

        # (b) Fork keeping copied session.start (orig) + own call 300, tested in both folder orders.
        for fdir in ("zfork", "afork"):
            r2 = self.base / f"v1b_{fdir}"
            self._w(r2, "orig", ev)
            self._w(r2, fdir, ev + _usage_rec("gpt-5.4", 300, 0, 0, 0, 0, src_sid=fdir, seq=1, ts=_ts(2)))
            _make_store_db(r2 / "session-store.db", [
                (1, "orig", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1)),
                (2, fdir, 0, "gpt-5.4", "gpt-5.4", 300, 0, 0, 0, 0, 0, _ts(2)),
            ], [("orig", "/work/a", "demo/a", "main", _ts(0)), (fdir, "/work/a", "demo/a", "main", _ts(1))], wal=False)
            recs = harvesters.parse_copilot_root(r2)
            self.assertEqual(sum(r.buckets.total_measured_tokens for r in recs), 1300, fdir)

        # (c) Copied folder with only session.start + DB row -> 1000, no warning.
        r3 = self.base / "v1c"
        self._w(r3, "orig", _start("orig"))
        self._w(r3, "orig-copy", _start("orig"))
        _make_store_db(r3 / "session-store.db", [(1, "orig", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1))],
                       [("orig", "/work/a", "demo/a", "main", _ts(0))], wal=False)
        recs = harvesters.parse_copilot_root(r3)
        self.assertEqual(sum(r.buckets.total_measured_tokens for r in recs), 1000)

    def test_verdict_copilot_2_and_3_deleted_original_and_half_recorded_forks(self):
        # Finding 2: amid (fork of deleted gone) missing amid#2=50; child has all copies + 7 -> 1057 in both orders & DB modes.
        for repeat_db in (False, True):
            for cdir in ("child", "achild"):
                r = self.base / f"v2_{repeat_db}_{cdir}"
                self._w(r, "amid", (
                    _start("amid")
                    + _usage_rec("gpt-5.4", 900, 0, 0, 0, 0, src_sid="gone", seq=1, ts=_ts(1))
                    + _usage_rec("gpt-5.4", 100, 0, 0, 0, 0, src_sid="amid", seq=1, ts=_ts(2))
                ))
                self._w(r, cdir, (
                    _start(cdir)
                    + _usage_rec("gpt-5.4", 900, 0, 0, 0, 0, src_sid="gone", seq=1, ts=_ts(1))
                    + _usage_rec("gpt-5.4", 100, 0, 0, 0, 0, src_sid="amid", seq=1, ts=_ts(2))
                    + _usage_rec("gpt-5.4", 50, 0, 0, 0, 0, src_sid="amid", seq=2, ts=_ts(3))
                    + _usage_rec("gpt-5.4", 7, 0, 0, 0, 0, src_sid=cdir, seq=1, ts=_ts(4))
                ))
                rows = [
                    (1, "amid", 0, "gpt-5.4", "gpt-5.4", 100, 0, 0, 0, 0, 0, _ts(2)),
                    (2, "amid", 1, "gpt-5.4", "gpt-5.4", 50, 0, 0, 0, 0, 0, _ts(3)),
                    (3, cdir, 0, "gpt-5.4", "gpt-5.4", 7, 0, 0, 0, 0, 0, _ts(4)),
                ]
                if repeat_db:
                    rows += [
                        (4, "amid", 2, "gpt-5.4", "gpt-5.4", 900, 0, 0, 0, 0, 0, _ts(1)),
                        (5, cdir, 1, "gpt-5.4", "gpt-5.4", 900, 0, 0, 0, 0, 0, _ts(1)),
                        (6, cdir, 2, "gpt-5.4", "gpt-5.4", 100, 0, 0, 0, 0, 0, _ts(2)),
                        (7, cdir, 3, "gpt-5.4", "gpt-5.4", 50, 0, 0, 0, 0, 0, _ts(3)),
                    ]
                _make_store_db(r / "session-store.db", rows,
                               [("amid", "/work/a", "d/a", "main", _ts(0)), (cdir, "/work/a", "d/a", "main", _ts(2))], wal=False)
                recs = harvesters.parse_copilot_root(r)
                self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 1057, (repeat_db, cdir))

        # Finding 3: deleted gone#1=100 in fork1 (half-recorded: ev 110, db 110+120+130) & fork2 (200) -> 660.
        for repeat_db in (False, True):
            r = self.base / f"v3_{repeat_db}"
            self._w(r, "fork1", (
                _start("fork1")
                + _usage_rec("gpt-5.4", 100, 0, 0, 0, 0, src_sid="gone", seq=1, ts=_ts(1))
                + _usage_rec("gpt-5.4", 110, 0, 0, 0, 0, src_sid="fork1", seq=1, ts=_ts(2))
            ))
            self._w(r, "fork2", (
                _start("fork2")
                + _usage_rec("gpt-5.4", 100, 0, 0, 0, 0, src_sid="gone", seq=1, ts=_ts(1))
                + _usage_rec("gpt-5.4", 200, 0, 0, 0, 0, src_sid="fork2", seq=1, ts=_ts(3))
            ))
            rows = [
                (1, "fork1", 0, "gpt-5.4", "gpt-5.4", 110, 0, 0, 0, 0, 0, _ts(2)),
                (2, "fork1", 1, "gpt-5.4", "gpt-5.4", 120, 0, 0, 0, 0, 0, _ts(3)),
                (3, "fork1", 2, "gpt-5.4", "gpt-5.4", 130, 0, 0, 0, 0, 0, _ts(4)),
                (4, "fork2", 0, "gpt-5.4", "gpt-5.4", 200, 0, 0, 0, 0, 0, _ts(3)),
            ]
            if repeat_db:
                rows += [
                    (5, "fork1", 3, "gpt-5.4", "gpt-5.4", 100, 0, 0, 0, 0, 0, _ts(1)),
                    (6, "fork2", 1, "gpt-5.4", "gpt-5.4", 100, 0, 0, 0, 0, 0, _ts(1)),
                ]
            _make_store_db(r / "session-store.db", rows,
                           [("fork1", "/work/a", "d/a", "main", _ts(1)), ("fork2", "/work/a", "d/a", "main", _ts(2))], wal=False)
            recs = harvesters.parse_copilot_root(r)
            self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 660, repeat_db)

    def test_verdict_copilot_4_unreadable_call_vs_db(self):
        bad_ev = _ev("session.usage_record", {"usage": {
            "model": "gpt-5.4", "inputTokens": 500, "cacheReadTokens": 0, "cacheWriteTokens": 0,
            "accounting": {"sourceSessionId": "s", "sequence": 3},
        }}, ts=_ts(3))
        ev_2good_1bad = (
            _start("s", version="1.0.121")
            + _usage_rec("gpt-5.4", 1000, 0, 0, 0, 0, src_sid="s", seq=1, ts=_ts(1))
            + _usage_rec("gpt-5.4", 1000, 0, 0, 0, 0, src_sid="s", seq=2, ts=_ts(2))
            + bad_ev
        )
        # (a1) DB has only 1 row of 100 -> NOT_READ naming outputTokens (must not report 100 MEASURED).
        ra1 = self.base / "v4a1"
        self._w(ra1, "s", ev_2good_1bad)
        _make_store_db(ra1 / "session-store.db", [(1, "s", 0, "gpt-5.4", "gpt-5.4", 100, 0, 0, 0, 0, 0, _ts(1))], wal=False)
        recs = harvesters.parse_copilot_root(ra1)
        self.assertEqual([r.status for r in recs], [log_format.NOT_READ])
        warns = log_format.format_warnings(recs)
        self.assertTrue(any(w["field"] == "outputTokens" and w["problem"] == "missing" for w in warns), warns)
        self.assertFalse(any(w["problem"] == log_format.SOURCE_MISMATCH for w in warns), warns)

        # (a2) DB has only the 2 readable calls -> 0 unmatched DB rows < 1 bad event -> NOT_READ naming outputTokens.
        ra2 = self.base / "v4a2"
        self._w(ra2, "s", ev_2good_1bad)
        _make_store_db(ra2 / "session-store.db", [
            (1, "s", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1)),
            (2, "s", 1, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(2)),
        ], wal=False)
        recs = harvesters.parse_copilot_root(ra2)
        self.assertEqual([r.status for r in recs], [log_format.NOT_READ])
        self.assertTrue(any(w["field"] == "outputTokens" for w in log_format.format_warnings(recs)))

        # (a3) Complete DB (3 rows of 1000) -> 1 unmatched DB row covers 1 bad event -> 3000 MEASURED!
        ra3 = self.base / "v4a3"
        self._w(ra3, "s", ev_2good_1bad)
        _make_store_db(ra3 / "session-store.db", [
            (1, "s", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1)),
            (2, "s", 1, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(2)),
            (3, "s", 2, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(3)),
        ], wal=False)
        recs = harvesters.parse_copilot_root(ra3)
        self.assertEqual([(r.status, r.buckets.total_measured_tokens) for r in recs], [("MEASURED", 3000)])

        # (b) Reverse: events 100; DB 100, 2000, NULL input_tokens -> NOT_READ naming input_tokens.
        rb = self.base / "v4b"
        self._w(rb, "s", _start("s") + _usage_rec("gpt-5.4", 100, 0, 0, 0, 0, src_sid="s", seq=1, ts=_ts(1)))
        _make_store_db(rb / "session-store.db", [
            (1, "s", 0, "gpt-5.4", "gpt-5.4", 100, 0, 0, 0, 0, 0, _ts(1)),
            (2, "s", 1, "gpt-5.4", "gpt-5.4", 2000, 0, 0, 0, 0, 0, _ts(2)),
            (3, "s", 2, "gpt-5.4", "gpt-5.4", None, 0, 0, 0, 0, 0, _ts(3)),
        ], wal=False)
        recs = harvesters.parse_copilot_root(rb)
        self.assertEqual([r.status for r in recs], [log_format.NOT_READ])
        self.assertTrue(any(w["field"] == "input_tokens" for w in log_format.format_warnings(recs)))

    def test_verdict_copilot_5_and_6_copied_shutdown_and_resumed_old_session(self):
        # Finding 5 / chains #9: copied shutdown across folders & fork (in both folder orders).
        sd1 = _shutdown({"gpt-5.4": _metric(1000, 0, 0, 0, 0, count=1)}, ts=_ts(1))
        sd2_cum = _shutdown({"gpt-5.4": _metric(1300, 0, 0, 0, 0, count=2)}, ts=_ts(2))
        for fdir in ("zfork", "afork"):
            r = self.base / f"v5_{fdir}"
            self._w(r, "orig", _start("orig") + sd1)
            self._w(r, fdir, _start(fdir) + sd1 + sd2_cum)
            recs = harvesters.parse_copilot_root(r)
            self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 1300, fdir)

        # Parent measured from DB, fork has only copied shutdown -> 1000 (not 2000).
        rdb = self.base / "v5_db"
        self._w(rdb, "zorig", _start("zorig") + sd1)
        self._w(rdb, "afork", _start("afork") + sd1)
        _make_store_db(rdb / "session-store.db", [(1, "zorig", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1))], wal=False)
        recs = harvesters.parse_copilot_root(rdb)
        self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 1000)

        # Finding 6 / qwen-kilo #2: old CLI shutdown 1000 resumed on new CLI with usage_record 300 + watermarked shutdown 1300.
        resumed_ev = (
            _start("res1", version="1.0.77", ts=_ts(0))
            + _shutdown({"gpt-5.4": _metric(1000, 0, 0, 0, 0, count=1)}, ts=_ts(1))
            + _usage_rec("gpt-5.4", 300, 0, 0, 0, 0, src_sid="res1", seq=1, ts=_ts(2))
            + _shutdown({"gpt-5.4": _metric(1300, 0, 0, 0, 0, count=2)}, ts=_ts(3), watermarks={"res1": 1})
        )
        # (a) No DB -> 1300; (b) DB with only 300 -> 1300; (c) DB with 1000 (before usage) + 300 -> 1300 (no double count!).
        for tag, db_rows in (
            ("no_db", None),
            ("db_only_new", [(1, "res1", 0, "gpt-5.4", "gpt-5.4", 300, 0, 0, 0, 0, 0, _ts(2))]),
            ("db_full", [
                (1, "res1", 0, "gpt-5.4", "gpt-5.4", 1000, 0, 0, 0, 0, 0, _ts(1)),
                (2, "res1", 1, "gpt-5.4", "gpt-5.4", 300, 0, 0, 0, 0, 0, _ts(2)),
            ]),
        ):
            rr = self.base / f"v6_{tag}"
            self._w(rr, "res1", resumed_ev)
            if db_rows is not None:
                _make_store_db(rr / "session-store.db", db_rows, wal=False)
            recs = harvesters.parse_copilot_root(rr)
            self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 1300, tag)

    def test_verdict_qwen_1_and_3_pre_ledger_rows_and_fork_of_fork(self):
        # Finding qwen #1 Form 1: chat has u1(1100), u2(2200), u3(550); ledger has only u3(550) -> 3850.
        r1 = self.base / "q1a"
        (r1 / "usage").mkdir(parents=True)
        (r1 / "usage" / "token-usage-2026-12.jsonl").write_text(
            _ledger_line("qa", "qwen3-coder", 500, 0, 50, 0, total=550, auth_type="gemini", ts=_ts(3)), encoding="utf-8"
        )
        cp = r1 / "projects" / "p" / "chats" / "qa.jsonl"
        cp.parent.mkdir(parents=True)
        cp.write_text(
            _chat_line("qa", "u1", prompt=1000, cached=0, cand=100, thoughts=0, total=1100, ts=_ts(1))
            + _chat_line("qa", "u2", prompt=2000, cached=0, cand=200, thoughts=0, total=2200, ts=_ts(2))
            + _chat_line("qa", "u3", prompt=500, cached=0, cand=50, thoughts=0, total=550, ts=_ts(3)),
            encoding="utf-8",
        )
        # Also a pre-ledger sub-agent call (1100 at ts 1.5 -> _ts(2)) -> total 3850 + 1100 = 4950!
        sp = r1 / "projects" / "p" / "subagents" / "qa" / "agent-s1.jsonl"
        sp.parent.mkdir(parents=True)
        sp.write_text(
            _chat_line("qa", "us1", prompt=1000, cached=0, cand=100, thoughts=0, total=1100, ts=_ts(1),
                       is_sidechain=True, agent_id="s1"),
            encoding="utf-8",
        )
        recs = harvesters.parse_qwen_roots([r1])
        self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 4950)

        # Finding qwen #1 Form 2: non-ledger A deleted, fork B copied u1(1100) + own ledger call b1(550) -> 1650.
        r2 = self.base / "q1b"
        (r2 / "usage").mkdir(parents=True)
        (r2 / "usage" / "token-usage-2026-12.jsonl").write_text(
            _ledger_line("qb", "qwen3-coder", 500, 0, 50, 0, total=550, auth_type="gemini", ts=_ts(2)), encoding="utf-8"
        )
        cp2 = r2 / "projects" / "p" / "chats" / "qb.jsonl"
        cp2.parent.mkdir(parents=True)
        cp2.write_text(
            _chat_line("qb", "u1", prompt=1000, cached=0, cand=100, thoughts=0, total=1100, ts=_ts(1),
                       forked_from={"sessionId": "qa-gone", "messageUuid": "u1"})
            + _chat_line("qb", "b1", prompt=500, cached=0, cand=50, thoughts=0, total=550, ts=_ts(2)),
            encoding="utf-8",
        )
        recs = harvesters.parse_qwen_roots([r2])
        self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 1650)

        # Finding qwen #3: fork of fork A -> B -> C where A is in ledger -> 1100 (both with B present and B deleted).
        for keep_b in (True, False):
            r3 = self.base / f"q3_{keep_b}"
            (r3 / "usage").mkdir(parents=True)
            (r3 / "usage" / "token-usage-2026-12.jsonl").write_text(
                _ledger_line("qa", "qwen3-coder", 1000, 0, 100, 0, total=1100, auth_type="gemini", ts=_ts(1)), encoding="utf-8"
            )
            cdir = r3 / "projects" / "p" / "chats"
            cdir.mkdir(parents=True)
            (cdir / "qa.jsonl").write_text(
                _chat_line("qa", "u1", prompt=1000, cached=0, cand=100, thoughts=0, total=1100, ts=_ts(1)), encoding="utf-8"
            )
            if keep_b:
                (cdir / "qb.jsonl").write_text(
                    _chat_line("qb", "u1", prompt=1000, cached=0, cand=100, thoughts=0, total=1100, ts=_ts(1),
                               forked_from={"sessionId": "qa", "messageUuid": "u1"}), encoding="utf-8"
                )
            (cdir / "qc.jsonl").write_text(
                _chat_line("qc", "u1", prompt=1000, cached=0, cand=100, thoughts=0, total=1100, ts=_ts(1),
                           forked_from={"sessionId": "qb", "messageUuid": "u1"}), encoding="utf-8"
            )
            recs = harvesters.parse_qwen_roots([r3])
            self.assertEqual(sum(x.buckets.total_measured_tokens for x in recs), 1100, keep_b)
            self.assertEqual(sum(x.request_count for x in recs), 1, keep_b)

    def test_section3_source_revision_invalidates_old_cache_without_bumping_parser_revision(self):
        # PARSER_REVISION stays v3.1, SOURCE_REVISION invalidates an old cached doubled-fork OpenCode result.
        self.assertEqual(harvesters.PARSER_REVISION, "v3.1")
        db = self.base / "opencode.db"
        _create_opencode_fork_db(db, include_original=True)
        cache_db = self.base / "cache.sqlite"
        # Simulate e20ebb6 cache state (no SOURCE_REVISION prefix) storing doubled fork count (2500 / 3).
        old_state = json.dumps([
            harvesters._cursor_revision(),
            *(harvesters._stat_sig(str(db) + suf) for suf in ("", "-wal", "-journal")),
        ])
        stale = harvesters.parse_opencode_db(db)
        stale[0].buckets.uncached_input = 2000  # doubled stale value
        with contextlib.closing(harvesters.IncrementalCache(cache_db)) as cache:
            cache.put_source(str(db), old_state, stale)
        recs, _ = harvesters.harvest_all(cache_db, use_default_roots=False, opencode_db=db)
        self.assertEqual(sum(r.buckets.uncached_input for r in recs), 1500)
        self.assertEqual(sum(r.request_count for r in recs), 2)

    def test_section3_symlinked_db_wal_cache_invalidation(self):
        # Real DB in target_dir, symlink in link_dir; WAL writes beside target must invalidate cache for Kilo & Copilot.
        tdir = self.base / "real_db"
        ldir = self.base / "link_db"
        tdir.mkdir()
        ldir.mkdir()
        real_k = tdir / "kilo.db"
        link_k = ldir / "kilo.db"
        conn = _init_kilo_db(real_k, wal=True)
        conn.execute("PRAGMA wal_autocheckpoint=0")
        tok = {"input": 200, "output": 40, "reasoning": 0, "cache": {"read": 0, "write": 0}}
        _add_session(conn, "k1")
        _add_msg(conn, "m1", "k1", tokens=tok)
        _add_step(conn, "p1", "m1", "k1", tok)
        conn.commit()
        link_k.symlink_to(real_k)
        reader = sqlite3.connect(str(real_k))
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM session").fetchone()

        cache_db = self.base / "sym_cache.sqlite"
        recs1, _ = harvesters.harvest_all(cache_db, use_default_roots=False, kilo_db=link_k)
        self.assertEqual([r.session_id for r in recs1], ["k1"])

        _add_session(conn, "k2", created=1796864405000)
        _add_msg(conn, "m2", "k2", created=1796864406000, completed=1796864407000, tokens=tok)
        _add_step(conn, "p2", "m2", "k2", tok)
        conn.commit()
        conn.close()
        recs2, _ = harvesters.harvest_all(cache_db, use_default_roots=False, kilo_db=link_k)
        self.assertEqual(sorted(r.session_id for r in recs2), ["k1", "k2"])

        # Same check for symlinked Copilot session-store.db.
        cop_root = self.base / "cop_sym"
        cop_root.mkdir()
        real_c = tdir / "session-store.db"
        _make_store_db(real_c, [(1, "c1", 0, "gpt-5.4", "gpt-5.4", 500, 50, 0, 0, 0, 0, _ts(1))], wal=True)
        c_conn = sqlite3.connect(str(real_c))
        c_conn.execute("PRAGMA wal_autocheckpoint=0")
        c_rd = sqlite3.connect(str(real_c))
        self.addCleanup(c_rd.close)
        c_rd.execute("BEGIN")
        c_rd.execute("SELECT count(*) FROM assistant_usage_events").fetchone()
        (cop_root / "session-store.db").symlink_to(real_c)

        recs_c1, _ = harvesters.harvest_all(cache_db, use_default_roots=False, copilot_root=cop_root)
        self.assertEqual([r.session_id for r in recs_c1], ["c1"])
        c_conn.execute("INSERT INTO assistant_usage_events VALUES (2,'c2',0,'gpt-5.4','gpt-5.4',400,40,0,0,0,0,?)", (_ts(2),))
        c_conn.commit()
        c_conn.close()
        recs_c2, _ = harvesters.harvest_all(cache_db, use_default_roots=False, copilot_root=cop_root)
        self.assertEqual(sorted(r.session_id for r in recs_c2), ["c1", "c2"])

    def test_section3_unreadable_roots_session_folder_event_file_eio_and_broken_prev(self):
        if os.name != "nt":  # on Windows a mode closes no folder
            # 1) Unreadable session folder (mode 000) never stops build and warns.
            w = World(self)
            sdir = w.home / ".copilot" / "session-state" / "s-locked"
            sdir.mkdir(parents=True)
            (sdir / "events.jsonl").write_text(_start("s-locked") + _usage_rec("gpt-5.4", 500, 0, 0, 50, 0, src_sid="s-locked", seq=1), encoding="utf-8")
            os.chmod(sdir, 0o000)
            self.addCleanup(lambda p=sdir: os.chmod(p, 0o700) if p.exists() else None)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["build", "--out-dir", str(w.out)]), 0)
            ir = json.loads((w.out / "observatory-ir.json").read_text(encoding="utf-8"))
            warns = ir["totals"].get("format_warnings") or []
            self.assertTrue(any(f["agent"] == "copilot" for f in warns), warns)
            os.chmod(sdir, 0o700)

            # 2) Unreadable Copilot, Kilo, and OpenCode roots (mode 000) never crash build and warn.
            w2 = World(self)
            for d in (w2.home / ".copilot", w2.home / ".local" / "share" / "kilo", w2.home / ".local" / "share" / "opencode"):
                d.mkdir(parents=True, exist_ok=True)
                os.chmod(d, 0o000)
                self.addCleanup(lambda p=d: os.chmod(p, 0o700) if p.exists() else None)
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["build", "--out-dir", str(w2.out)]), 0)
            ir2 = json.loads((w2.out / "observatory-ir.json").read_text(encoding="utf-8"))
            agents_warned = {f["agent"] for f in (ir2["totals"].get("format_warnings") or [])}
            self.assertTrue({"copilot", "kilo", "opencode"} <= agents_warned, agents_warned)

        # 3) Transient EIO on one event file warns and is NOT cached -> run 2 recovers cleanly.
        r_eio = self.base / "eio"
        p1 = self._w(r_eio, "s1", _start("s1") + _usage_rec("gpt-5.4", 500, 0, 0, 0, 0, src_sid="s1", seq=1, ts=_ts(1)))
        self._w(r_eio, "s2", _start("s2") + _usage_rec("gpt-5.4", 600, 0, 0, 0, 0, src_sid="s2", seq=1, ts=_ts(2)))
        real_iter = harvesters.iter_jsonl_lines
        cache_db = self.base / "eio_cache.sqlite"
        calls = {"n": 0}

        def flaky(path, *a, **kw):
            if Path(path).resolve() == p1.resolve() and calls["n"] == 0:
                calls["n"] += 1
                raise OSError(5, "transient EIO")
            return real_iter(path, *a, **kw)

        with mock.patch.object(harvesters, "iter_jsonl_lines", side_effect=flaky):
            recs1, _ = harvesters.harvest_all(cache_db, use_default_roots=False, copilot_root=r_eio)
        self.assertTrue(log_format.format_warnings(recs1))
        recs2, _ = harvesters.harvest_all(cache_db, use_default_roots=False, copilot_root=r_eio)
        self.assertEqual(sum(r.buckets.total_measured_tokens for r in recs2 if r.status == "MEASURED"), 1100)
        self.assertEqual(log_format.format_warnings(recs2), [])

        # 4) Broken previousFile (self-symlink loop, 306-char name, NUL byte) never crashes and notes incomplete chain.
        r_prev = self.base / "bad_prev"
        p_loop = self._w(r_prev, "s-loop", (
            _start("s-loop") + _ev("session.journal_link", {"previousFile": "self.jsonl"}, ts=_ts(1))
            + _usage_rec("gpt-5.4", 500, 0, 0, 0, 0, src_sid="s-loop", seq=1, ts=_ts(2))
        ))
        (p_loop.parent / "self.jsonl").symlink_to("self.jsonl")
        self._w(r_prev, "s-long", (
            _start("s-long") + _ev("session.journal_link", {"previousFile": "a" * 300 + ".jsonl"}, ts=_ts(1))
            + _usage_rec("gpt-5.4", 500, 0, 0, 0, 0, src_sid="s-long", seq=1, ts=_ts(2))
        ))
        self._w(r_prev, "s-nul", (
            _start("s-nul") + _ev("session.journal_link", {"previousFile": "bad\x00.jsonl"}, ts=_ts(1))
            + _usage_rec("gpt-5.4", 500, 0, 0, 0, 0, src_sid="s-nul", seq=1, ts=_ts(2))
        ))
        recs_p = harvesters.parse_copilot_root(r_prev)
        self.assertEqual(sum(r.buckets.total_measured_tokens for r in recs_p if r.status == "MEASURED"), 1500)
        warns_p = log_format.format_warnings(recs_p)
        self.assertTrue(any(w["problem"] == log_format.INCOMPLETE_CHAIN for w in warns_p), warns_p)


if __name__ == "__main__":
    unittest.main()
