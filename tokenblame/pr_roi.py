"""Offline costs per linked merged commit and per 100 signed surviving lines.

Supply SessionRecord segments or their IR dicts and commit dicts from one
snapshot. Each segment is one session observation. A commit counts once per
model and once overall, even when multiple models contributed. Costs split
evenly over distinct links. Pending work consumes spend but earns no output.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from hashlib import sha256
import json
import math
import re
from statistics import median

from tokenblame.config import REPO_TYPES, repo_type_overrides
from tokenblame.observations import model_pair
from tokenblame.schema import SessionRecord, normalize_model_id


_VERIFIED = {"EXACT_HOOK_OID", "PATCH_ID_HOOK"}
_HEURISTIC = {"WINDOW_HEURISTIC", "TIME_WINDOW_HEURISTIC", "SHA_META", "GIT_SHA_META"}
_STRATA = ("all", *REPO_TYPES)


def classify_repo_stratum(repo, rules=None):
    """First matching name/path glob wins. Default rules use TOKENBLAME_REPO_TYPES."""
    path = (repo or "").replace("\\", "/").rstrip("/")
    name = path.rsplit("/", 1)[-1]
    if rules is None:
        rules = repo_type_overrides()
    for pattern, kind in rules.items():
        if kind not in REPO_TYPES:
            raise ValueError("invalid repository stratum")
        if fnmatchcase(name, pattern) or fnmatchcase(path, pattern):
            return kind
    words = set(re.split(r"[^a-z0-9]+", name.lower()))
    if words & {"memory", "orchestration"} or {"bot", "state"} <= words:
        return "bot_state"
    if words & {"wiki", "paper", "papers", "docs"}:
        return "static_docs"
    return "software"


def _stratum(commit, session, rules):
    for source in (commit, session):
        kind = source.get("repo_type") or source.get("repo_stratum")
        if kind in REPO_TYPES:
            return kind
        repo = (source.get("repo_root") or source.get("canonical_repo_root")
                or source.get("repo_name") or source.get("repo"))
        repos = source.get("repos") or (source.get("repos_csv") or "").split(",")
        if not repo and len(repos) == 1:
            repo = next(iter(repos))
        if repo:
            return classify_repo_stratum(repo, rules)
    return "software"


def _model(raw):
    key = normalize_model_id(raw or "")
    pair = model_pair(raw or "")
    if pair:
        return pair
    # Unknown pricing keys can contain arbitrary private text.
    opaque = "model-" + sha256(key.encode()).hexdigest()[:16] if key else "unknown"
    return opaque, opaque


def _finite(value):
    try:
        if type(value) in (int, float) and math.isfinite(value) and value >= 0:
            return float(value)
    except OverflowError:
        pass
    return None


def _price(segment, row):
    if isinstance(segment, SessionRecord):
        if segment.imported_cost_usd is None:
            buckets = segment.buckets
            for n in (buckets.uncached_input, buckets.cache_write, buckets.cached_read,
                      buckets.visible_output, buckets.reasoning_output):
                if type(n) is not int or n < 0:
                    return None
        try:
            return _finite(segment.session_cost_usd())
        except ArithmeticError:
            return None
    if (row.get("status", "MEASURED") != "MEASURED"
            or row.get("bucket_fidelity", "4_bucket") != "4_bucket"
            or row.get("pricing_source") == "unpriced"):
        return None
    return _finite(row.get("api_equiv_cost_usd", row.get("cost_usd")))


def _ratio(cost, denominator, unit=1):
    if cost is None or denominator is None or denominator <= 0:
        return None
    try:
        result = cost / (denominator / unit)
        return None if cost and result == 0 else _finite(result)
    except OverflowError:
        return None


def _merge_state(c):
    statuses = (c.get("status"), c.get("survival_status"), c.get("merge_status"))
    flags = (c.get("merged"), c.get("is_merged"), c.get("reachable_from_target"),
             c.get("reachable"), c.get("reachable_from_head"),
             c.get("reachable_from_main"), c.get("is_ancestor"))
    if "PENDING_UNMERGED" in statuses or c.get("pending_unmerged") or any(v is False for v in flags):
        return "pending"
    # The signed HEAD observation is set only after the ancestry check.
    if ("MERGED" in statuses or any(v is True for v in flags)
            or type(c.get("surviving_lines", c.get("surviving"))) is int):
        return "merged"
    return "unknown"


@dataclass
class _Group:
    prices: list = field(default_factory=list)
    commits: dict = field(default_factory=dict)

    def row(self):
        prices = [p for p in self.prices if p is not None]
        missing = len(self.prices) - len(prices)
        try:
            usd = math.fsum(prices)
        except OverflowError:
            usd = None
        complete = usd if not missing else None
        counts = Counter()
        lines, added, rounds = [], [], []
        zero = 0
        for c in self.commits.values():
            state = _merge_state(c)
            counts[state] += 1
            if state != "merged":
                continue
            n = c.get("surviving_lines", c.get("surviving"))
            if type(n) is int:
                lines.append(n)
            if c.get("reverted_by") or (type(n) is int and n <= 0):
                zero += 1
            a = c.get("added_lines", c.get("added"))
            if type(a) is int and a >= 0:
                added.append(a)
            r = c.get("rounds_to_merge")
            if type(r) is int and 0 <= r < 2**63:
                rounds.append(r)
        merged = counts["merged"]
        net = sum(lines) if len(lines) == merged else None
        return {
            "sessions": len(self.prices),
            "priced_sessions": len(prices),
            "unpriced_sessions": missing,
            "linked_merged_commits": merged,
            "pending_unmerged_commits": counts["pending"],
            "unknown_merge_commits": counts["unknown"],
            "reverted_or_zero_commits": zero,
            "added_lines_total": sum(added) if len(added) == merged else None,
            "net_surviving_lines": net,
            "surviving_lines_positive_sum": sum(max(n, 0) for n in lines) if net is not None else None,
            "median_rounds_to_merge": median(rounds) if rounds else None,
            "rounds_observed": len(rounds),
            "usd_numerator": usd,
            "surviving_lines_denominator": net,
            "merged_commits_denominator": merged,
            "excluded_unpriced_sessions": missing,
            "apparent_cost_per_session_usd": _ratio(usd, len(prices)),
            "effective_cost_per_100_surviving_loc_usd": _ratio(complete, net, 100),
            "effective_cost_per_merged_commit_usd": _ratio(complete, merged),
        }


def _index(commits):
    index, keys = {}, []
    items = commits.items() if isinstance(commits, Mapping) else enumerate(commits)
    for i, c in items:
        oid = c.get("oid") or (i if isinstance(commits, Mapping) else ("index", i))
        if oid in index and index[oid] != c:
            raise ValueError("conflicting commit observations for one OID")
        index[oid] = c
        keys.append(oid)
    return index, keys


def _tier(s, c, oid):
    tier = s.get("causality_tier")
    evidence = c.get("causality_tier", c.get("attribution_tier", tier))
    if tier in _HEURISTIC or evidence in _HEURISTIC:
        return "HEURISTIC" if tier in _HEURISTIC or tier in _VERIFIED else None
    if tier in _VERIFIED and evidence in _VERIFIED:
        # A legacy hook segment can also carry SHA metadata in linked_oids.
        if tier == "EXACT_HOOK_OID" and s.get("provenance_oids") and oid not in s["provenance_oids"]:
            return None
        # Standalone SessionRecord inputs can have just the tier and linked_oids.
        # The joiner supplies an explicit subset when it recovers patch links.
        if tier == "PATCH_ID_HOOK" and s.get("patch_id_oids") and oid not in s["patch_id_oids"]:
            return None
        return "HOOK_OR_PATCH"
    return None


def compute_surviving_roi(sessions, commits, *, include_heuristics=False, stratum=None):
    """Return selected overall/by_model rows and the explicit by_stratum breakdown.

    Only linked segments with an admitted causality tier enter a view. Index-only
    observation rows require enrichment with tier and price to yield measured ROI.
    A segment spanning strata appears in each touched row, once in 'all'.
    Missing or ambiguous facts never supply measured output.
    """
    selected = "software" if stratum is None else stratum
    if selected not in _STRATA:
        raise ValueError("invalid repository stratum")
    index, keys = _index(commits)
    rules = repo_type_overrides()
    groups = defaultdict(_Group)
    labels = defaultdict(dict)
    assigned = {}
    for segment in sessions:
        s = vars(segment) if isinstance(segment, SessionRecord) else segment
        if s.get("session_json"):
            # Store facts retain links and higher precision prices in the full IR.
            s = {**s, **json.loads(s["session_json"])}
        oids = set(s.get("linked_oids") or ())
        if not oids:
            for i in s.get("commit_indices") or ():
                if type(i) is not int or not 0 <= i < len(keys):
                    raise ValueError("invalid commit index")
                oids.add(keys[i])
        if not oids:
            continue
        links = defaultdict(dict)
        for oid in oids:
            c = index.get(oid, {})
            tier = _tier(s, c, oid)
            if not tier or (tier == "HEURISTIC" and not include_heuristics):
                continue
            kind = _stratum(c, s, rules)
            if assigned.setdefault((tier, oid), kind) != kind:
                raise ValueError("conflicting repository strata for one OID")
            links[tier, kind][oid] = c
            links[tier, "all"][oid] = c
        if not links:
            continue
        model, display = _model(s.get("model") or s.get("session_model_id"))
        price = _price(segment, s)
        for (tier, kind), linked in links.items():
            labels[tier][model] = display
            share = price * (len(linked) / len(oids)) if price is not None else None
            if price and share == 0:
                share = None
            for key in (None, model):
                group = groups[tier, kind, key]
                group.prices.append(share)
                group.commits.update(linked)

    def view(tier):
        strata = {}
        for kind in _STRATA:
            models = {m: groups[tier, kind, m].row() for m in sorted(labels[tier])
                      if (tier, kind, m) in groups}
            strata[kind] = {"overall": groups[tier, kind, None].row(), "by_model": models}
        return {"tier": tier, "stratum": selected, "model_mapping": labels[tier],
                "by_stratum": strata, **strata[selected]}

    report = view("HOOK_OR_PATCH")
    if include_heuristics:
        report["heuristic_tier"] = view("HEURISTIC")
    return report


def format_roi_table(roi_report, *, as_markdown=True):
    """Render only aggregate numbers, fixed labels and public or opaque model IDs."""
    headers = ["Tier / stratum", "Model", "Priced USD", "Surviving / added", "Merged",
               "Median rounds", "USD/session", "USD / 100 surviving LoC", "USD / merged commit"]
    rows = [headers]
    if as_markdown:
        rows.append(["---"] * len(headers))

    def number(n):
        return str(n) if type(n) in (int, float) else "?"

    def money(n, denominator):
        if _finite(n) is None:
            return f"UNMEASURED (n={number(denominator)})"
        return f"{n:.2f}" if n == 0 or 0.005 <= n < 1e9 else f"{n:.4g}"

    def render(label, model, r):
        net = r["surviving_lines_denominator"]
        merged = r["merged_commits_denominator"]
        priced = r["priced_sessions"]
        cost = money(r["usd_numerator"] if priced else None, priced)
        if r["unpriced_sessions"]:
            cost += f" ({number(r['unpriced_sessions'])} unpriced)"
        rows.append([label, model, cost, f"{number(net)} / {number(r['added_lines_total'])}",
                     number(merged), number(r["median_rounds_to_merge"]) if r["rounds_observed"]
                     else "UNMEASURED (n=0)", money(r["apparent_cost_per_session_usd"], priced),
                     money(r["effective_cost_per_100_surviving_loc_usd"], net),
                     money(r["effective_cost_per_merged_commit_usd"], merged)])

    for tier, view in (("HOOK_OR_PATCH", roi_report), ("HEURISTIC", roi_report.get("heuristic_tier"))):
        if view is None:
            continue
        selected = view["stratum"]
        if selected not in _STRATA:
            raise ValueError("invalid repository stratum")
        for m, row in view["by_model"].items():
            public = m if re.fullmatch(r"model-[0-9a-f]{16}", m) else _model(m)[0]
            render(f"{tier} / {selected}", public, row)
        for kind in dict.fromkeys((selected, "software", "all")):
            render(f"{tier} / {kind}", "Total", view["by_stratum"][kind]["overall"])
    if as_markdown:
        return "\n".join("| " + " | ".join(row) + " |" for row in rows)
    return "\n".join("\t".join(row) for row in rows)
