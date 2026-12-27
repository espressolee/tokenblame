"""Normalized SQLite analytical store (`observatory.sqlite`) for sub-10ms queries."""
from __future__ import annotations

from bisect import bisect_left
from contextlib import closing
import hashlib
import json
import marshal
import os
from pathlib import Path
import sqlite3
from typing import Any, Optional

from tokenblame.fsutil import open_private_file, refuse_side_links, sqlite_uri, utf8
from tokenblame.observations import encode_order, model_pair, order_digest, tool_category
from tokenblame.redact import _public_tool_name
from tokenblame.schema import SessionRecord


def migrate_observations(conn: sqlite3.Connection) -> None:
    """Add nullable evidence to an existing store. Caller owns the transaction."""
    columns = {
        "sessions_fact": {"tool_order": "TEXT", "tool_order_digest": "TEXT", "first_test_turn": "INTEGER",
                          "session_model_id": "TEXT"},
        "commits_fact": {"surviving_lines": "INTEGER", "survival_snapshot": "TEXT", "rounds_to_merge": "INTEGER",
                         "rounds_reason": "TEXT DEFAULT 'missing_metadata'", "git_trailer_model": "TEXT"},
    }
    for table, fields in columns.items():
        old = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, definition in fields.items():
            if name not in old:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
    conn.execute("CREATE TABLE IF NOT EXISTS model_mapping (session_model_id TEXT PRIMARY KEY, "
                 "git_trailer_model TEXT UNIQUE NOT NULL)")
    _index_models(conn)


def _index_models(conn: sqlite3.Connection) -> None:
    for (model,) in conn.execute("SELECT DISTINCT model FROM sessions_fact WHERE session_model_id IS NULL").fetchall():
        pair = model_pair(model or "")
        if pair:
            conn.execute("INSERT OR IGNORE INTO model_mapping VALUES (?, ?)", pair)
            conn.execute("UPDATE sessions_fact SET session_model_id=? WHERE model=? AND session_model_id IS NULL",
                         (pair[0], model))
    for (model,) in conn.execute("SELECT DISTINCT git_trailer_model FROM commits_fact WHERE git_trailer_model IS NOT NULL"):
        pair = model_pair(model)
        if pair:
            conn.execute("INSERT OR IGNORE INTO model_mapping VALUES (?, ?)", pair)


def query_observations(db_path: Path, shareable: bool) -> Optional[dict]:
    """Read a single snapshot, including legacy stores, without running a build or modifying facts."""
    if not db_path.is_file():
        return None
    refuse_side_links(db_path)
    try:
        with closing(sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            return observation_rows(conn, shareable)
    except (sqlite3.Error, TypeError, ValueError):
        return None


def observation_rows(conn: sqlite3.Connection, shareable: bool) -> dict:
    """Output only fixed labels, canonical model pairs, integers and zero-based commit indices."""
    def select(table: str, fields: str):
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        names = ", ".join(k if k in cols else "NULL" for k in fields.split())
        return conn.execute(f"SELECT {names} FROM {table} ORDER BY rowid")

    sessions, commits = [], []
    models, index = {}, {}
    for oid, lines, count, reason, model in select(
            "commits_fact", "oid surviving_lines rounds_to_merge rounds_reason git_trailer_model"):
        index[oid] = len(commits)
        pair = model_pair(model or "")
        if pair:
            models[pair[0]] = pair[1]
        if reason not in ("ambiguous_metadata", "invalid_metadata"):
            reason = "missing_metadata"
        measured = type(count) is int and count >= 0
        commits.append({"surviving_lines": lines if type(lines) is int else None,
                        "rounds_to_merge": count if measured else None,
                        "rounds_reason": None if measured else reason,
                        "git_trailer_model": pair[1] if pair else None})
    for raw, first, model, session in select("sessions_fact", "tool_order first_test_turn model session_json"):
        order = json.loads(raw) if raw else None
        if isinstance(order, list) and all(isinstance(turn, list) for turn in order):
            order = [[tool_category(v) if shareable else _public_tool_name(v) or "custom" for v in turn]
                     for turn in order]
        else:
            order = None
        pair = model_pair(model or "")
        if pair:
            models[pair[0]] = pair[1]
        linked = (json.loads(session) or {}).get("linked_oids") if session else []
        sessions.append({
            "tool_order": order, "tool_order_digest": order_digest(order) if order is not None else None,
            "first_test_turn": first if type(first) is int and 1 <= first <= len(order or []) else None,
            "session_model_id": pair[0] if pair else None,
            "commit_indices": [index[oid] for oid in linked or [] if oid in index],
        })
    return {"sessions": sessions, "commits": commits, "model_mapping": models}


_IDX_GAP = 1 << 20
_ROW_REVISION = 1  # bump when a sessions_fact column is computed differently from the same session


def _place_rows(old: list[tuple[int, bytes]], new: list[bytes]) -> Optional[list[tuple[int, bool]]]:
    """(idx, already stored) for each new row so that `ORDER BY idx` gives the new order, keeping the longest run of
    stored rows that is already in order. None: no room between two kept rows, write everything."""
    where: dict[bytes, list[int]] = {}
    for idx, dig in reversed(old):
        where.setdefault(dig, []).append(idx)
    cand = [(where[d].pop() if where.get(d) else None) for d in new]
    tails: list[int] = []       # longest increasing run of stored idx values
    tail_at: list[int] = []
    prev: dict[int, int] = {}
    for i, idx in enumerate(cand):
        if idx is None:
            continue
        k = bisect_left(tails, idx)
        if k:
            prev[i] = tail_at[k - 1]
        tails[k:k + 1], tail_at[k:k + 1] = [idx], [i]
    kept: set[int] = set()
    at: Optional[int] = tail_at[-1] if tail_at else None
    while at is not None:
        kept.add(at)
        at = prev.get(at)
    out: list[tuple[int, bool]] = []
    lo, gap = 0, []
    for i in range(len(new) + 1):
        if i < len(new) and i not in kept:
            gap.append(i)
            continue
        hi = cand[i] if i < len(new) else lo + (len(gap) + 1) * _IDX_GAP
        step = (hi - lo) // (len(gap) + 1)
        if step < 1:
            return None
        out += [(lo + step * (n + 1), False) for n in range(len(gap))]
        gap = []
        if i < len(new):
            out.append((hi, True))
            lo = hi
    return out


def write_observatory_store(
    db_path: Path,
    ir: dict[str, Any],
    sessions: list[SessionRecord],
    commits: list[dict[str, Any]],
    outcomes: list[dict[str, Any]],
) -> None:
    """Persist normalized indexed fact tables in a single fast SQLite transaction."""
    # Create/verify the file 0600 BEFORE sqlite touches it; a symlink/hardlink is refused.
    os.close(open_private_file(db_path, os.O_RDWR))
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(
            """
            BEGIN IMMEDIATE;

            CREATE TABLE IF NOT EXISTS meta_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions_fact (
                idx INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                speed_tier TEXT NOT NULL,
                status TEXT NOT NULL,
                bucket_fidelity TEXT NOT NULL,
                day TEXT NOT NULL,
                lane TEXT NOT NULL,
                repo_name TEXT NOT NULL,
                cwd TEXT NOT NULL,
                attribution TEXT NOT NULL,
                causality_tier TEXT NOT NULL,
                outcome_durability TEXT NOT NULL,
                request_count INTEGER NOT NULL,
                fresh_input INTEGER NOT NULL,
                cached_read INTEGER NOT NULL,
                generated_output INTEGER NOT NULL,
                reasoning_output INTEGER NOT NULL,
                cost_usd REAL,
                forensics_json TEXT,
                uncached_input INTEGER,
                cache_write INTEGER,
                session_json TEXT
            );

            CREATE TABLE IF NOT EXISTS commits_fact (
                oid TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                lanes_csv TEXT NOT NULL,
                repos_csv TEXT NOT NULL,
                reverted_by TEXT NOT NULL,
                subject TEXT NOT NULL,
                diff_bytes INTEGER
            );

            CREATE TABLE IF NOT EXISTS outcomes_fact (
                episode_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                line TEXT NOT NULL,
                kind TEXT NOT NULL,
                oracle TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_sess_day ON sessions_fact(day);
            CREATE INDEX IF NOT EXISTS idx_sess_model ON sessions_fact(provider, model);
            CREATE INDEX IF NOT EXISTS idx_sess_attr ON sessions_fact(attribution);
            CREATE INDEX IF NOT EXISTS idx_comm_day ON commits_fact(day);
            CREATE INDEX IF NOT EXISTS idx_out_day ON outcomes_fact(day);
            """
        )
        # A build refreshes the snapshot atomically. Migration alone never clears facts.
        for table in ("meta_kv", "commits_fact", "outcomes_fact"):
            conn.execute(f"DELETE FROM {table}")
        # Session rows are large and mostly unchanged: a row stays when the digest of what it was made from is the
        # same. The digests count only while they describe exactly the rows present (another version of this tool,
        # or a hand edit that adds or removes rows, does not maintain them).
        conn.execute("CREATE TABLE IF NOT EXISTS sessions_digest (idx INTEGER PRIMARY KEY, digest BLOB NOT NULL)")
        stored = conn.execute("SELECT idx, digest FROM sessions_digest ORDER BY idx").fetchall()
        if [r[0] for r in stored] != [r[0] for r in conn.execute("SELECT idx FROM sessions_fact ORDER BY idx")]:
            stored = []
        for table, fields in (("sessions_fact", {"uncached_input": "INTEGER", "cache_write": "INTEGER",
                                                 "session_json": "TEXT", "forensics_json": "TEXT"}),
                              ("commits_fact", {"diff_bytes": "INTEGER"})):
            old = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, definition in fields.items():
                if name not in old:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        migrate_observations(conn)

        conn.executemany(
            "INSERT INTO meta_kv (key, value) VALUES (?, ?)",
            [
                ("schema", str(ir.get("schema", ""))),
                ("generated_at", str(ir.get("generated_at", ""))),
                ("totals_json", json.dumps(ir.get("totals", {}), allow_nan=False)),
                ("models_json", json.dumps(ir.get("models", []), allow_nan=False)),
                ("futile_burn_json", json.dumps(ir.get("futile_burn", []), allow_nan=False)),
                ("surviving_efficiency_json", json.dumps(ir.get("surviving_efficiency", {}), allow_nan=False)),
                ("bloat_json", json.dumps(ir.get("bloat", {}), allow_nan=False)),
            ],
        )

        columns = [r[1] for r in conn.execute("PRAGMA table_info(sessions_fact)")]
        kept = [s for s in sessions if s.status == "MEASURED" and s.bucket_fidelity == "4_bucket"]
        dicts = [s.to_dict() for s in kept]
        digests = [hashlib.sha256(marshal.dumps((_ROW_REVISION, columns, d, s.session_cost_usd()), 2)).digest()
                   for s, d in zip(kept, dicts)]
        placed = _place_rows(stored, digests)
        if placed is None:
            placed = [((i + 1) * _IDX_GAP, False) for i in range(len(digests))]
        stay = {idx for idx, same in placed if same}
        gone = [(idx,) for (idx,) in conn.execute("SELECT idx FROM sessions_fact").fetchall() if idx not in stay]
        conn.executemany("DELETE FROM sessions_fact WHERE idx = ?", gone)
        conn.executemany("DELETE FROM sessions_digest WHERE idx = ?", gone)
        conn.executemany("INSERT INTO sessions_digest VALUES (?, ?)",
                         [(idx, dig) for (idx, same), dig in zip(placed, digests) if not same])

        sess_rows = []
        for s, d, (idx, same) in zip(kept, dicts, placed):
            if same:
                continue
            cost = s.session_cost_usd()
            fx = s.forensics or {}
            order = fx.get("tool_order")
            sess_rows.append(tuple(utf8(v) if type(v) is str else v for v in (
                idx,
                s.session_id,
                s.provider,
                s.model,
                s.speed_tier,
                s.status,
                s.bucket_fidelity,
                s.day,
                s.lane or "",
                s.repo_name or "",
                s.cwd or "",
                s.attribution,
                s.causality_tier,
                s.outcome_durability,
                s.request_count,
                s.buckets.fresh_input,
                s.buckets.cached_read,
                s.buckets.generated_output,
                s.buckets.reasoning_output,
                round(cost, 4) if cost is not None else None,
                json.dumps(s.forensics, allow_nan=False) if s.forensics else None,
                s.buckets.uncached_input,  # fresh_input = uncached_input + cache_write, kept for old readers
                s.buckets.cache_write,
                json.dumps(d, allow_nan=False),   # the full IR row, so window queries can recompute telemetry/columns
                encode_order(order) if order is not None else None,
                order_digest(order) if order is not None else None,
                fx.get("first_test_turn"),
            )))
        conn.executemany(
            """
            INSERT INTO sessions_fact (
                idx, session_id, provider, model, speed_tier, status, bucket_fidelity,
                day, lane, repo_name, cwd, attribution, causality_tier, outcome_durability,
                request_count, fresh_input, cached_read, generated_output, reasoning_output,
                cost_usd, forensics_json, uncached_input, cache_write, session_json,
                tool_order, tool_order_digest, first_test_turn
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            sess_rows,
        )

        comm_rows = [
            (
                c["oid"],
                c.get("day") or "unknown",
                ",".join(c.get("lanes") or []),
                utf8(",".join(c.get("repos") or [])),
                str(c.get("reverted_by") or ""),
                utf8(str(c.get("subject") or "")),
                c.get("diff_bytes"),
                c.get("surviving_lines"), c.get("survival_snapshot"), c.get("rounds_to_merge"),
                (c.get("rounds_reason") or "missing_metadata") if c.get("rounds_to_merge") is None else None,
                c.get("git_trailer_model"),
            )
            for c in commits
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO commits_fact (oid, day, lanes_csv, repos_csv, reverted_by, subject, diff_bytes, "
            "surviving_lines, survival_snapshot, rounds_to_merge, rounds_reason, git_trailer_model) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            comm_rows,
        )

        out_rows = [
            (
                str(ep.get("episode_id") or ""),
                str(ep.get("day") or "unknown"),
                str(ep.get("line") or ""),
                str(ep.get("kind") or "episode"),
                str(ep.get("oracle") or "none"),
            )
            for ep in outcomes
            if ep.get("episode_id")
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO outcomes_fact (episode_id, day, line, kind, oracle) VALUES (?, ?, ?, ?, ?)",
            out_rows,
        )

        _index_models(conn)
        conn.commit()
    finally:
        conn.close()

    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass


def query_summary_from_store(
    db_path: Path,
    html_path: Path,
    days: Optional[int] = None,
    cutoff_day: Optional[str] = None,
    lane: Optional[str] = None,
    model_filter: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Query `observatory.sqlite` directly in <10ms without loading multi-MB JSON into RAM."""
    if not db_path.is_file():
        return None
    refuse_side_links(db_path)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        meta = dict(conn.execute("SELECT key, value FROM meta_kv").fetchall())
        if "generated_at" not in meta:
            return None

        if cutoff_day is None and not lane and not model_filter:
            totals = json.loads(meta.get("totals_json", "{}"))
            if conn.execute("SELECT COUNT(cost_usd) FROM sessions_fact").fetchone()[0] == 0:
                totals["api_equiv_cost_usd"] = None  # no priced session: unmeasured, not $0.00
            models = json.loads(meta.get("models_json", "[]"))
            burns = json.loads(meta.get("futile_burn_json", "[]"))
            surv_eff = json.loads(meta["surviving_efficiency_json"]) if "surviving_efficiency_json" in meta else None
            out_all = {
                "generated_at": meta["generated_at"],
                "window": "all_time",
                "totals": totals,
                "top_models": models[:8],
                "top_high_burn_no_commit": [
                    {
                        "day": b["day"],
                        "model": b["model"],
                        "repo": b.get("repo_name") or b.get("lane"),
                        "generated_output": b["buckets"]["generated_output"],
                        "fresh_input": b["buckets"]["fresh_input"],
                        "cost_usd": b.get("api_equiv_cost_usd"),
                        "loop_warning": (b.get("forensics") or {}).get("loop_warning"),
                    }
                    for b in burns[:5]
                ],
                "html_path": str(html_path),
            }
            if surv_eff is not None:
                out_all["surviving_efficiency"] = surv_eff
            return out_all

        s_clauses = ["day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"]
        s_params: list[Any] = []
        if cutoff_day:
            s_clauses.append("day >= ?")
            s_params.append(cutoff_day)
        if lane:
            s_clauses.append("LOWER(lane || ' ' || repo_name || ' ' || cwd) LIKE ?")
            s_params.append(f"%{lane.lower()}%")
        if model_filter:
            s_clauses.append("LOWER(model) LIKE ?")
            s_params.append(f"%{model_filter.lower()}%")
        s_where = " AND ".join(s_clauses)

        row = conn.execute(
            f"""
            SELECT COUNT(*), COALESCE(SUM(generated_output), 0), COALESCE(SUM(fresh_input), 0),
                   COALESCE(SUM(cached_read), 0), SUM(cost_usd)
            FROM sessions_fact WHERE {s_where}
            """,
            s_params,
        ).fetchone()
        tot_sess, tot_out, tot_fresh, tot_cache, tot_cost = row

        c_clauses = ["day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"]
        c_params: list[Any] = []
        if cutoff_day:
            c_clauses.append("day >= ?")
            c_params.append(cutoff_day)
        if lane:
            c_clauses.append("LOWER(lanes_csv || ',' || repos_csv) LIKE ?")
            c_params.append(f"%{lane.lower()}%")
        tot_comm = conn.execute(
            f"SELECT COUNT(*) FROM commits_fact WHERE {' AND '.join(c_clauses)}",
            c_params,
        ).fetchone()[0]

        o_clauses = ["day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'"]
        o_params: list[Any] = []
        if cutoff_day:
            o_clauses.append("day >= ?")
            o_params.append(cutoff_day)
        if lane:
            o_clauses.append("LOWER(line) LIKE ?")
            o_params.append(f"%{lane.lower()}%")
        tot_ep = conn.execute(
            f"SELECT COUNT(*) FROM outcomes_fact WHERE {' AND '.join(o_clauses)}",
            o_params,
        ).fetchone()[0]

        m_rows = conn.execute(
            f"""
            SELECT provider, model, COUNT(*) AS sess, SUM(generated_output) AS gout,
                   SUM(fresh_input) AS fin, SUM(cached_read) AS crd, SUM(cost_usd) AS cusd
            FROM sessions_fact
            WHERE {s_where}
            GROUP BY provider, model
            ORDER BY gout DESC
            LIMIT 8
            """,
            s_params,
        ).fetchall()
        top_models = [
            {
                "provider": r[0],
                "model": r[1],
                "sessions": r[2],
                "generated_output": r[3],
                "fresh_input": r[4],
                "cached_read": r[5],
                "api_equiv_cost_usd": round(float(r[6]), 2) if r[6] is not None else None,
            }
            for r in m_rows
        ]

        b_rows = conn.execute(
            f"""
            SELECT day, model, repo_name, lane, generated_output, cost_usd, forensics_json
            FROM sessions_fact
            WHERE {s_where} AND attribution = 'HIGH_BURN_NO_COMMIT'
            ORDER BY generated_output DESC
            LIMIT 5
            """,
            s_params,
        ).fetchall()
        burns = []
        for d_s, mod_s, rname, lname, gout, cusd, fjson in b_rows:
            fx = json.loads(fjson) if fjson else {}
            burns.append({
                "day": d_s,
                "model": mod_s,
                "repo": rname or lname,
                "generated_output": gout,
                "cost_usd": round(float(cusd), 2) if cusd is not None else None,
                "loop_warning": fx.get("loop_warning"),
            })

        surv_eff = json.loads(meta["surviving_efficiency_json"]) if "surviving_efficiency_json" in meta else None
        out_filt = {
            "generated_at": meta["generated_at"],
            "window": f"last_{days}_days" if days else "filtered",
            "filters": {"days": days, "lane": lane, "model": model_filter},
            "query_engine": "sqlite_indexed",
            "totals": {
                "sessions": tot_sess,
                "commits": tot_comm,
                "outcomes": tot_ep,
                "generated_output": tot_out,
                "fresh_input": tot_fresh,
                "cached_read": tot_cache,
                "api_equiv_cost_usd": round(float(tot_cost), 2) if tot_cost is not None else None,
            },
            "top_models": top_models,
            "top_high_burn_no_commit": burns,
            "html_path": str(html_path),
        }
        if surv_eff is not None:
            out_filt["surviving_efficiency"] = surv_eff
        return out_filt
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def _one_row(out_dir: Path, sql: str) -> Optional[tuple]:
    """For a check beside the work of a command: one row of the store, None if there is no report at all. It raises when
    the store cannot answer for the report: missing, older, damaged, or with a linked side file."""
    db, report = Path(out_dir) / "observatory.sqlite", Path(out_dir) / "observatory-ir.json"
    if report.is_file():
        if db.stat().st_mtime < report.stat().st_mtime:
            raise ValueError("the store is older than the report")
    elif not db.is_file():
        return None
    refuse_side_links(db)
    with closing(sqlite3.connect(sqlite_uri(db, "mode=ro"), uri=True)) as conn:
        return conn.execute(sql).fetchone()


def undated_records(out_dir: Path) -> dict[str, int]:
    """The measured records under no day, because their log has no readable time: they are in no window of days."""
    records, tokens = _one_row(out_dir, "SELECT COUNT(*), SUM(fresh_input + cached_read + generated_output) FROM sessions_fact "
                               "WHERE day NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'") or (0, 0)
    return {"records": records, "tokens": tokens or 0} if records else {}


def stored_format_warnings(out_dir: Path) -> list[dict[str, Any]]:
    row = _one_row(out_dir, "SELECT value FROM meta_kv WHERE key = 'totals_json'")
    return (json.loads(row[0]).get("format_warnings") or []) if row else []


def query_window_rows(
    db_path: Path,
    cutoff_day: Optional[str] = None,
    lane: Optional[str] = None,
    model_filter: Optional[str] = None,
) -> Optional[list[dict[str, Any]]]:
    """Every session row of the summary window (decoded `session_json`); None for a store built before v2.3."""
    if not Path(db_path).is_file():
        return None
    refuse_side_links(db_path)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions_fact)")}
        if "session_json" not in cols:
            return None
        clauses = ["day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'", "session_json IS NOT NULL"]
        params: list[Any] = []
        if cutoff_day:
            clauses.append("day >= ?")
            params.append(cutoff_day)
        if lane:
            clauses.append("LOWER(lane || ' ' || repo_name || ' ' || cwd) LIKE ?")
            params.append(f"%{lane.lower()}%")
        if model_filter:
            clauses.append("LOWER(model) LIKE ?")
            params.append(f"%{model_filter.lower()}%")
        return [json.loads(r[0]) for r in
                conn.execute("SELECT session_json FROM sessions_fact WHERE " + " AND ".join(clauses), params)]
    except (sqlite3.Error, ValueError, TypeError):
        return None
    finally:
        if conn is not None:
            conn.close()


def query_commit_columns(db_path: Path) -> Optional[tuple[dict[str, int], list[dict[str, Any]]]]:
    """({oid: diff_bytes}, all commits as {oid, subject, repos, day}); None for an unreadable store.
    A store built before v2.3 has no diff_bytes column and yields an empty map."""
    if not Path(db_path).is_file():
        return None
    refuse_side_links(db_path)
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(commits_fact)")}
        has_bytes = "diff_bytes" in cols
        sel = "oid, subject, repos_csv, day" + (", diff_bytes" if has_bytes else "")
        extra = [k for k in ("surviving_lines", "survival_snapshot", "rounds_to_merge", "rounds_reason",
                              "git_trailer_model") if k in cols]
        sel += "".join(", " + name for name in extra)
        diff: dict[str, int] = {}
        commits: list[dict[str, Any]] = []
        for row in conn.execute(f"SELECT {sel} FROM commits_fact"):
            commits.append({"oid": row[0], "subject": row[1], "repos": [r for r in (row[2] or "").split(",") if r],
                            "day": row[3], **dict(zip(extra, row[4 + int(has_bytes):]))})
            if has_bytes and row[4] is not None:
                diff[row[0]] = int(row[4])
        return diff, commits
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
