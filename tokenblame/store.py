"""Normalized SQLite analytical store (`observatory.sqlite`) for sub-10ms queries."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Optional

from tokenblame.fsutil import open_private_file
from tokenblame.schema import SessionRecord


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
            DROP TABLE IF EXISTS meta_kv;
            DROP TABLE IF EXISTS sessions_fact;
            DROP TABLE IF EXISTS commits_fact;
            DROP TABLE IF EXISTS outcomes_fact;

            CREATE TABLE meta_kv (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE sessions_fact (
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

            CREATE TABLE commits_fact (
                oid TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                lanes_csv TEXT NOT NULL,
                repos_csv TEXT NOT NULL,
                reverted_by TEXT NOT NULL,
                subject TEXT NOT NULL,
                diff_bytes INTEGER
            );

            CREATE TABLE outcomes_fact (
                episode_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                line TEXT NOT NULL,
                kind TEXT NOT NULL,
                oracle TEXT NOT NULL
            );
            """
        )

        conn.executemany(
            "INSERT INTO meta_kv (key, value) VALUES (?, ?)",
            [
                ("schema", str(ir.get("schema", ""))),
                ("generated_at", str(ir.get("generated_at", ""))),
                ("totals_json", json.dumps(ir.get("totals", {}))),
                ("models_json", json.dumps(ir.get("models", []))),
                ("futile_burn_json", json.dumps(ir.get("futile_burn", []))),
                ("surviving_efficiency_json", json.dumps(ir.get("surviving_efficiency", {}))),
                ("bloat_json", json.dumps(ir.get("bloat", {}))),
            ],
        )

        sess_rows = []
        for s in sessions:
            if s.status != "MEASURED" or s.bucket_fidelity != "4_bucket":
                continue
            cost = s.buckets.estimate_cost_usd(s.model, speed_tier=s.speed_tier)
            if cost is None and s.imported_cost_usd is not None:
                cost = s.imported_cost_usd
            sess_rows.append((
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
                json.dumps(s.forensics) if s.forensics else None,
                s.buckets.uncached_input,  # fresh_input = uncached_input + cache_write, kept for old readers
                s.buckets.cache_write,
                json.dumps(s.to_dict()),   # the full IR row, so window queries can recompute telemetry/columns
            ))
        conn.executemany(
            """
            INSERT INTO sessions_fact (
                session_id, provider, model, speed_tier, status, bucket_fidelity,
                day, lane, repo_name, cwd, attribution, causality_tier, outcome_durability,
                request_count, fresh_input, cached_read, generated_output, reasoning_output,
                cost_usd, forensics_json, uncached_input, cache_write, session_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            sess_rows,
        )

        comm_rows = [
            (
                c["oid"],
                c.get("day") or "unknown",
                ",".join(c.get("lanes") or []),
                ",".join(c.get("repos") or []),
                str(c.get("reverted_by") or ""),
                str(c.get("subject") or ""),
                c.get("diff_bytes"),
            )
            for c in commits
        ]
        conn.executemany(
            "INSERT OR REPLACE INTO commits_fact (oid, day, lanes_csv, repos_csv, reverted_by, subject, diff_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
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

        conn.executescript(
            """
            CREATE INDEX idx_sess_day ON sessions_fact(day);
            CREATE INDEX idx_sess_model ON sessions_fact(provider, model);
            CREATE INDEX idx_sess_attr ON sessions_fact(attribution);
            CREATE INDEX idx_comm_day ON commits_fact(day);
            CREATE INDEX idx_out_day ON outcomes_fact(day);
            """
        )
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
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        meta = dict(conn.execute("SELECT key, value FROM meta_kv").fetchall())
        if "generated_at" not in meta:
            conn.close()
            return None

        if cutoff_day is None and not lane and not model_filter:
            totals = json.loads(meta.get("totals_json", "{}"))
            if conn.execute("SELECT COUNT(cost_usd) FROM sessions_fact").fetchone()[0] == 0:
                totals["api_equiv_cost_usd"] = None  # no priced session: unmeasured, not $0.00
            models = json.loads(meta.get("models_json", "[]"))
            burns = json.loads(meta.get("futile_burn_json", "[]"))
            surv_eff = json.loads(meta["surviving_efficiency_json"]) if "surviving_efficiency_json" in meta else None
            conn.close()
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
        conn.close()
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


def query_window_rows(
    db_path: Path,
    cutoff_day: Optional[str] = None,
    lane: Optional[str] = None,
    model_filter: Optional[str] = None,
) -> Optional[list[dict[str, Any]]]:
    """Every session row of the summary window (decoded `session_json`); None for a store built before v2.3."""
    if not Path(db_path).is_file():
        return None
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
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(commits_fact)")}
        has_bytes = "diff_bytes" in cols
        sel = "oid, subject, repos_csv, day" + (", diff_bytes" if has_bytes else "")
        diff: dict[str, int] = {}
        commits: list[dict[str, Any]] = []
        for row in conn.execute(f"SELECT {sel} FROM commits_fact"):
            commits.append({"oid": row[0], "subject": row[1], "repos": [r for r in (row[2] or "").split(",") if r],
                            "day": row[3]})
            if has_bytes and row[4] is not None:
                diff[row[0]] = int(row[4])
        return diff, commits
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
