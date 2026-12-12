"""gwl-token-ledger/1.1 schema, 4-Bucket accounting, and verified 2026 cost estimator."""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
import os
import re
from typing import Any, Optional
import sys
import zoneinfo

SCHEMA_VERSION = "gwl-token-ledger/2.0"

_TZ_NOTE_SHOWN = False


def _tz_database_missing() -> bool:
    """True when the platform has no IANA tz database at all (e.g. Windows without tzdata)."""
    try:
        zoneinfo.ZoneInfo("Etc/UTC")
    except Exception:
        return True
    return False


def resolve_local_tz(tz_name: str | None = None) -> dt.tzinfo:
    """Resolve effective timezone: explicit arg > TOKENBLAME_TZ env > OS local tz > UTC.

    Zero runtime dependencies: UTC never needs a tz database, and when the platform has none
    (Windows without the optional tzdata package) a named zone falls back to the OS local
    offset with a one-line stderr note instead of failing. A genuinely invalid name still raises.
    """
    global _TZ_NOTE_SHOWN
    chosen = (tz_name or os.environ.get("TOKENBLAME_TZ") or "").strip()
    if chosen:
        if chosen.upper() in ("UTC", "ETC/UTC", "Z"):
            return dt.timezone.utc
        try:
            return zoneinfo.ZoneInfo(chosen)
        except Exception:
            if not _tz_database_missing():
                raise
            if not _TZ_NOTE_SHOWN:
                _TZ_NOTE_SHOWN = True
                print(f"tokenblame: no IANA tz database (install 'tzdata' to use {chosen!r}); "
                      "using the OS local offset", file=sys.stderr)
    local_tz = dt.datetime.now().astimezone().tzinfo
    return local_tz if local_tz is not None else dt.timezone.utc

# Exact verified 2026 API List-Price per 1M tokens in USD:
# (uncached_input, cache_write, cache_read, generated_output, pricing_source)
MODEL_RATE_CARD_PER_1M: dict[str, tuple[float, float, float, float, str]] = {
    # Anthropic Claude family (dots normalized to dashes at lookup)
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00, "official_snapshot"),
    "claude-opus-5": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-8": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-7": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-6": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-5": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-20250514": (15.00, 18.75, 1.50, 75.00, "official_snapshot"),
    "claude-3-opus-20240229": (15.00, 18.75, 1.50, 75.00, "official_snapshot"),
    "claude-sonnet-5-5": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-4-6": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-4-5": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-4-20250514": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-3-5-sonnet-20241022": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-5": (2.00, 2.50, 0.20, 10.00, "official_snapshot"),
    "claude-haiku-5-5": (1.00, 1.25, 0.10, 5.00, "official_snapshot"),
    "claude-haiku-4-5": (1.00, 1.25, 0.10, 5.00, "official_snapshot"),
    "claude-haiku-4-5-20251001": (1.00, 1.25, 0.10, 5.00, "official_snapshot"),
    "claude-3-5-haiku-20241022": (0.80, 1.00, 0.08, 4.00, "official_snapshot"),
    # OpenAI / Codex family
    "gpt-5.6-sol": (5.00, 6.25, 0.50, 30.00, "official_snapshot"),
    "gpt-daybreak-blue-latest": (5.00, 6.25, 0.50, 30.00, "verified_sol_alias"),
    "gpt-6-sol": (2.00, 2.50, 0.20, 10.00, "official_snapshot"),
    "gpt-6.1-sol": (2.00, 2.50, 0.10, 10.00, "official_snapshot"),
    "gpt-6.2-sol": (2.00, 2.50, 0.10, 10.00, "sol_tier_alias"),
    "gpt-6-astra": (10.00, 12.50, 1.00, 50.00, "official_snapshot"),
    "gpt-6.2-astra": (10.00, 12.50, 1.00, 50.00, "astra_tier_alias"),
    "gpt-5.4": (2.50, 2.50, 0.25, 10.00, "tier_alias"),
    "gpt-5.5": (2.50, 2.50, 0.25, 10.00, "tier_alias"),
    "gpt-5.1-codex-max": (2.50, 2.50, 0.25, 10.00, "tier_alias"),
    "gpt-5.1-codex": (2.50, 2.50, 0.25, 10.00, "tier_alias"),
    "gpt-5.4-mini": (0.30, 0.30, 0.03, 1.20, "tier_alias"),
    # Google Gemini family
    "gemini-2.5-pro": (1.25, 1.25, 0.125, 10.00, "official_snapshot"),
    "gemini-3-pro-preview": (2.00, 2.00, 0.20, 12.00, "official_snapshot"),
    "gemini-3.1-pro": (2.00, 2.00, 0.20, 12.00, "official_snapshot"),
    "gemini-3-flash-preview": (0.50, 0.50, 0.05, 3.00, "official_snapshot"),
    # v2.2.4 (audit B1): Standard paid *text* tier from the staged Google AI Studio pricing capture
    # (https://aistudio.google.com/docs/pricing#gemini-2.5-flash, captured 2026-12-01): $0.30 in /
    # $2.50 out / $0.03 cached read per 1M. Audio ($1.00 in, $0.10 cached) is not modelled, Batch and
    # Free tiers were not opened, and there is no per-request date/route, so this is an explicit
    # assumption, not an `official_snapshot`.
    "gemini-2.5-flash": (0.30, 0.30, 0.03, 2.50, "standard_text_assumed"),
    # v2.4 API-equivalent ESTIMATES (pricing_source "alias_estimated", own badge and own subtotal). The rates are
    # the public list prices cited in PRICING_REFERENCES; they stay estimates because the logged sessions run on
    # subscription plans and the logged model ids carry effort/tier suffixes no API price list names.
    "claude-fable-5-2": (8.00, 10.00, 0.20, 40.00, "alias_estimated"),
    "claude-fable-5-1": (10.00, 12.50, 0.25, 50.00, "alias_estimated"),
    "claude-fable-5": (10.00, 12.50, 1.00, 50.00, "alias_estimated"),
    # Gemini 4: implicit caching only (no cache-write charge listed), so the cache_write bucket is priced as input.
    "gemini-4-neon": (3.00, 3.00, 0.15, 15.00, "alias_estimated"),
    "gemini-4-carbon": (4.00, 4.00, 0.20, 20.00, "alias_estimated"),
    "gemini-4-hydrogen": (1.50, 1.50, 0.075, 7.50, "alias_estimated"),
    "gemini-4-argon": (4.00, 4.00, 0.20, 20.00, "alias_estimated"),
}
ESTIMATED_PRICING_SOURCE = "alias_estimated"

_CLAUDE_PRICING_URL = "https://platform.claude.com/docs/en/about-claude/pricing"
_GEMINI_PRICING_URL = "https://aistudio.google.com/docs/pricing"
_CLAUDE_RULE = ("Claude API list price of this model id (base input; 5-minute cache write for the cache_write bucket; "
                "cache hit; output). Estimate, not a bill: sessions run on a subscription plan and the logs do not "
                "split 5-minute from 1-hour cache writes.")
_GEMINI_RULE = ("Gemini Developer API paid tier, Standard price of the base model id (input; context-caching read; "
                "output incl. thinking). Implicit caching only, so cache writes are priced as input. Logged ids with "
                "an effort suffix (-minimal/-low/-medium/-high/-xhigh/-max/-default) or the -tiered infix map to the "
                "base id. Estimate, not a bill: sessions run on a subscription plan (Antigravity, OpenCode).")
# Where every alias/estimated rate comes from. `source_url` + `captured` (YYYY-MM-DD) cite a public price page;
# `basis: "estimated"` with no URL means no public price exists and `rule` says how the rate was chosen.
PRICING_REFERENCES: dict[str, dict[str, Optional[str]]] = {
    "claude-fable-5-2": {"source_url": _CLAUDE_PRICING_URL, "captured": "2026-12-11",
                         "basis": "official_reference", "rule": _CLAUDE_RULE},
    "claude-fable-5-1": {"source_url": _CLAUDE_PRICING_URL, "captured": "2026-12-11",
                         "basis": "official_reference", "rule": _CLAUDE_RULE},
    "claude-fable-5": {"source_url": _CLAUDE_PRICING_URL, "captured": "2026-12-11",
                       "basis": "official_reference", "rule": _CLAUDE_RULE},
    "gemini-4-neon": {"source_url": _GEMINI_PRICING_URL, "captured": "2026-12-11",
                      "basis": "official_reference", "rule": _GEMINI_RULE},
    "gemini-4-carbon": {"source_url": _GEMINI_PRICING_URL, "captured": "2026-12-11",
                        "basis": "official_reference", "rule": _GEMINI_RULE},
    "gemini-4-hydrogen": {"source_url": _GEMINI_PRICING_URL, "captured": "2026-12-11",
                          "basis": "official_reference", "rule": _GEMINI_RULE},
    "gemini-4-argon": {"source_url": _GEMINI_PRICING_URL, "captured": "2026-12-11", "basis": "official_reference",
                       "rule": _GEMINI_RULE + " Argon is listed as deprecated at the Carbon price ($4/$20); the page "
                               "says requests route to gemini-4-carbon at Carbon rates from 2026-12-15. Earlier "
                               "$2/$10 rates reported by third-party pages are unverified and not applied."},
    "gemini-4-hydrogen-tiered": {"source_url": None, "captured": None, "basis": "estimated",
                                 "rule": "No public price for a '-tiered' Hydrogen variant: priced as "
                                         "gemini-4-hydrogen."},
    "gemini-4-*-<effort>": {"source_url": None, "captured": None, "basis": "estimated",
                            "rule": "No public price per effort level: an effort-suffixed id is priced as its base "
                                    "gemini-4 model (thinking tokens are already billed as output there)."},
}
# gemini-4-<variant>[-tiered][-<effort>] -> gemini-4-<variant>
_GEMINI4_ALIAS = re.compile(r"^(gemini-4-(?:neon|carbon|hydrogen|argon))(?:-tiered)?"
                            r"(?:-(?:minimal|low|medium|high|xhigh|max|default))?$")

_ANTHROPIC_FAST_ELIGIBLE = frozenset({"claude-opus-4-8", "claude-opus-5", "claude-opus-5-5", "claude-fable-5-2"})


# Antigravity writes its internal enum (e.g. MODEL_PLACEHOLDER_M<n>) as `model` when a step's model
# has no public name; it is not a model id, so it never gets its own per-model row.
_PLACEHOLDER_MODEL = re.compile(r"model_placeholder(?:_[a-z0-9]+)*", re.IGNORECASE)
_UNKNOWN_MODEL_BY_PROVIDER = {"antigravity": "antigravity-ide", "codex": "codex-unknown"}


def is_placeholder_model(model_name: Any) -> bool:
    """True for a provider placeholder model id such as MODEL_PLACEHOLDER_M318."""
    return isinstance(model_name, str) and bool(_PLACEHOLDER_MODEL.fullmatch(model_name.strip()))


def unknown_model_for(provider: str) -> str:
    """The model name a provider's records use when the real model is not known."""
    return _UNKNOWN_MODEL_BY_PROVIDER.get(provider, f"{provider or 'unknown'}-unknown")


# Trailing Claude effort / fast suffixes, in any order (`-max`, `-high-fast`, `-fast-high`, ...)
_CLAUDE_SUFFIXES = re.compile(r"(?:-(?:fast|minimal|low|medium|high|xhigh|max|default))+$")


def normalize_model_id(model_name: str) -> str:
    """Normalize provider prefixes, dotted Anthropic versions, and effort/fast suffixes."""
    if not model_name:
        return ""
    m = model_name.lower().strip()
    if "/" in m:
        m = m.split("/")[-1]
    if m.startswith("claude-"):
        m = re.sub(r"(\d+)\.(\d+)", r"\1-\2", m)
        m = _CLAUDE_SUFFIXES.sub("", m)
    return m


def _has_fast_suffix(raw: str) -> bool:
    """`-fast` at the end, or anywhere in a Claude id's trailing effort/fast suffix group."""
    if raw.endswith("-fast"):
        return True
    m = _CLAUDE_SUFFIXES.search(raw) if raw.startswith("claude-") else None
    return bool(m) and "fast" in m.group(0).split("-")


USER_PRICING_SOURCE = "user_pricing_file"
_PRICING_FIELDS = ("input", "cache_write", "cache_read", "output")
# Rates from `build --pricing-file`, active only inside `user_pricing(...)`. There is no default file.
_USER_RATES: dict[str, tuple[float, float, float, float]] = {}


def load_pricing_file(path: "os.PathLike[str] | str") -> dict[str, tuple[float, float, float, float]]:
    """Read a user pricing file: {"models": {"<model id>": {"input", "cache_write", "cache_read", "output"}}}.

    Rates are USD per 1M tokens and all four are required, so no price is ever filled in for the user.
    Raises ValueError with the reason when the file is not that shape."""
    import json

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read pricing file {path}: {exc}") from exc
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, dict) or not models:
        raise ValueError('pricing file must be a JSON object with a non-empty "models" object')
    rates: dict[str, tuple[float, float, float, float]] = {}
    for model, row in models.items():
        key = normalize_model_id(str(model))
        if not key or not isinstance(row, dict):
            raise ValueError(f"pricing file entry {model!r} must map a model id to an object of rates")
        extra = sorted(set(row) - set(_PRICING_FIELDS))
        missing = [k for k in _PRICING_FIELDS if k not in row]
        if extra or missing:
            raise ValueError(f"pricing file entry {model!r}: missing {missing}, unknown {extra}; "
                             f"each entry needs exactly {list(_PRICING_FIELDS)} (USD per 1M tokens)")
        vals = []
        for k in _PRICING_FIELDS:
            v = row[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not v >= 0 or v == float("inf"):
                raise ValueError(f"pricing file entry {model!r}: {k} must be a finite number >= 0")
            vals.append(float(v))
        rates[key] = (vals[0], vals[1], vals[2], vals[3])
    return rates


class user_pricing:
    """Context manager that makes a loaded pricing file's rates win over the built-in card."""

    def __init__(self, rates: Optional[dict[str, tuple[float, float, float, float]]]):
        self.rates = dict(rates or {})
        self._saved: dict[str, tuple[float, float, float, float]] = {}

    def __enter__(self) -> "user_pricing":
        self._saved = dict(_USER_RATES)
        _USER_RATES.clear()
        _USER_RATES.update(self.rates)
        return self

    def __exit__(self, *exc: Any) -> None:
        _USER_RATES.clear()
        _USER_RATES.update(self._saved)


def resolve_model_pricing(
    model_name: str, speed_tier: str = "standard"
) -> tuple[Optional[tuple[float, float, float, float]], str]:
    """Return ((uncached_in, cache_write, cache_read, output), pricing_source)."""
    if not model_name:
        return (None, "unpriced")
    raw = model_name.lower().strip()
    norm = normalize_model_id(raw)
    is_fast = (speed_tier == "fast") or _has_fast_suffix(raw)

    user = _USER_RATES.get(norm) if _USER_RATES else None
    if user is not None:
        return (user, USER_PRICING_SOURCE)

    row = MODEL_RATE_CARD_PER_1M.get(norm)
    if row is None:
        m = _GEMINI4_ALIAS.match(norm)
        row = MODEL_RATE_CARD_PER_1M.get(m.group(1)) if m else None
    if row is None:
        return (None, "unpriced")

    r_in, r_cw, r_cr, r_out, source = row
    if is_fast and norm in _ANTHROPIC_FAST_ELIGIBLE:
        # an estimated row stays estimated in fast mode (2x, as for the official rows)
        fast_src = "official_fast_mode" if source == "official_snapshot" else source
        return ((r_in * 2.0, r_cw * 2.0, r_cr * 2.0, r_out * 2.0), fast_src)
    return ((r_in, r_cw, r_cr, r_out), source)


@dataclass
class TokenBuckets:
    """4-Bucket normalized token breakdown to prevent cache-read inflation."""
    uncached_input: int = 0
    cache_write: int = 0
    cached_read: int = 0
    visible_output: int = 0
    reasoning_output: int = 0

    @property
    def fresh_input(self) -> int:
        return self.uncached_input + self.cache_write

    @property
    def generated_output(self) -> int:
        return self.visible_output + self.reasoning_output

    @property
    def total_measured_tokens(self) -> int:
        return self.fresh_input + self.cached_read + self.generated_output

    def add(self, other: "TokenBuckets") -> None:
        self.uncached_input += other.uncached_input
        self.cache_write += other.cache_write
        self.cached_read += other.cached_read
        self.visible_output += other.visible_output
        self.reasoning_output += other.reasoning_output

    def estimate_cost_usd(
        self, model_name: str, speed_tier: str = "standard"
    ) -> Optional[float]:
        rates, _ = resolve_model_pricing(model_name, speed_tier=speed_tier)
        if rates is None:
            return None
        r_in, r_cw, r_cr, r_out = rates
        return (
            (self.uncached_input * r_in)
            + (self.cache_write * r_cw)
            + (self.cached_read * r_cr)
            + (self.generated_output * r_out)
        ) / 1_000_000.0

    def to_dict(self) -> dict[str, int]:
        return {
            "uncached_input": self.uncached_input,
            "cache_write": self.cache_write,
            "fresh_input": self.fresh_input,
            "cached_read": self.cached_read,
            "visible_output": self.visible_output,
            "reasoning_output": self.reasoning_output,
            "generated_output": self.generated_output,
            "total_measured_tokens": self.total_measured_tokens,
        }


@dataclass
class SessionRecord:
    """Normalized single-model segment of an agent session."""
    session_id: str
    provider: str           # claude | codex | opencode | gemini_cli | antigravity
    model: str
    status: str             # MEASURED | UNEXPOSED_LOCALLY
    bucket_fidelity: str    # 4_bucket | total_only | unexposed
    day: str                # YYYY-MM-DD (local timezone)
    timestamp: str          # ISO-8601
    epoch_sec: float = 0.0
    speed_tier: str = "standard"
    cwd: Optional[str] = None
    git_sha: Optional[str] = None
    git_branch: Optional[str] = None
    git_origin_url: Optional[str] = None
    is_sidechain: bool = False
    request_count: int = 0
    buckets: TokenBuckets = field(default_factory=TokenBuckets)
    sqlite_reported_total: Optional[int] = None
    canonical_repo_root: Optional[str] = None
    lane: Optional[str] = None
    repo_name: Optional[str] = None
    # VERIFIED_OUTCOME | SHA_META_OUTCOME | WINDOW_OUTCOME | RESULT_FILE_OUTCOME | PROTECTIVE_VERDICT
    # | CONTROL_PLANE | HIGH_BURN_NO_COMMIT | REPO_EXPLORATION | NON_GIT_WORKSPACE | UNEXPOSED
    attribution: str = "UNATTRIBUTED"
    linked_oids: list[str] = field(default_factory=list)
    linked_episodes: list[str] = field(default_factory=list)
    estimated_input_tokens: int = 0
    estimated_output_tokens: int = 0
    parent_session_id: Optional[str] = None
    transcript_oids: list[str] = field(default_factory=list)
    # Harvest-side deliverable evidence ({"path", "via", ...}); filtered by the joiner, never in to_dict().
    result_candidates: list[dict[str, Any]] = field(default_factory=list)
    # Deliverables under a configured TOKENBLAME_RESULT_ROOTS directory (set by the joiner).
    result_files: list[str] = field(default_factory=list)
    provenance_oids: list[str] = field(default_factory=list)
    # EXACT_HOOK_OID | GIT_SHA_META | TIME_WINDOW_HEURISTIC | EPISODE_DAY_MATCH | RESULT_FILE | NONE
    causality_tier: str = "NONE"
    reverted_oids: list[str] = field(default_factory=list)
    outcome_durability: str = "N/A"  # ACTIVE | PARTIAL_REVERT | REVERTED | N/A
    forensics: Optional[dict[str, Any]] = None
    protective_basis: Optional[str] = None  # CONFIGURED_PATH | AUDIT_PATH when attribution == PROTECTIVE_VERDICT
    host_tag: Optional[str] = None
    imported_cost_usd: Optional[float] = None
    # Imported ledger rows only: the source host's session start (to_dict() adds `started_at` only when set).
    imported_started_at: Optional[str] = None

    def session_cost_usd(self) -> Optional[float]:
        """Recorded cost of an imported row when present, else the local rate-card estimate."""
        if self.status != "MEASURED" or self.bucket_fidelity != "4_bucket":
            return None
        if self.imported_cost_usd is not None:
            return self.imported_cost_usd
        return self.buckets.estimate_cost_usd(self.model, speed_tier=self.speed_tier)

    def to_dict(self) -> dict[str, Any]:
        _, pricing_source = resolve_model_pricing(self.model, speed_tier=self.speed_tier)
        cost = self.session_cost_usd()
        est_tokens = (
            {
                "input": self.estimated_input_tokens,
                "output": self.estimated_output_tokens,
                "total": self.estimated_input_tokens + self.estimated_output_tokens,
            }
            if self.bucket_fidelity == "estimated_transcript"
            else None
        )
        d = {
            "session_id": self.session_id,
            "provider": self.provider,
            "model": self.model,
            "speed_tier": self.speed_tier,
            "status": self.status,
            "bucket_fidelity": self.bucket_fidelity,
            "day": self.day,
            "timestamp": self.timestamp,
            "epoch_sec": round(self.epoch_sec, 3),
            "host_tag": self.host_tag,
            "cwd": self.cwd,
            "canonical_repo_root": self.canonical_repo_root,
            "git_sha": self.git_sha,
            "git_branch": self.git_branch,
            "git_origin_url": self.git_origin_url,
            "is_sidechain": self.is_sidechain,
            "parent_session_id": self.parent_session_id,
            "request_count": self.request_count,
            "buckets": self.buckets.to_dict(),
            "estimated_tokens": est_tokens,
            "sqlite_reported_total": self.sqlite_reported_total,
            "api_equiv_cost_usd": round(cost, 4) if cost is not None else None,
            "pricing_source": pricing_source,
            "lane": self.lane,
            "repo_name": self.repo_name,
            "attribution": self.attribution,
            "causality_tier": self.causality_tier,
            "outcome_durability": self.outcome_durability,
            "provenance_oids": self.provenance_oids,
            "linked_oids": self.linked_oids,
            "reverted_oids": self.reverted_oids,
            "linked_episodes": self.linked_episodes,
            "result_files": self.result_files,
            "forensics": self.forensics,
            "protective_basis": self.protective_basis,
        }
        if self.imported_started_at:
            # Imported rows keep the source host's start through the IR and the SQLite session_json.
            d["started_at"] = self.imported_started_at
        return d
