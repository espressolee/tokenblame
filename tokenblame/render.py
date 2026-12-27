"""Offline, CSP-sealed HTML renderer for TokenBlame · 3-Layer AI Engineering Observatory v1.1."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
from typing import Any, Optional

from tokenblame import __version__
from tokenblame.log_format import background_text, unrecorded_text, unsplit_text, warning_text
from tokenblame.telemetry import retry_rule_text, telemetry_tiers

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
SCALE = ["#182335", "#123d52", "#126578", "#18a09e", "#75e0c2"]
# The HTML day feed covers this many calendar days ending at the newest active day; the IR,
# the SQLite store and `summary --days` keep every day. `build --full-feed` renders all of them.
DEFAULT_FEED_DAYS = 30
# Within that window a day lists its top sessions by generated output; the rest are counted, not listed.
DEFAULT_FEED_SESSIONS_PER_DAY = 25
# ...and its most recent commits.
DEFAULT_FEED_COMMITS_PER_DAY = 25

INTERACTION_SCRIPT = r'''(() => {
  "use strict";
  const query = document.getElementById("obs-search");
  const clearDayBtn = document.getElementById("obs-clear-day");
  const resetBtn = document.getElementById("obs-reset");
  const summaryEl = document.getElementById("obs-summary");
  const dayGroups = Array.from(document.querySelectorAll(".day-group"));
  const heatCells = Array.from(document.querySelectorAll("button.heat-cell"));
  const grainBtns = Array.from(document.querySelectorAll(".grain-btn"));
  const provBtns = Array.from(document.querySelectorAll(".prov-btn"));
  const kindBtns = Array.from(document.querySelectorAll(".kind-btn"));
  const modelRows = Array.from(document.querySelectorAll("#model-tbody tr"));

  const SCALE = ["#182335", "#123d52", "#126578", "#18a09e", "#75e0c2"];
  let selectedDay = "";
  let activeProvider = "all";
  let activeKind = "all";
  let activeGrain = "generated_output";

  function fmtNum(n) {
    if (n >= 1e9) return (n / 1e9).toFixed(2) + "B";
    if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
    if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
    return String(Math.round(n));
  }

  function updateHeatmap() {
    let maxVal = 0;
    for (const c of heatCells) {
      const v = Number(c.dataset[activeGrain] || "0");
      if (v > maxVal) maxVal = v;
    }
    for (const c of heatCells) {
      const v = Number(c.dataset[activeGrain] || "0");
      let idx = 0;
      if (v > 0 && maxVal > 0) {
        const ratio = v / maxVal;
        if (ratio <= 0.15) idx = 1;
        else if (ratio <= 0.35) idx = 2;
        else if (ratio <= 0.65) idx = 3;
        else idx = 4;
      }
      c.style.background = SCALE[idx];
      const lbl = activeGrain === "cost"
        ? (c.dataset.cost === "" ? "UNMEASURED" : `$${v.toFixed(2)}`)
        : fmtNum(v);
      c.title = `${c.dataset.day}: ${lbl} (${activeGrain})`;
      c.classList.toggle("selected", Boolean(selectedDay) && c.dataset.day === selectedDay);
    }
    for (const b of grainBtns) {
      b.setAttribute("aria-pressed", String(b.dataset.grain === activeGrain));
    }
  }

  function applyFilters() {
    const needle = (query.value || "").trim().toLowerCase();
    const filteringActive = Boolean(needle || selectedDay || activeProvider !== "all" || activeKind !== "all");
    let visibleDays = 0;
    let visibleItems = 0;

    for (const row of modelRows) {
      const pMatch = activeProvider === "all" || row.dataset.provider === activeProvider;
      row.hidden = !pMatch;
    }

    for (const dg of dayGroups) {
      const dayOk = !selectedDay || dg.dataset.day === selectedDay;
      let dayHasVisible = false;
      for (const item of dg.querySelectorAll(".obs-item")) {
        const pOk = activeProvider === "all" || !item.dataset.provider || item.dataset.provider === activeProvider;
        const kOk = activeKind === "all" || item.dataset.kind === activeKind;
        const tOk = !needle || item.textContent.toLowerCase().includes(needle);
        const show = dayOk && pOk && kOk && tOk;
        item.hidden = !show;
        if (show) {
          visibleItems += 1;
          dayHasVisible = true;
        }
      }
      for (const sub of dg.querySelectorAll(".sub-group")) {
        const anySubVisible = Array.from(sub.querySelectorAll(".obs-item")).some((el) => !el.hidden);
        sub.hidden = !anySubVisible;
      }
      dg.hidden = !dayHasVisible;
      if (dayHasVisible) {
        visibleDays += 1;
        if (filteringActive) dg.open = true;
      }
    }

    clearDayBtn.hidden = !selectedDay;
    const dayTxt = selectedDay ? ` on ${selectedDay}` : "";
    summaryEl.textContent = `Showing ${visibleItems} items across ${visibleDays} active days${dayTxt} (provider=${activeProvider}, type=${activeKind})`;
    updateHeatmap();
  }

  for (const b of grainBtns) {
    b.addEventListener("click", () => {
      activeGrain = b.dataset.grain;
      updateHeatmap();
    });
  }

  for (const b of provBtns) {
    b.addEventListener("click", () => {
      activeProvider = b.dataset.provider;
      for (const pb of provBtns) pb.setAttribute("aria-pressed", String(pb === b));
      applyFilters();
    });
  }

  for (const b of kindBtns) {
    b.addEventListener("click", () => {
      activeKind = b.dataset.kind;
      for (const kb of kindBtns) kb.setAttribute("aria-pressed", String(kb === b));
      applyFilters();
    });
  }

  for (const cell of heatCells) {
    cell.addEventListener("click", () => {
      selectedDay = selectedDay === cell.dataset.day ? "" : cell.dataset.day;
      applyFilters();
    });
  }

  query.addEventListener("input", applyFilters);
  clearDayBtn.addEventListener("click", () => {
    selectedDay = "";
    applyFilters();
  });
  resetBtn.addEventListener("click", () => {
    query.value = "";
    selectedDay = "";
    activeProvider = "all";
    activeKind = "all";
    for (const pb of provBtns) pb.setAttribute("aria-pressed", String(pb.dataset.provider === "all"));
    for (const kb of kindBtns) kb.setAttribute("aria-pressed", String(kb.dataset.kind === "all"));
    for (const dg of dayGroups) dg.open = dg.dataset.defaultOpen === "1";
    applyFilters();
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && document.activeElement !== query) {
      e.preventDefault();
      query.focus();
    } else if (e.key === "Escape") {
      selectedDay = "";
      query.value = "";
      applyFilters();
    }
  });

  applyFilters();
})();'''


def _esc(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _script_sha256_b64() -> str:
    return base64.b64encode(
        hashlib.sha256(INTERACTION_SCRIPT.encode("utf-8")).digest()
    ).decode("ascii")


MAX_HEATMAP_DAYS = 3 * 366  # one cell per calendar day, about 270 bytes each


def _drawn_days(heatmap_days: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The active days within the last MAX_HEATMAP_DAYS calendar days up to the newest one."""
    if not heatmap_days:
        return []
    newest = dt.date.fromisoformat(heatmap_days[-1]["day"]).toordinal()
    return [d for d in heatmap_days if newest - dt.date.fromisoformat(d["day"]).toordinal() < MAX_HEATMAP_DAYS]


def _heatmap_markup(heatmap_days: list[dict[str, Any]]) -> tuple[str, int]:
    if not heatmap_days:
        return "", 1
    by_day = {d["day"]: d for d in heatmap_days}
    first = dt.date.fromisoformat(heatmap_days[0]["day"])
    last = dt.date.fromisoformat(heatmap_days[-1]["day"])
    origin = first - dt.timedelta(days=first.weekday())
    weeks = ((last - origin).days // 7) + 1

    parts = [
        '<span class="weekday" style="grid-row:2">M</span>',
        '<span class="weekday" style="grid-row:4">W</span>',
        '<span class="weekday" style="grid-row:6">F</span>',
    ]
    month_labels: list[tuple[int, str]] = []
    cell_parts: list[str] = []
    prior_month = None
    cur = first
    while cur <= last:
        ds = cur.isoformat()
        col = ((cur - origin).days // 7) + 2
        row = cur.weekday() + 2
        mkey = (cur.year, cur.month)
        if mkey != prior_month:
            mlbl = MONTHS[cur.month - 1]
            if month_labels and (col - month_labels[-1][0]) < 3:
                if len(month_labels) == 1:
                    # Replace a tiny partial stub at the far-left edge so labels never collide (e.g. May/Jun -> MJay)
                    month_labels[0] = (col, mlbl)
                else:
                    shifted = month_labels[-1][0] + 3
                    if shifted <= weeks + 1:
                        month_labels.append((shifted, mlbl))
            else:
                month_labels.append((col, mlbl))
            prior_month = mkey
        d = by_day.get(ds, {})
        cell_parts.append(
            f'<button type="button" class="heat-cell" '
            f'style="grid-column:{col};grid-row:{row};background:{SCALE[0]}" '
            f'data-day="{ds}" '
            f'data-generated_output="{int(d.get("generated_output", 0))}" '
            f'data-fresh_input="{int(d.get("fresh_input", 0))}" '
            f'data-commits="{int(d.get("commits", 0))}" '
            f'data-cost="{"" if d.get("cost_usd") is None else format(float(d["cost_usd"]), ".2f")}" '
            f'title="{ds}"></button>'
        )
        cur += dt.timedelta(days=1)

    for mcol, mlbl in month_labels:
        parts.append(
            f'<span class="month" style="grid-column:{mcol};grid-row:1">{mlbl}</span>'
        )
    parts.extend(cell_parts)
    return "".join(parts), weeks


def _pricing_badge(src: str) -> str:
    cls_map = {
        "official_snapshot": ("ok", "official"),
        "official_fast_mode": ("warn", "fast 2x"),
        "standard_text_assumed": ("commit", "std-text assumed"),
        "verified_sol_alias": ("commit", "sol-alias"),
        "sol_tier_alias": ("commit", "sol-tier"),
        "astra_tier_alias": ("commit", "astra-tier"),
        "tier_alias": ("commit", "tier-alias"),
        "user_pricing_file": ("commit", "user file"),
        "alias_estimated": ("est", "alias/estimated"),
        "unpriced": ("warn", "unpriced"),
    }
    cls, lbl = cls_map.get(src, ("", src))
    return f'<span class="badge {cls}">{_esc(lbl)}</span>'


def _attr_badge(attr: str) -> str:
    cls_map = {
        "VERIFIED_OUTCOME": "ok",
        "SHA_META_OUTCOME": "commit",
        "WINDOW_OUTCOME": "",
        "RESULT_FILE_OUTCOME": "commit",
        "REPO_EXPLORATION": "commit",
        "NON_GIT_WORKSPACE": "",
        "HIGH_BURN_NO_COMMIT": "warn",
        "PROTECTIVE_VERDICT": "ok",
        "CONTROL_PLANE": "commit",
    }
    return f'<span class="badge {cls_map.get(attr, "")}">{_esc(attr)}</span>'


def _cost_text(v: Any) -> str:
    """A spend figure, or UNMEASURED when no priced session stands behind it (never a fabricated $0.00)."""
    return "UNMEASURED" if v is None else f"${float(v):,.2f}"


def _causality_badge(tier: str) -> str:
    if not tier or tier == "NONE":
        return ""
    cls_map = {
        "EXACT_TRANSCRIPT_OID": ("ok", "1:1 TRANSCRIPT"),
        "EXACT_HOOK_OID": ("ok", "LEGACY 1:1 HOOK (opt-in)"),
        "GIT_SHA_META": ("commit", "SHA_META"),
        "TIME_WINDOW_HEURISTIC": ("", "WINDOW_HEURISTIC"),
        "EPISODE_DAY_MATCH": ("", "DAY_EPISODE"),
        "RESULT_FILE": ("", "RESULT_FILE"),
    }
    cls, lbl = cls_map.get(tier, ("", tier))
    return f'<span class="badge {cls}">{_esc(lbl)}</span>'


def _durability_badge(dur: str) -> str:
    if dur == "REVERTED":
        return '<span class="badge warn">REVERTED</span>'
    if dur == "PARTIAL_REVERT":
        return '<span class="badge warn">PARTIAL_REVERT</span>'
    return ""


def _forensics_line(fx: Any) -> str:
    if not isinstance(fx, dict):
        return ""
    parts: list[str] = []
    spikes = fx.get("top_spikes") or []
    if spikes:
        sp = spikes[0]
        tools_s = f" [{', '.join(_esc(t) for t in (sp.get('tools') or [])[:3])}]" if sp.get("tools") else ""
        parts.append(
            f"Peak #{int(sp.get('turn') or 0)}: Out {_fmt_tok(int(sp.get('out') or 0))} / Fresh {_fmt_tok(int(sp.get('fresh_in') or 0))}{tools_s}"
        )
    tc = fx.get("tool_counts") or {}
    if tc:
        top_t = " · ".join(f"{_esc(k)}×{int(v)}" for k, v in list(tc.items())[:4])
        parts.append(f"Tools: {top_t}")
    if not parts:
        return ""
    return f'<div class="fx-line">{" | ".join(parts)}</div>'


def _pct_txt(v: Any) -> str:
    return "UNMEASURED" if v is None else f"{100.0 * float(v):.1f}%"


def _int_txt(v: Any) -> str:
    return "UNMEASURED" if v is None else f"{int(v):,}"


_LIVE_BADGE = '<span class="badge warn">live</span>'


def _tele_kpi(value: str, label: str) -> str:
    return f'<div class="tele-kpi"><b>{_esc(value)}</b><span>{_esc(label)}</span></div>'


def _telemetry_section(tiers: dict[str, Any]) -> str:
    """Tier-1 Prefix Health and Tier-2 Loop Inflation as two responsive cards with KPI tiles and scrollable
    tables (no inline styles, no script: the page CSP stays `default-src 'none'` with one hashed script)."""
    ph = tiers.get("prefix_health") or {}
    li = tiers.get("loop_inflation") or {}
    head = '<section class="panel" id="telemetry"><h2>Prefix Health &amp; Loop Inflation</h2><div class="tele-grid">'
    if "overall" not in ph or "retry_loop" not in li:
        cards = "".join(
            f'<div class="tele-card"><div class="tele-head"><strong>{title}</strong></div>'
            f'<p class="tele-note">{_esc(str(d.get("missing_denominator", "UNMEASURED")))}</p></div>'
            for title, d in (("Tier-1 Prefix Health", ph), ("Tier-2 Loop Inflation", li))
        )
        return head + cards + "</div></section>"

    ov = ph["overall"]
    cov = ph.get("coverage") or {}
    short_max = ph.get("short_session_max_turns")
    model_rows = "".join(
        f'<tr><td><code>{_esc(model)}</code></td>'
        f'<td class="num">{_pct_txt(v["turns_1_2"]["hit_rate"])}</td><td class="num muted">{v["turns_1_2"]["sessions"]:,}</td>'
        f'<td class="num">{_pct_txt(v["short_sessions"]["hit_rate"])}</td><td class="num muted">{v["short_sessions"]["sessions"]:,}</td></tr>'
        for model, v in sorted((ph.get("by_model") or {}).items(), key=lambda kv: -kv[1]["turns_1_2"]["sessions"])[:8]
    ) or '<tr><td colspan="5" class="muted">No measured sessions.</td></tr>'
    ph_notes = " ".join(_esc(str(c.get("missing_denominator"))) for c in (ov["turns_1_2"], ov["short_sessions"])
                        if c.get("missing_denominator"))
    tier1 = (
        '<div class="tele-card">'
        f'<div class="tele-head"><strong>Tier-1 Prefix Health</strong><span>{_esc(str(ph.get("definition", "")))}</span></div>'
        '<div class="tele-kpis">'
        + _tele_kpi(_pct_txt(ov["turns_1_2"]["hit_rate"]), "turns 1-2 cache hit")
        + _tele_kpi(_pct_txt(ov["short_sessions"]["hit_rate"]), f"short sessions (<= {short_max} turns)")
        + _tele_kpi(f'{int(cov.get("with_early_turns") or 0):,} / {int(cov.get("measured_sessions") or 0):,}',
                    "early-turn coverage")
        + '</div><div class="table-scroll"><table class="tele-table"><thead><tr><th>Model</th>'
        '<th class="num">Turns 1-2</th><th class="num">n</th><th class="num">Short</th><th class="num">n</th></tr></thead>'
        f'<tbody>{model_rows}</tbody></table></div>'
        + (f'<p class="tele-note">Missing denominator: {ph_notes}</p>' if ph_notes else "")
        + '</div>'
    )

    rl = li["retry_loop"]
    flagged_rows = "".join(
        f'<tr><td><code>{_esc(f.get("model") or "")}</code></td><td>{_esc(f.get("repo") or "-")}</td>'
        f'<td>{_esc((f.get("kind") or "legacy").replace("_", " "))}</td>'
        f'<td><code>{_esc(f.get("label") or "-")}</code></td><td class="num">{int(f.get("count") or 0)}</td>'
        f'<td>{_LIVE_BADGE if f.get("live") else ""}</td></tr>'
        for f in rl.get("top") or []
    ) or '<tr><td colspan="6" class="muted">No session tripped the windowed RETRY_LOOP rule.</td></tr>'
    li_note = li.get("missing_denominator")
    tier2 = (
        '<div class="tele-card">'
        '<div class="tele-head"><strong>Tier-2 Loop Inflation</strong><span>cached_read per verified outcome</span></div>'
        '<div class="tele-kpis">'
        + _tele_kpi(_int_txt(li.get("cached_read_per_verified_session")),
                    f'cached_read / verified session (n={int(li.get("verified_outcome_sessions") or 0):,})')
        + _tele_kpi(_int_txt(li.get("cached_read_per_distinct_outcome")),
                    f'cached_read / distinct outcome (n={int(li.get("distinct_verified_outcomes") or 0):,})')
        + _tele_kpi(f'{int(rl.get("flagged_sessions") or 0):,}', "RETRY_LOOP sessions")
        + _tele_kpi(f'{int(rl.get("live_24h_flagged") or 0):,}', "live in last 24h")
        + '</div>'
        f'<p class="tele-note">Rule: {_esc(retry_rule_text(rl.get("thresholds") or {}))}. Window counters on '
        f'{int(rl.get("sessions_with_loop_counters") or 0):,} sessions'
        + (f'; {int(rl["legacy_rows_not_evaluated"]):,} rows parsed before v2.4 not evaluated'
           if rl.get("legacy_rows_not_evaluated") else "")
        + '.</p>'
        '<div class="table-scroll"><table class="tele-table"><thead><tr><th>Model</th><th>Repo</th><th>Kind</th>'
        '<th>Tool</th><th class="num">Count</th><th>Live</th></tr></thead>'
        f'<tbody>{flagged_rows}</tbody></table></div>'
        + (f'<p class="tele-note">Missing denominator: {_esc(str(li_note))}</p>' if li_note else "")
        + '</div>'
    )
    return head + tier1 + tier2 + "</div></section>"


def _quota_section(q: Any) -> str:
    """Opt-in Subscription Quota & Runway gauge panel (omitted cleanly when unconfigured)."""
    if not isinstance(q, dict) or not q:
        return ""
    status = str(q.get("status") or "UNCALIBRATED")
    runway_status = str(q.get("runway_status") or status)
    badge_cls = "ok" if runway_status == "CLEARS_RESET" else ("warn" if status == "CALIBRATED" else "")
    plan_txt = f' <span class="badge commit">{_esc(q["plan"])}</span>' if q.get("plan") else ""
    used_pct = q.get("used_pct")
    rem_pct = q.get("remaining_pct")
    fill_w = max(0.0, min(100.0, float(used_pct))) if isinstance(used_pct, (int, float)) else 0.0
    src = q.get("anchor_source") if isinstance(q.get("anchor_source"), dict) else {}
    origin = q.get("rate_origin") if isinstance(q.get("rate_origin"), dict) else {}
    estimated = bool(q.get("used_pct_estimated")) or src.get("used_pct_basis") == "estimate"
    est_s = " (estimate)" if estimated else ""
    used_s = "UNMEASURED" if used_pct is None else f"{float(used_pct):.1f}%"
    rem_s = "UNMEASURED" if rem_pct is None else f"{float(rem_pct):.1f}%"
    point_note = ""
    if "claude_429_first_rejection_100pct" in (src.get("usd_per_pct"), src.get("saved_rate_source"),
                                               origin.get("saved_rate_source")):
        cw = src.get("calibration_window") or origin.get("calibration_window") or [None, None]
        point_note = (f" 100% point inferred from the first refusal (Claude 429){' at ' + str(cw[1]) if cw[1] else ''}; "
                      "the weekly recurrence is assumed.")
    est100_s = _cost_text(q.get("estimated_100pct_usd"))
    rem_usd_s = _cost_text(q.get("remaining_api_equiv_usd"))
    win_usd_s = _cost_text(q.get("window_api_equiv_usd"))
    burn_v = q.get("burn_rate_24h_usd_per_hour")
    burn_s = "UNMEASURED" if burn_v is None else f"${float(burn_v):,.2f}/hr"
    proj = q.get("projected_exhaustion_at")
    rh = q.get("runway_hours")
    if proj == "CLEARS_RESET":
        runway_s = f"CLEARS_RESET ({float(q.get('hours_to_reset') or 0.0):.1f}h to reset)"
    elif proj:
        runway_s = f"{float(rh):.1f}h ({proj})" if rh is not None else str(proj)
    else:
        runway_s = "UNCALIBRATED"
    bk = q.get("window_buckets") or {}
    return (
        '<section class="panel" id="quota-runway">'
        '<div class="panel-head">'
        f'<div><h2>Subscription Quota &amp; Runway{plan_txt}</h2>'
        f'<div class="sub">Window {_esc(q.get("window_start") or "-")} &rarr; {_esc(q.get("next_reset") or "-")} · '
        f'Window API-equiv {_esc(win_usd_s)} ({int(q.get("window_sessions") or 0):,} sessions)</div></div>'
        f'<span class="badge {badge_cls}">{_esc(runway_status)}</span>'
        '</div>'
        f'<div class="bar-wrap"><div class="bar-fill" style="width:{fill_w:.1f}%"></div>'
        f'<span>{_esc(used_s)} used{est_s} · {_esc(rem_s)} remaining{est_s}</span></div>'
        '<div class="tele-kpis">'
        + _tele_kpi(est100_s, "calibrated 100% capacity")
        + _tele_kpi(rem_usd_s, "remaining API-equiv")
        + _tele_kpi(burn_s, "24h burn rate")
        + _tele_kpi(runway_s, "projected runway")
        + '</div>'
        f'<p class="tele-note">4-bucket window tokens: in {_fmt_tok(int(bk.get("uncached_input") or 0))} · '
        f'cw {_fmt_tok(int(bk.get("cache_write") or 0))} · cr {_fmt_tok(int(bk.get("cache_read") or 0))} · '
        f'out {_fmt_tok(int(bk.get("generated_output") or 0))}. '
        f'{_esc(q.get("lower_bound_note") or "")}{_esc(point_note)}</p>'
        + (f'<p class="tele-note"><b>&#9888; {_esc(q["rate_warning"])}</b></p>' if q.get("rate_warning") else "")
        + '</section>'
    )


def _surviving_efficiency_section(eff: Any) -> str:
    """30-day surviving code cost efficiency panel (confirmed links ONLY; small-sample guarded)."""
    if not isinstance(eff, dict) or not eff:
        return ""
    models = eff.get("models") or []
    imm = eff.get("immature_window") or {}
    imm_commits = int(imm.get("commits") or 0)
    if not models and imm_commits == 0:
        return ""

    rows_html = []
    for r in models[:12]:
        st = str(r.get("status") or "INSUFFICIENT_SAMPLE")
        badge_cls = "ok" if st == "MEASURED" else "warn"
        usd100 = r.get("usd_per_100_surviving_lines")
        usd100_s = f"${float(usd100):,.2f}" if usd100 is not None else "UNMEASURED"
        srate = r.get("survival_rate")
        srate_s = f"{100.0 * float(srate):.1f}%" if srate is not None else "UNMEASURED"
        rows_html.append(
            f'<tr><td><code>{_esc(r.get("model") or "")}</code></td>'
            f'<td><span class="badge prov-{_esc(r.get("provider") or "")}">{_esc(r.get("provider") or "")}</span></td>'
            f'<td><span class="badge {badge_cls}">{_esc(st)}</span></td>'
            f'<td class="num">{int(r.get("confirmed_commits") or 0):,} <span class="muted">({int(r.get("confirmed_sessions") or 0):,} sessions)</span></td>'
            f'<td class="num">{int(r.get("lines_surviving_30d") or 0):,} / {int(r.get("lines_added") or 0):,}</td>'
            f'<td class="num">{_esc(srate_s)}</td>'
            f'<td class="num"><strong>{_esc(usd100_s)}</strong></td>'
            f'<td class="num">{_esc(_cost_text(r.get("confirmed_cost_usd")))}</td></tr>'
        )
    tbody = "".join(rows_html) or '<tr><td colspan="8" class="muted">No mature confirmed commits (&gt;=30d) measured yet.</td></tr>'
    imm_note = (
        f' · <code>IMMATURE_WINDOW</code> (&lt;{int(eff.get("min_age_days") or 30)}d): {imm_commits:,} confirmed commits kept separate'
        if imm_commits > 0 else ""
    )
    return (
        '<section class="panel" id="surviving-efficiency">'
        '<div class="panel-head">'
        '<div><h2>30d Surviving Code Cost Efficiency (Confirmed Links Only)</h2>'
        '<div class="sub">EXACT_TRANSCRIPT_OID + EXACT_HOOK_OID + GIT_SHA_META · '
        f'&gt;={int(eff.get("min_confirmed_sessions") or 3)} sessions · '
        f'&gt;={int(eff.get("min_confirmed_commits") or 5)} mature commits · '
        f'&gt;={int(eff.get("min_surviving_lines") or 100)} surviving lines{imm_note}</div>'
        '</div></div>'
        '<div class="table-scroll"><table class="tele-table">'
        '<thead><tr><th>Model</th><th>Provider</th><th>Status</th><th class="num">Confirmed</th>'
        '<th class="num">Surviving / Added</th><th class="num">30d Rate</th><th class="num">$/100 Surviving</th><th class="num">Confirmed Cost</th></tr></thead>'
        f'<tbody>{tbody}</tbody></table></div></section>'
    )


def _bloat_section(bloat: Any) -> str:
    """Context-Bloat Tax & Optimal new-chat Break-Even summary panel."""
    if not isinstance(bloat, dict) or not bloat or int(bloat.get("evaluated_sessions") or 0) == 0:
        return ""
    top_rows = bloat.get("top_sessions") or []
    rows_html = []
    for r in top_rows[:10]:
        be_turn = r.get("break_even_turn")
        be_s = f"turn {int(be_turn)}" if be_turn is not None else "below"
        sid_short = str(r.get("session_id") or "")[:10]
        rows_html.append(
            f'<tr><td><code>{_esc(r.get("model") or "")}</code></td>'
            f'<td class="muted">#{_esc(sid_short)}</td>'
            f'<td class="num">{int(r.get("turn_count") or 0):,}</td>'
            f'<td class="num">{_fmt_tok(int(r.get("seed_tokens") or 0))}</td>'
            f'<td class="num">{_esc(be_s)}</td>'
            f'<td class="num">{_esc(_cost_text(r.get("context_bloat_tax_usd")))}</td>'
            f'<td class="num"><strong>{_esc(_cost_text(r.get("estimated_rotations_recoverable_usd")))}</strong></td></tr>'
        )
    tbody = "".join(rows_html) or '<tr><td colspan="7" class="muted">No multi-turn sessions evaluated.</td></tr>'
    return (
        '<section class="panel" id="context-bloat">'
        '<div class="panel-head">'
        '<div><h2>Context-Bloat Tax &amp; Rotation Break-Even</h2>'
        '<div class="sub">Optimal <code>new-chat</code> break-even where cumulative excess cache_read tax exceeds cold-start seed write cost</div></div>'
        '</div>'
        '<div class="tele-kpis">'
        + _tele_kpi(_cost_text(bloat.get("total_context_bloat_tax_usd")), "context bloat tax")
        + _tele_kpi(_cost_text(bloat.get("total_estimated_rotations_recoverable_usd")), "recoverable via rotations")
        + _tele_kpi(f'{int(bloat.get("sessions_past_break_even") or 0):,} / {int(bloat.get("evaluated_sessions") or 0):,}', "sessions past break-even")
        + _tele_kpi(_fmt_tok(int(bloat.get("total_excess_cache_read_tokens") or 0)), "excess cache_read")
        + '</div>'
        '<div class="table-scroll"><table class="tele-table">'
        '<thead><tr><th>Model</th><th>Session</th><th class="num">Turns</th><th class="num">Seed</th>'
        '<th class="num">Break-Even</th><th class="num">Bloat Tax</th><th class="num">Recoverable</th></tr></thead>'
        f'<tbody>{tbody}</tbody></table></div></section>'
    )


def _feed_window(feed: list[dict[str, Any]], feed_days: Optional[int]) -> list[dict[str, Any]]:
    """Feed days within `feed_days` calendar days of the newest feed day (None or <= 0: all days)."""
    if not feed_days or feed_days <= 0 or not feed:
        return list(feed)
    try:
        newest = max(dt.date.fromisoformat(str(fd["day"])) for fd in feed)
    except (KeyError, ValueError):
        return list(feed)
    cutoff = (newest - dt.timedelta(days=feed_days - 1)).isoformat()
    return [fd for fd in feed if str(fd.get("day") or "") >= cutoff]


def render_observatory_html(
    ir: dict[str, Any], *, view_mode: str = "auto", feed_days: Optional[int] = DEFAULT_FEED_DAYS,
    quota: Optional[dict[str, Any]] = None,
) -> str:
    """Render standalone offline Observatory HTML with strict CSP hash and adaptive public/workbench view.

    The day feed is limited to the last `feed_days` calendar days, each listing its top
    DEFAULT_FEED_SESSIONS_PER_DAY sessions (feed_days=None: every day and every session)."""
    per_day_cap = DEFAULT_FEED_SESSIONS_PER_DAY if feed_days else None
    commit_cap = DEFAULT_FEED_COMMITS_PER_DAY if feed_days else None
    script_b64 = _script_sha256_b64()
    csp = (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"script-src 'sha256-{script_b64}'; connect-src 'none'; "
        "img-src 'none'; media-src 'none'; font-src 'none'; "
        "object-src 'none'; frame-src 'none'; worker-src 'none'; "
        "base-uri 'none'; form-action 'none'"
    )

    totals = ir["totals"]
    has_workbench = bool(
        int(totals.get("episodes") or 0)
        or int(totals.get("handoffs") or 0)
        or ir.get("burden_episodes")
    )
    if view_mode in ("public", "workbench"):
        eff_view = view_mode
    else:
        eff_view = "public" if (ir.get("shareable_redacted") or not has_workbench) else "workbench"
    is_public = eff_view == "public"

    mb = totals["measured_buckets"]
    fresh_in = mb["fresh_input"]
    cached_rd = mb["cached_read"]
    gen_out = mb["generated_output"]
    reas_out = mb["reasoning_output"]
    cache_hit_pct = (
        round(100.0 * cached_rd / (cached_rd + fresh_in), 1)
        if (cached_rd + fresh_in) > 0
        else 0.0
    )
    purged_files = int((ir.get("harvest_stats") or {}).get("retained_purged_files", 0))

    # 4-Category Attribution Cards
    ab = totals.get("attribution_breakdown") or {}
    day_episode_n = int((totals.get("causality_breakdown") or {}).get("EPISODE_DAY_MATCH") or 0)
    verified_desc = "Exact transcript link or opt-in legacy hook link"
    if day_episode_n:
        verified_desc += " or same-day outcome record (see linkage tiers)"
    attr_cards_meta = [
        ("VERIFIED_OUTCOME", ("Commit-Linked" if day_episode_n == 0 else "Verified") if is_public else "Artifact-Linked", "ok", verified_desc),
        ("SHA_META_OUTCOME", "SHA-Linked", "commit", "Commit SHA found in transcript or metadata without exact proof"),
        ("WINDOW_OUTCOME", "Window-Linked", "", "Commit landed near the session in time (heuristic, not proof)"),
        ("RESULT_FILE_OUTCOME", "Result-File-Linked", "commit", "Wrote or named a deliverable under a configured results root (no commit link)"),
        ("REPO_EXPLORATION", "Repo Exploration", "commit", "In-repo analysis, reviews & Q&A"),
        ("HIGH_BURN_NO_COMMIT", "High-Burn No-Commit", "warn", ">=25K out or >=$5 without linked commit or result file (triage queue, not waste label)"),
        ("PROTECTIVE_VERDICT", "Protective", "ok", "High-burn session on a configured protective or audit/review path (path-declared, not a verified citation)"),
        ("CONTROL_PLANE", "Control-Plane / Orchestration", "commit", "Orchestrator or agent-config sessions with no commit or result file (path-declared; kept out of the high-burn queue)"),
        ("NON_GIT_WORKSPACE", "Non-Git Workspace", "", "Home, scratch, or non-repo directories"),
    ]
    # The two opt-in categories only appear when a configured setting put a session in them.
    optional_cards = {"RESULT_FILE_OUTCOME", "PROTECTIVE_VERDICT", "CONTROL_PLANE"}
    attr_cards_html = []
    for key, title, cls, desc in attr_cards_meta:
        row = ab.get(key) or {"sessions": 0, "generated_output": 0, "output_share_pct": 0.0, "api_equiv_cost_usd": None}
        if key in optional_cards and not int(row.get("sessions") or 0):
            continue
        attr_cards_html.append(
            f'<div class="attr-card {cls}">'
            f'<div class="attr-top"><strong>{_esc(title)}</strong><span>{row["output_share_pct"]}% out</span></div>'
            f'<div class="attr-val">{_fmt_tok(row["generated_output"])} out · {_cost_text(row.get("api_equiv_cost_usd"))}</div>'
            f'<div class="attr-sub">{row["sessions"]:,} sessions · {_esc(desc)}</div>'
            '</div>'
        )

    # Model rows HTML
    model_rows_html = []
    for r in ir["models"]:
        cost_str = f"${r['api_equiv_cost_usd']:,.2f}" if r["api_equiv_cost_usd"] is not None else "Unpriced"
        pct = r["output_share_pct"]
        share_w = max(0.5, min(100.0, pct)) if pct > 0 else 0.0
        fast_tag = ' <span class="badge warn">fast</span>' if r.get("speed_tier") == "fast" else ""
        opt_counts = "".join(
            f' / {int(r.get(k) or 0)}{tag}'
            for k, tag in (("result_file_sessions", "r"), ("protective_sessions", "p"), ("control_plane_sessions", "c"))
            if int(r.get(k) or 0)
        )
        model_rows_html.append(
            f'<tr data-provider="{_esc(r["provider"])}">'
            f'<td><code>{_esc(r["model"])}</code>{fast_tag}</td>'
            f'<td><span class="badge prov-{_esc(r["provider"])}">{_esc(r["provider"])}</span></td>'
            f'<td>{_pricing_badge(r.get("pricing_source", "unpriced"))}</td>'
            f'<td class="num">{r["sessions"]} <span class="muted">({r["verified_sessions"]}v / {r.get("sha_meta_sessions", 0)}s / {r.get("window_sessions", 0)}w / {r["explore_sessions"]}e / {r["high_burn_sessions"]}h / {r["non_git_sessions"]}n{opt_counts})</span></td>'
            f'<td class="num">{_fmt_tok(r["fresh_input"])}</td>'
            f'<td class="num muted">{_fmt_tok(r["cached_read"])}</td>'
            f'<td class="num"><strong>{_fmt_tok(r["generated_output"])}</strong></td>'
            f'<td><div class="bar-wrap"><div class="bar-fill" style="width:{share_w}%"></div><span>{r["output_share_pct"]}%</span></div></td>'
            f'<td class="num">{_esc(cost_str)}</td>'
            '</tr>'
        )

    # Separate cost subtotals: official list prices, tier aliases, alias/estimated rows (never folded silently)
    subs = totals.get("cost_subtotals") or {}
    pc0 = totals.get("pricing_coverage") or {}
    subtotal_rows_html = ""
    if subs:
        sub_meta = [
            ("official-subtotal", "official_usd", _pricing_badge("official_snapshot"), "Official list prices (incl. fast 2x)"),
            ("alias-subtotal", "tier_alias_usd", _pricing_badge("tier_alias"), "Tier aliases and assumed tiers"),
            ("estimated-subtotal", "estimated_usd", _pricing_badge("alias_estimated"),
             f'API-equivalent estimates ({int(pc0.get("estimated_sessions") or 0):,} sessions, '
             f'{pc0.get("estimated_output_pct", 0.0)}% of output; sources in PRICING_REFERENCES)'),
            ("user-subtotal", "user_file_usd", _pricing_badge("user_pricing_file"), "User pricing file"),
        ]
        subtotal_rows_html = "".join(
            f'<tr class="subtotal" id="{rid}"><td colspan="2"><strong>Subtotal</strong></td><td>{badge}</td>'
            f'<td colspan="5" class="muted">{_esc(desc)}</td><td class="num">{_cost_text(subs.get(key))}</td></tr>'
            for rid, key, badge, desc in sub_meta
            if subs.get(key) is not None
        )

    driver_txt = ""
    if pc0.get("unpriced_sessions"):
        unpriced = [r for r in ir["models"] if r.get("pricing_source") == "unpriced"]
        if unpriced:
            driver = max(unpriced, key=lambda r: r["generated_output"])
            driver_txt = f' Top unpriced model by output: <code>{_esc(driver["model"])}</code>.'
        subtotal_rows_html += (
            '<tr class="subtotal" id="unpriced-subtotal"><td colspan="3">'
            f'<strong>Unpriced (excluded from USD)</strong>{driver_txt}</td>'
            f'<td class="num">{pc0["unpriced_sessions"]:,}</td>'
            f'<td class="num">{_fmt_tok(sum(r["fresh_input"] for r in unpriced))}</td>'
            f'<td class="num">{_fmt_tok(sum(r["cached_read"] for r in unpriced))}</td>'
            f'<td class="num">{_fmt_tok(sum(r["generated_output"] for r in unpriced))}</td>'
            f'<td>{pc0.get("unpriced_output_pct", 0.0)}%</td><td class="num">Excluded</td></tr>'
        )

    kpi_est_txt = (f" · {_cost_text(subs.get('estimated_usd'))} of it alias/estimated"
                   if subs.get("estimated_usd") is not None else "")

    drawn = _drawn_days(ir["heatmap"])
    heat_html, week_count = _heatmap_markup(drawn)
    heat_note = ""
    if len(drawn) < len(ir["heatmap"]):
        heat_note = (f'<p class="notice" id="heat-window">Only the last {MAX_HEATMAP_DAYS:,} calendar days are drawn. '
                     f'{len(ir["heatmap"]) - len(drawn):,} older active day(s) are left out here; '
                     'the totals include them.</p>')

    # True High-Burn No-Commit Radar
    burn_cards = []
    for b in ir["futile_burn"][:10]:
        bk = b["buckets"]
        cost_s = f"${b['api_equiv_cost_usd']:.2f}" if b.get("api_equiv_cost_usd") is not None else "unpriced"
        fx = b.get("forensics") or {}
        lw_html = f' <span class="badge warn">{_esc(fx["loop_warning"])}</span>' if fx.get("loop_warning") else ""
        burn_cards.append(
            '<div class="mini-card">'
            f'<div class="mini-top"><code>{_esc(b["model"])}</code><span><span class="badge warn">HIGH_BURN</span>{lw_html}</span></div>'
            f'<div class="mini-meta">{_esc(b["day"])} · {_esc(b.get("repo_name") or b.get("lane") or "Repo")} · {_esc(b["provider"])}</div>'
            f'<div class="mini-stats">Out: <b>{_fmt_tok(bk["generated_output"])}</b> · Fresh: {_fmt_tok(bk["fresh_input"])} · Est: {_esc(cost_s)}</div>'
            f'{_forensics_line(fx)}'
            '</div>'
        )

    # Right-hand radar panel: Repository Survival Leaderboard (public) vs Burden Episodes (workbench)
    repo_cards = []
    for rrow in (ir.get("repo_leaderboard") or [])[:10]:
        ls_pct = rrow.get("line_survival_30d_pct")
        if ls_pct is not None:
            surv_badge = f'<span class="badge {"ok" if ls_pct >= 75 else "warn"}">{ls_pct}% HEAD retention</span>'
            surv_detail = f'Recent 30d lines at HEAD: <b>{int(rrow.get("surviving_lines_30d") or 0):,}/{int(rrow.get("added_lines_30d") or 0):,}</b>'
        else:
            cs_pct = rrow.get("commit_survival_pct", 100.0)
            surv_badge = f'<span class="badge {"ok" if cs_pct >= 90 else "warn"}">{cs_pct}% commit surv</span>'
            surv_detail = f'AI commits: <b>{int(rrow.get("ai_commits") or 0)}</b> ({int(rrow.get("ai_reverted") or 0)} reverted)'
        wl_cls = "commit" if str(rrow.get("worst_loop") or "").startswith("ITERATION_LOOP") else "warn"
        wl_badge = f' <span class="badge {wl_cls}">{_esc(rrow["worst_loop"])}</span>' if rrow.get("worst_loop") else ""
        repo_cards.append(
            '<div class="mini-card">'
            f'<div class="mini-top"><code>{_esc(rrow["repo_name"])}</code><span>{surv_badge}{wl_badge}</span></div>'
            f'<div class="mini-meta">{_esc(rrow.get("lane") or "Projects")} · {int(rrow.get("sessions") or 0)} sessions ({int(rrow.get("verified_sessions") or 0)} verified / {int(rrow.get("sha_meta_sessions") or 0)} sha / {int(rrow.get("window_sessions") or 0)} window / {int(rrow.get("high_burn_sessions") or 0)} high-burn) · {int(rrow.get("commits") or 0)} commits</div>'
            f'<div class="mini-stats">Out: <b>{_fmt_tok(int(rrow.get("generated_output") or 0))}</b> · {surv_detail} · Verified {_cost_text(rrow.get("verified_cost_usd"))} / Burn {_cost_text(rrow.get("high_burn_cost_usd"))}</div>'
            '</div>'
        )

    burden_cards = []
    for ep in ir["burden_episodes"][:10]:
        oc = ep["oracle"]
        oc_scope = ep.get("oracle_scope") or oc
        oc_lbl = "cross-session review" if oc_scope == "cross_session_review" else oc
        oc_cls = "ok" if oc in ("test", "merge") else ("commit" if oc_scope == "cross_session_review" else "warn")
        burden_cards.append(
            '<div class="mini-card">'
            f'<div class="mini-top"><code>{_esc(ep["episode_id"][:42])}</code><span class="badge {oc_cls}">oracle:{_esc(oc_lbl)}</span></div>'
            f'<div class="mini-meta">{_esc(ep["day"])} · {_esc(ep["line"])} · {_esc(ep["model"])}</div>'
            f'<div class="mini-stats">Re-explain: <b>{int(ep["d3_reexplain"])}</b> · Corrections: <b>{int(ep["d3_corrections"])}</b> · Blocked: {ep["d3_blocked_hours"]}h</div>'
            '</div>'
        )

    # Hierarchical Day Accordions Feed (recent 14 days open by default; recent window unless full feed)
    all_feed = ir["feed"]
    shown_feed = _feed_window(all_feed, feed_days)
    feed_html = []
    if len(shown_feed) < len(all_feed):
        oldest = shown_feed[-1]["day"] if shown_feed else "-"
        feed_html.append(
            f'<p class="notice" id="feed-window">Day feed: last {int(feed_days or 0)} calendar days '
            f'({len(shown_feed)} of {len(all_feed)} active days, back to {_esc(oldest)}), '
            f'each listing its top {DEFAULT_FEED_SESSIONS_PER_DAY} sessions by output and '
            f'{DEFAULT_FEED_COMMITS_PER_DAY} latest commits. '
            'Totals, models, heatmap and leaderboard above cover every day. '
            'Rebuild with <code>tokenblame build --full-feed</code> to list every day here, '
            'or use <code>tokenblame summary --days N</code>.</p>'
        )
    for idx, fd in enumerate(shown_feed):
        open_attr = " open" if idx < 14 else ""
        def_open = "1" if idx < 14 else "0"
        sections = []

        if fd["episode_list"] and not is_public:
            ep_items = []
            for ep in fd["episode_list"]:
                oc = ep["oracle"]
                oc_scope = ep.get("oracle_scope") or oc
                oc_lbl = "cross-session review" if oc_scope == "cross_session_review" else oc
                oc_cls = "ok" if oc in ("test", "merge", "done") else ("commit" if oc_scope == "cross_session_review" else "warn")
                kind_lbl = "HANDOFF" if ep.get("kind") == "handoff" else "EPISODE"
                ep_items.append(
                    f'<article class="obs-item ep-item" data-kind="episode" data-provider="">'
                    f'<span class="badge {oc_cls}">{kind_lbl} · {_esc(oc_lbl)}</span>'
                    f'<code class="item-id">{_esc(ep["episode_id"])}</code>'
                    f'<span class="muted">{_esc(ep["line"])} · {_esc(ep["model"])}</span>'
                    f'<div class="item-body">{_esc(ep["task"])}</div>'
                    '</article>'
                )
            sections.append(
                f'<div class="sub-group"><div class="sub-title">Episodes &amp; Handoffs ({len(ep_items)})</div>{"".join(ep_items)}</div>'
            )

        if fd["session_list"]:
            sess_items = []
            listed = fd["session_list"][:per_day_cap] if per_day_cap else fd["session_list"]
            for s in listed:
                bk = s["buckets"]
                cost_s = f"${s['api_equiv_cost_usd']:.2f}" if s.get("api_equiv_cost_usd") is not None else "unpriced"
                loc = s.get("repo_name") or s.get("lane") or "Unmapped"
                sid_short = str(s.get("session_id") or "")[:8]
                ep_cnt = len(s.get("linked_episodes") or [])
                ep_hint = f" · {ep_cnt} eps" if ep_cnt else ""
                fx = s.get("forensics") or {}
                lw_badge = f'<span class="badge warn">{_esc(fx["loop_warning"])}</span>' if fx.get("loop_warning") else ""
                show_fx = bool(fx.get("loop_warning")) or s.get("attribution") == "HIGH_BURN_NO_COMMIT" or bk["generated_output"] >= 15_000
                fx_markup = _forensics_line(fx) if show_fx else ""
                sess_items.append(
                    f'<article class="obs-item sess-item" data-kind="session" data-provider="{_esc(s["provider"])}">'
                    f'<span class="badge prov-{_esc(s["provider"])}">{_esc(s["provider"])}</span>'
                    f'<code>{_esc(s["model"])}</code>'
                    f'<span class="muted">#{_esc(sid_short)}</span>'
                    f'{_attr_badge(s["attribution"])}'
                    f'{_causality_badge(s.get("causality_tier", "NONE"))}'
                    f'{_durability_badge(s.get("outcome_durability", "N/A"))}'
                    f'{lw_badge}'
                    f'<span class="muted">{_esc(loc)} · {s["request_count"]} reqs · {len(s.get("linked_oids", []))} commits{ep_hint}</span>'
                    f'<div class="item-stats">Out <b>{_fmt_tok(bk["generated_output"])}</b> (reason {_fmt_tok(bk["reasoning_output"])}) · Fresh {_fmt_tok(bk["fresh_input"])} · CacheRead {_fmt_tok(bk["cached_read"])} · {_esc(cost_s)}</div>'
                    f'{fx_markup}'
                    '</article>'
                )
            rest = fd["session_list"][len(listed):]
            if rest:
                rest_out = sum(int((r.get("buckets") or {}).get("generated_output") or 0) for r in rest)
                sess_items.append(
                    f'<p class="sub muted" style="padding:6px 14px;margin:0">{len(rest):,} smaller sessions not listed '
                    f'(Out {_fmt_tok(rest_out)} together); <code>tokenblame build --full-feed</code> lists every session.</p>'
                )
            sections.append(
                f'<div class="sub-group"><div class="sub-title">Agent Sessions ({len(fd["session_list"]):,})</div>{"".join(sess_items)}</div>'
            )

        if fd["commit_list"]:
            commit_items = []
            c_listed = fd["commit_list"][:commit_cap] if commit_cap else fd["commit_list"]
            for c in c_listed:
                lanes = ", ".join(c["lanes"])
                rev_badge = '<span class="badge warn">REVERTED</span>' if c.get("reverted_by") else ""
                commit_items.append(
                    f'<article class="obs-item commit-item" data-kind="commit" data-provider="">'
                    f'<span class="badge commit">COMMIT</span>'
                    f'{rev_badge}'
                    f'<code class="oid">{_esc(c["short_oid"])}</code>'
                    f'<span class="muted">{_esc(lanes)} · {_esc(", ".join(c["repos"]))}</span>'
                    f'<div class="item-subj">{_esc(c["subject"])}</div>'
                    '</article>'
                )
            c_rest = len(fd["commit_list"]) - len(c_listed)
            if c_rest > 0:
                commit_items.append(
                    f'<p class="sub muted" style="padding:6px 14px;margin:0">{c_rest:,} earlier commits not listed; '
                    '<code>tokenblame build --full-feed</code> lists every commit.</p>'
                )
            sections.append(
                f'<div class="sub-group"><div class="sub-title">Commits ({len(fd["commit_list"]):,})</div>{"".join(commit_items)}</div>'
            )

        if not sections:
            continue

        ep_pill = f'<span>{fd["episodes"]} outcomes</span>' if (not is_public and fd["episodes"] > 0) else ""
        feed_html.append(
            f'<details class="day-group" data-day="{_esc(fd["day"])}" data-default-open="{def_open}"{open_attr}>'
            f'<summary class="day-head">'
            f'<h3>{_esc(fd["day"])}</h3>'
            f'<div class="day-pills">'
            f'<span>{fd["commits"]} commits</span>'
            f'{ep_pill}'
            f'<span>{len(fd["session_list"])} sessions</span>'
            f'<span>Out <b>{_fmt_tok(fd["generated_output"])}</b></span>'
            f'<span>Fresh {_fmt_tok(fd["fresh_input"])}</span>'
            f'<span>Est {_cost_text(fd.get("cost_usd"))}</span>'
            f'</div></summary>'
            f'<div class="day-items">{"".join(sections)}</div>'
            '</details>'
        )

    dur = totals.get("durability") or {}
    commit_surv = dur.get("commit_survival_pct", 100.0)
    cohorts = dur.get("cohorts") or {}
    t30 = cohorts.get("t30d") or {}
    line_surv = dur.get("line_survival_30d_pct")
    hero_value, hero_label = ((line_surv, "30d Line Survival (HEAD)") if line_surv is not None
                              else (commit_surv, "AI Non-Reverted Commits"))

    def _cov_txt(c: dict[str, Any], unit: str) -> str:
        """Compact sampled-coverage detail; legacy dicts without counters say so instead of guessing."""
        if "measured_commits" not in c:
            return "coverage unknown (legacy cache)"
        measured = int(c.get("measured_commits") or 0)
        eligible = int(c.get("matured_commits", c.get("eligible_commits")) or 0)
        coverage = f"{100 * measured / eligible:.1f}%" if eligible else "coverage unknown"
        ex = c.get("excluded_paths") or {}
        parts = [
            f"{measured}/{eligible} {unit} measured ({coverage})",
            f"{int(c.get('measured_paths') or 0)}/{int(c.get('selected_paths') or 0)} selected paths measured "
            f"(of {int(c.get('changed_paths') or 0)} changed)",
        ]
        ex_n = sum(int(ex.get(k) or 0) for k in ("extension", "size", "cap"))
        if ex_n:
            parts.append(
                f"{ex_n} paths excluded (ext {int(ex.get('extension') or 0)}, size {int(ex.get('size') or 0)}, cap {int(ex.get('cap') or 0)})"
            )
        if int(c.get("unobserved_lines") or 0):
            parts.append(f"{int(c['unobserved_lines'])} lines unobserved")
        if int(c.get("unobserved_paths") or 0):
            parts.append(f"{int(c['unobserved_paths'])} paths unobserved")
        if c.get("fallback_used"):
            parts.append(f"squash-fallback used ({int(c.get('fallback_commits') or 0)} commits)")
        if int(c.get("pending_unmerged_commits") or 0):
            parts.append(
                f"{int(c['pending_unmerged_commits'])} PENDING_UNMERGED commits "
                f"({int(c.get('pending_unmerged_lines') or 0):,} lines excluded)"
            )
        return ", ".join(parts)

    head_cov_d = {**(dur.get("sampled_30d_coverage") or {}), "unobserved_lines": dur.get("sampled_30d_unobserved_lines") or 0}
    details = []
    if line_surv is not None:
        details.append(
            f"current-head 30d: {line_surv}% ({int(dur.get('sampled_30d_surviving_lines') or 0):,}/"
            f"{int(dur.get('sampled_30d_added_lines') or 0):,} lines) · {_cov_txt(head_cov_d, 'recent commits')}"
        )
    if t30.get("retention_pct") is not None:
        details.append(
            f"t+30d snapshot: {t30['retention_pct']}% "
            f"({int(t30.get('surviving_lines') or 0)}/{int(t30.get('added_lines') or 0)} sampled lines; "
            f"{t30.get('matured_commits', 0)} matured, {t30.get('not_yet_commits', 0)} notYet; "
            f"{_cov_txt({**t30}, 'matured commits')})"
        )
    if details:
        details.append(f"pending_unmerged_lines {int(dur.get('pending_unmerged_lines') or 0):,}")
    else:
        cov = t30 if t30.get("unobserved_lines") else head_cov_d
        details.append(f"line retention unavailable (0 observed lines; {_cov_txt(cov, 'commits')})")
    by_type = dur.get("line_survival_30d_by_repo_type") or {}
    if by_type:
        parts = [
            f"{t} {row['pct']}% ({int(row.get('surviving_lines') or 0):,}/{int(row.get('added_lines') or 0):,})"
            for t, row in sorted(by_type.items()) if isinstance(row, dict) and row.get("pct") is not None
        ]
        if parts:
            details.append("by repo type: " + ", ".join(parts))
    if line_surv is not None:
        details.append(f"{commit_surv}% non-reverted")
    details.append(f"{dur.get('ai_reverted_commits', 0)} reverted")
    line_surv_txt = " · ".join(details)
    cal = totals.get("claude_stats_cache_calibration") or {}
    if cal.get("status") == "MEASURED" and cal.get("ratio"):
        line_surv_txt_cal = (
            f"stats-cache.json overcounts {cal['ratio']}x vs deduplicated transcripts over "
            f"{int(cal.get('overlap_days') or 0)} overlap days (never added to totals)"
        )
    else:
        line_surv_txt_cal = ""
    eyebrow_txt = (
        "TokenBlame · Multi-Agent Token & Patch Survival Observatory · Shareable Redacted Edition · Zero Private Paths"
        if ir.get("shareable_redacted")
        else (
            "TokenBlame · Multi-Agent Token & Patch Survival Observatory · Offline · 4-Bucket & Read-Only Git Blame"
            if is_public
            else "TokenBlame · 3-Layer AI Engineering Observatory · Offline · 4-Bucket & 4-Tier Attributed"
        )
    )
    subtitle_tail = (
        "Multi-Agent SQLite Archive · Read-Only Git Blame"
        if is_public
        else "Multi-Agent Archive + Outcome Ledger"
    )
    kpi6_html = (
        f'<div class="kpi"><strong>{ir.get("discovered_repos_count", 0):,} / {totals["commits"]:,}</strong>'
        f'<span>Git Repos / Commits</span>'
        f'<small>{totals["measured_4bucket_sessions"]:,} model-day rows · {purged_files} purged archived</small></div>'
        if is_public
        else f'<div class="kpi"><strong>{totals["commits"]:,} / {totals["episodes"]} / {totals.get("handoffs", 0)}</strong>'
             f'<span>Commits / Episodes / Handoffs</span>'
             f'<small>{totals["measured_4bucket_sessions"]:,} model-day rows · {purged_files} purged archived</small></div>'
    )

    cb = totals.get("causality_breakdown") or {}
    link_parts = [
        f'<b>{cb.get("EXACT_TRANSCRIPT_OID", 0)}</b> EXACT_TRANSCRIPT_OID (Writer v3 primary exact proof)',
        f'<b>{cb.get("EXACT_HOOK_OID", 0)}</b> Legacy 1:1 Hook (opt-in)',
        f'<b>{cb.get("GIT_SHA_META", 0)}</b> SHA Meta',
        f'<b>{cb.get("TIME_WINDOW_HEURISTIC", 0)}</b> Time Heuristic',
    ]
    if not is_public or int(cb.get("EPISODE_DAY_MATCH") or 0) > 0:
        link_parts.append(f'<b>{cb.get("EPISODE_DAY_MATCH", 0)}</b> Day Episode')
    if int(cb.get("RESULT_FILE") or 0) > 0:
        link_parts.append(f'<b>{cb.get("RESULT_FILE", 0)}</b> Result File')
    pc = totals.get("pricing_coverage") or {}
    user_file_n = int(pc.get("user_file_sessions") or 0)
    user_file_txt = f" · <b>{user_file_n:,}</b> user pricing file" if user_file_n else ""
    est_n = int(pc.get("estimated_sessions") or 0)
    est_usd = (totals.get("cost_subtotals") or {}).get("estimated_usd")
    est_txt = (f" · <b>{est_n:,}</b> alias/estimated ({_cost_text(est_usd)} separate subtotal)" if est_n else "")
    notice_sentences = [
        f'<strong>Integrity &amp; Epistemic Separation:</strong> Linkage Strength Tiers: {" · ".join(link_parts)}.',
        f'Pricing coverage: <b>{pc.get("official_sessions", 0):,}</b> official · <b>{pc.get("alias_or_fast_sessions", 0):,}</b> alias/fast{user_file_txt}{est_txt} · <b>{pc.get("unpriced_sessions", 0):,}</b> unpriced ({pc.get("unpriced_output_pct", 0.0)}% generated output excluded from USD sum).{driver_txt}',
    ]
    if int(totals.get("unexposed_sessions") or 0) > 0:
        est = totals.get("estimated_transcript") or {}
        notice_sentences.append(
            f'Legacy Antigravity IDE ({totals["unexposed_sessions"]} convs, {totals["unexposed_turns"]:,} turns) stays isolated from measured sums — separated <code>ESTIMATED_TRANSCRIPT</code> side ledger: <b>{_fmt_tok(est.get("est_input_tokens", 0))}</b> est-in / <b>{_fmt_tok(est.get("est_output_tokens", 0))}</b> est-out ({est.get("attributed_repo_sessions", 0)} repo-attributed).'
        )
    if int(totals.get("codex_sqlite_only_threads") or 0) > 0:
        diag = totals.get("codex_sqlite_diagnostics") or {}
        ratio = diag.get("sqlite_to_rollout_ratio")
        comparison = (f' On {int(diag.get("overlap_threads") or 0):,} overlapping threads, SQLite reported '
                      f'{ratio:.2f}× the rollout token total. This ratio cannot calibrate missing rollouts.'
                      if ratio is not None else "")
        notice_sentences.append(
            f'Codex SQLite-only threads ({totals["codex_sqlite_only_threads"]:,}) report '
            f'{_fmt_tok(int(totals.get("codex_sqlite_cumulative_tokens_unbucketed") or 0))} cumulative '
            f'<code>threads.tokens_used</code> tokens. These may be inflated and are excluded from exact '
            f'4-bucket totals and USD.{comparison}'
        )
        roles = totals.get("codex_roles") or {}
        ar, wk = roles.get("auto_review") or {}, roles.get("worker") or {}
        if ar or wk:
            notice_sentences.append(
                f'Of those, {int(wk.get("sqlite_only_threads") or 0):,} are worker threads '
                f'({_fmt_tok(int(wk.get("sqlite_only_tokens") or 0))} tokens) and '
                f'{int(ar.get("sqlite_only_threads") or 0):,} are <code>codex-auto-review</code> approval-review overhead '
                f'({_fmt_tok(int(ar.get("sqlite_only_tokens") or 0))} tokens); per-model split in <code>totals.codex_sqlite_only_by_model</code>.'
            )
    nc = ir.get("nocheat_summary")
    if isinstance(nc, dict) and int(nc.get("total") or 0) > 0:
        ncv = nc.get("verdicts") or {}
        notice_sentences.append(
            f'NoCheat Pre-Merge Gate: <b>{nc["total"]}</b> receipts (<b>{ncv.get("PASS", 0)}</b> PASS · <b>{ncv.get("BLOCK", 0)}</b> BLOCK · <b>{ncv.get("ABSTAIN", 0)}</b> ABSTAIN · {int(nc.get("survived_mutants_flagged") or 0)} surviving mutants caught).'
        )
    notice_html = " ".join(notice_sentences)

    # A receipt count alone cannot diagnose a missing transcript link.
    receipts_n = cb.get("provenance_receipts_count")
    verified_n = int((ab.get("VERIFIED_OUTCOME") or {}).get("sessions") or 0)
    verified_zero_html = ""
    if receipts_n is not None and verified_n == 0 and int(totals.get("measured_4bucket_sessions") or 0) > 0:
        vz_txt = ('<strong>No verified outcomes.</strong> No exact transcript link qualified. '
                  f'{int(receipts_n):,} provenance receipt{"" if int(receipts_n) == 1 else "s"} recorded. '
                  'Writer v3 uses hooks as discovery hints by default. Legacy exact links require opt-in.')
        verified_zero_html = f'<div class="notice" id="verified-zero">{vz_txt}</div>'

    # Two-tier telemetry (IR keys from the joiner; recomputed from the feed for an IR built before v2.3)
    tiers = {k: ir[k] for k in ("prefix_health", "loop_inflation") if k in ir}
    if not tiers:
        tiers = telemetry_tiers([s for fd in ir.get("feed", []) for s in fd.get("session_list", [])])
    telemetry_html = _telemetry_section(tiers)
    quota_sec = _quota_section(quota if quota is not None else ir.get("quota"))
    quota_html = f"\n\n  {quota_sec}" if quota_sec else ""
    eff_sec = _surviving_efficiency_section(ir.get("surviving_efficiency"))
    eff_html = f"\n\n  {eff_sec}" if eff_sec else ""
    bloat_sec = _bloat_section(ir.get("bloat"))
    bloat_html = f"\n\n  {bloat_sec}" if bloat_sec else ""

    # Fail closed: "none detected" only when episodes were actually loaded; 0 loaded is not a clean bill.
    n_episodes = int(totals.get("episodes") or 0)
    burden_empty_html = (
        "<p class=muted>No high-burden episodes detected.</p>" if n_episodes > 0
        else "<p class=muted><b>UNWIRED / UNMEASURED (0 episodes loaded)</b>: burden and oracle discipline are "
             "not measured by this build.</p>"
    )
    # rc5 (D-A): commits counted without an author filter are never shown silently (both views).
    _af = totals.get("author_filter") or {}
    author_banner_html = (
        f'\n    <div class="sub" role="alert" style="color:var(--warn);font-weight:700">'
        f'&#9888; Author filter {_esc(_af.get("status", ""))} (source={_esc(_af.get("source", ""))}): '
        f'{_esc(_af["warning"])}</div>'
        if _af.get("warning") else ""
    )
    for w in totals.get("format_warnings") or []:
        author_banner_html += (f'\n    <div class="sub" role="alert" style="color:var(--warn);font-weight:700">'
                               f'&#9888; {_esc(warning_text(w))}</div>')
    if unsplit_text(totals["measured_buckets"]):
        author_banner_html += f'\n    <div class="sub">{_esc(unsplit_text(totals["measured_buckets"]))}</div>'
    if totals.get("claude_background"):
        author_banner_html += f'\n    <div class="sub">{_esc(background_text(totals["claude_background"]))}</div>'
    for u in totals.get("unrecorded_buckets") or []:
        author_banner_html += f'\n    <div class="sub">{_esc(unrecorded_text(u))}</div>'
    src = totals.get("outcome_sources") or {}
    src_parts = []
    for key in ("episodes", "handoffs"):
        row = src.get(key)
        if isinstance(row, dict):
            state = "wired" if row.get("wired") else "UNWIRED"
            src_parts.append(f"{key}: {_esc(row.get('env', ''))} {state}, {int(row.get('loaded') or 0)} loaded")
    sources_html = f'<p class="muted">Outcome sources · {" · ".join(src_parts)}</p>' if src_parts else ""
    right_panel_html = (
        '<div class="panel">'
        '<h2>Repository Survival &amp; Burn Leaderboard</h2>'
        f'{"".join(repo_cards) or "<p class=muted>No Git repositories with measured sessions yet.</p>"}'
        '</div>'
        if is_public
        else '<div class="panel">'
             '<h2>D3 Burden &amp; Unverified Oracle Episodes</h2>'
             f'{"".join(burden_cards) or burden_empty_html}'
             f'{sources_html}'
             '</div>'
    )
    outcomes_btn = '' if is_public else '<button type="button" class="kind-btn" data-kind="episode" aria-pressed="false">Outcomes</button>'
    search_placeholder = (
        "Filter by model, commit subject, OID, or repo (/ to focus)"
        if is_public
        else "Filter by model, commit subject, OID, repo, lane, or episode (/ to focus)"
    )

    present_providers = {m.get("provider") for m in ir.get("models") or []} | {
        s.get("provider") for fd in ir.get("feed") or [] for s in fd.get("session_list", [])
    }
    _extra_provs = [
        (p, lbl, fg, rgb) for p, lbl, fg, rgb in (
            ("copilot", "Copilot CLI", "#79c0ff", "121,192,255"),
            ("kilo", "Kilo CLI", "#ffa657", "255,166,87"),
            ("qwen", "Qwen Code", "#a5d6ff", "165,214,255"),
            ("goose", "Goose", "#e2c08d", "226,192,141"),
            ("cline", "Cline", "#d2a8ff", "210,168,255"),
        ) if p in present_providers
    ]
    extra_prov_css = "".join(
        f"\n.badge.prov-{p}{{color:{fg};border-color:rgba({rgb},.35)}}" for p, _lbl, fg, rgb in _extra_provs
    )
    extra_prov_btns = "".join(
        f'\n        <button type="button" class="prov-btn" data-provider="{p}" aria-pressed="false">{lbl}</button>'
        for p, lbl, _fg, _rgb in _extra_provs
    )

    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="{csp}">
<title>TokenBlame v{__version__} — AI Token &amp; Patch Survival Observatory</title>
<style>
:root{{color-scheme:dark;--bg:#070b13;--panel:rgba(16,24,39,.88);--line:#24344d;--muted:#8fa3bf;--text:#eef4ff;--accent:#75e0c2;--accent2:#77a7ff;--warn:#ffb86c;--ok:#50fa7b}}
*{{box-sizing:border-box}}
body{{margin:0;background:radial-gradient(circle at 10% -5%,#152b4a,transparent 36rem),radial-gradient(circle at 90% 5%,#123836,transparent 30rem),var(--bg);color:var(--text);font:14px/1.55 ui-sans-serif,system-ui,-apple-system,sans-serif}}
[hidden]{{display:none!important}}
.w{{width:min(1260px,100%);margin:auto;padding:34px 22px 80px}}
.hero,.panel{{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:22px;margin-bottom:20px}}
.eyebrow{{color:var(--accent);font:700 11px ui-monospace,monospace;letter-spacing:.12em;text-transform:uppercase}}
h1{{margin:8px 0 6px;font-size:clamp(26px,4vw,40px);letter-spacing:-.03em}}
h2{{margin:0 0 12px;font-size:17px}}
.sub{{color:var(--muted);font-size:13px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(185px,1fr));gap:12px;margin-top:18px}}
.kpi{{background:rgba(7,11,19,.55);border:1px solid rgba(119,167,255,.22);border-radius:12px;padding:14px}}
.kpi strong{{display:block;font-size:22px;font-variant-numeric:tabular-nums}}
.kpi span{{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}}
.kpi small{{display:block;color:var(--accent);font-size:11px;margin-top:4px}}
.attr-strip{{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;margin-top:14px}}
.attr-card{{padding:11px 13px;border-radius:11px;border:1px solid var(--line);background:rgba(8,14,24,.65)}}
.attr-card.ok{{border-color:rgba(80,250,123,.3)}}
.attr-card.commit{{border-color:rgba(119,167,255,.3)}}
.attr-card.warn{{border-color:rgba(255,184,108,.3)}}
.attr-top{{display:flex;justify-content:space-between;font-size:12px}}
.attr-val{{font-size:15px;font-weight:700;margin-top:3px;font-variant-numeric:tabular-nums}}
.attr-sub{{font-size:11px;color:var(--muted);margin-top:2px}}
.notice{{margin-top:14px;padding:10px 14px;border-radius:10px;background:rgba(255,184,108,.08);border:1px solid rgba(255,184,108,.3);color:#ffd69a;font-size:12px}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{padding:10px 8px;border-bottom:1px solid #1b283c;text-align:left}}
th{{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}}
.num{{text-align:right;font-variant-numeric:tabular-nums}}
tfoot tr.subtotal td{{background:rgba(8,14,24,.55);font-size:12px}}
.tele-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,440px),1fr));gap:14px}}
.tele-card{{min-width:0;padding:14px;border-radius:12px;border:1px solid var(--line);background:rgba(8,14,24,.65)}}
.tele-head{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:baseline;gap:6px 12px}}
.tele-head span{{color:var(--muted);font:11px ui-monospace,monospace}}
.tele-kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin:12px 0}}
.tele-kpi{{padding:10px 12px;border-radius:10px;border:1px solid rgba(119,167,255,.22);background:rgba(7,11,19,.55)}}
.tele-kpi b{{display:block;font-size:18px;font-variant-numeric:tabular-nums}}
.tele-kpi span{{color:var(--muted);font-size:11px}}
.tele-note{{color:var(--muted);font-size:12px;margin:8px 0}}
.table-scroll{{overflow-x:auto;-webkit-overflow-scrolling:touch}}
.tele-table{{min-width:420px}}
.tele-table th,.tele-table td{{padding:7px 8px}}
tfoot tr.subtotal:first-child td{{border-top:1px solid var(--line)}}
.muted{{color:var(--muted)}}
.badge{{display:inline-block;padding:2px 7px;border-radius:999px;font:700 10px ui-monospace,monospace;border:1px solid var(--line);background:#111c2d}}
.badge.ok{{color:var(--ok);border-color:rgba(80,250,123,.35);background:rgba(80,250,123,.1)}}
.badge.warn{{color:var(--warn);border-color:rgba(255,184,108,.35);background:rgba(255,184,108,.1)}}
.badge.commit{{color:var(--accent2);border-color:rgba(119,167,255,.35)}}
.badge.prov-claude{{color:#d4b3ff;border-color:rgba(212,179,255,.35)}}
.badge.prov-codex{{color:#75e0c2;border-color:rgba(117,224,194,.35)}}
.badge.prov-gemini_cli{{color:#77a7ff;border-color:rgba(119,167,255,.35)}}
.badge.prov-antigravity{{color:#ffd166;border-color:rgba(255,209,102,.35)}}
.badge.prov-opencode{{color:#ff9ec4;border-color:rgba(255,158,196,.35)}}{extra_prov_css}
.badge.est{{color:#e7b8ff;border:1px dashed rgba(231,184,255,.75);background:repeating-linear-gradient(135deg,rgba(231,184,255,.10) 0 5px,transparent 5px 10px)}}
.bar-wrap{{display:flex;align-items:center;gap:8px;min-width:110px}}
.bar-fill{{height:7px;border-radius:4px;background:linear-gradient(90deg,var(--accent2),var(--accent))}}
.panel-head{{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:12px;margin-bottom:14px}}
.btn-group{{display:flex;flex-wrap:wrap;gap:6px}}
button{{cursor:pointer;border:1px solid var(--line);background:#0d1524;color:var(--text);padding:6px 11px;border-radius:9px;font-size:12px}}
button[aria-pressed="true"]{{border-color:var(--accent);background:rgba(117,224,194,.14);color:#cafff0}}
.heat-scroll{{overflow-x:auto;padding:4px 0 8px}}
.heat{{display:grid;grid-template-columns:28px repeat(var(--weeks),12px);grid-template-rows:16px repeat(7,12px);gap:3px;width:max-content}}
.month,.weekday{{color:var(--muted);font-size:9px;line-height:12px}}
.weekday{{grid-column:1;text-align:right;padding-right:4px}}
.heat-cell{{width:12px;height:12px;padding:0;border:0;border-radius:3px}}
.heat-cell.selected{{outline:2px solid #ffd166;outline-offset:1px}}
.grid-2{{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:16px}}
.mini-card{{padding:10px 12px;border-radius:10px;border:1px solid #1e2c42;background:rgba(8,13,22,.6);margin-bottom:8px}}
.mini-top{{display:flex;justify-content:space-between;align-items:center;gap:8px}}
.mini-meta{{color:var(--muted);font-size:11px;margin-top:3px}}
.mini-stats{{font-size:12px;margin-top:4px}}
.controls{{position:sticky;top:10px;z-index:10;background:rgba(12,18,30,.95)}}
.toolbar{{display:flex;flex-wrap:wrap;gap:10px;align-items:center}}
input[type="search"]{{flex:1;min-width:220px;padding:9px 12px;border-radius:10px;border:1px solid var(--line);background:#080e19;color:var(--text)}}
.day-group{{margin-bottom:14px;border:1px solid #1b283c;border-radius:12px;overflow:hidden;background:rgba(11,17,29,.6);content-visibility:auto;contain-intrinsic-size:0 56px}}
summary.day-head{{list-style:none;cursor:pointer;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;padding:10px 14px;background:#101a2c;border-left:3px solid var(--accent)}}
summary.day-head::-webkit-details-marker{{display:none}}
.day-head h3{{margin:0;font-size:15px}}
.day-pills{{display:flex;flex-wrap:wrap;gap:10px;font-size:12px;color:var(--muted)}}
.sub-group{{border-top:1px solid #182336}}
.sub-title{{padding:6px 14px;font:700 11px ui-monospace,monospace;text-transform:uppercase;letter-spacing:.08em;color:var(--accent2);background:rgba(16,26,44,.45)}}
.obs-item{{padding:9px 14px;border-top:1px solid #152033;display:flex;flex-wrap:wrap;align-items:center;gap:8px}}
.item-subj,.item-body,.item-stats{{flex-basis:100%;font-size:13px;color:#dbe7fa}}
.item-stats{{font-size:12px;color:var(--muted)}}
.fx-line{{flex-basis:100%;font:11px/1.45 ui-monospace,monospace;color:#b8cbe6;margin-top:3px}}
.oid{{color:var(--accent2)}}
.footer{{color:var(--muted);font:11px ui-monospace,monospace;text-align:center;margin-top:32px}}
</style>
</head>
<body>
<main class="w">
  <header class="hero">
    <div class="eyebrow">{_esc(eyebrow_txt)}</div>
    <h1>TokenBlame &mdash; AI Token &amp; Patch Survival Observatory</h1>{author_banner_html}
    <div class="sub">Generated {_esc(ir["generated_at"])} · Schema {_esc(ir["schema"])} · {ir.get("discovered_repos_count", 0)} Git Repos · {subtitle_tail}</div>
    <div class="kpis">
      <div class="kpi"><strong>{_fmt_tok(gen_out)}</strong><span>Generated Output Tokens</span><small>incl. {_fmt_tok(reas_out)} reasoning/thinking</small></div>
      <div class="kpi"><strong>{_fmt_tok(fresh_in)}</strong><span>Fresh Input Tokens</span><small>uncached + cache write</small></div>
      <div class="kpi"><strong>{_fmt_tok(cached_rd)}</strong><span>Cache Read Tokens</span><small>{cache_hit_pct}% cache hit ratio{(" · " + _esc(line_surv_txt_cal)) if line_surv_txt_cal else ""}</small></div>
      <div class="kpi"><strong>{_cost_text(totals.get("api_equiv_cost_usd"))}</strong><span>Priced API-Equiv Est.</span><small>{(totals.get("pricing_coverage") or {}).get("unpriced_output_pct", 0.0)}% out unpriced · incl. alias/fast{kpi_est_txt}</small></div>
      <div class="kpi"><strong>{hero_value}%</strong><span>{hero_label}</span><small>{_esc(line_surv_txt)}</small></div>
      {kpi6_html}
    </div>
    <div class="attr-strip">{"".join(attr_cards_html)}</div>
    <div class="notice">{notice_html}</div>
    {verified_zero_html}
  </header>

  <section class="panel">
    <div class="panel-head">
      <div>
        <h2>Model Breakdown (4-Bucket Normalized)</h2>
        <div class="sub">Sessions legend: <b>V</b>=Verified · <b>S</b>=SHA-Linked · <b>W</b>=Window-Linked · <b>E</b>=Explore · <b>H</b>=High-Burn No-Commit · <b>N</b>=Non-Git</div>
      </div>
      <div class="btn-group">
        <button type="button" class="prov-btn" data-provider="all" aria-pressed="true">All Providers</button>
        <button type="button" class="prov-btn" data-provider="claude" aria-pressed="false">Claude</button>
        <button type="button" class="prov-btn" data-provider="codex" aria-pressed="false">Codex</button>
        <button type="button" class="prov-btn" data-provider="opencode" aria-pressed="false">OpenCode</button>
        <button type="button" class="prov-btn" data-provider="gemini_cli" aria-pressed="false">Gemini CLI</button>
        <button type="button" class="prov-btn" data-provider="antigravity" aria-pressed="false">Antigravity</button>{extra_prov_btns}
      </div>
    </div>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr><th>Model</th><th>Provider</th><th>Pricing</th><th class="num"><abbr title="Verified / SHA-linked / Window-linked / Explore / High-Burn / Non-Git">Sessions (V/S/W/E/H/N)</abbr></th><th class="num">Fresh Input</th><th class="num">Cache Read</th><th class="num">Generated Output</th><th>Output Share</th><th class="num">Est. Cost</th></tr>
        </thead>
        <tbody id="model-tbody">{"".join(model_rows_html)}</tbody>
        <tfoot>{subtotal_rows_html}</tfoot>
      </table>
    </div>
  </section>

  <section class="panel">
    <div class="panel-head">
      <h2>Multi-Grain Activity Heatmap</h2>
      <div class="btn-group">
        <button type="button" class="grain-btn" data-grain="generated_output" aria-pressed="true">Generated Output</button>
        <button type="button" class="grain-btn" data-grain="fresh_input" aria-pressed="false">Fresh Input</button>
        <button type="button" class="grain-btn" data-grain="commits" aria-pressed="false">Commits</button>
        <button type="button" class="grain-btn" data-grain="cost" aria-pressed="false">Est. Cost ($)</button>
      </div>
    </div>
    <div class="heat-scroll"><div class="heat" style="--weeks:{week_count}">{heat_html}</div></div>{heat_note}
  </section>

  <section class="grid-2">
    <div class="panel">
      <h2>High-Burn No-Commit Radar (Git Repos Only)</h2>
      {"".join(burn_cards) or '<p class="muted">No high-burn uncommitted repo sessions detected.</p>'}
    </div>
    {right_panel_html}
  </section>

  {telemetry_html}{quota_html}{eff_html}{bloat_html}

  <section class="panel controls">
    <div class="toolbar">
      <input id="obs-search" type="search" placeholder="{search_placeholder}">
      <div class="btn-group">
        <button type="button" class="kind-btn" data-kind="all" aria-pressed="true">All</button>
        {outcomes_btn}
        <button type="button" class="kind-btn" data-kind="session" aria-pressed="false">Sessions</button>
        <button type="button" class="kind-btn" data-kind="commit" aria-pressed="false">Commits</button>
      </div>
      <button type="button" id="obs-clear-day" hidden>Clear Day</button>
      <button type="button" id="obs-reset">Reset</button>
    </div>
    <div id="obs-summary" class="sub" style="margin-top:8px"></div>
  </section>

  <section id="feed">{"".join(feed_html)}</section>
  <footer class="footer">tokenblame · Zero network egress · CSP script-src sha256-{script_b64}</footer>
</main>
<script>{INTERACTION_SCRIPT}</script>
</body>
</html>'''
