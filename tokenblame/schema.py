"""gwl-token-ledger/1.1 schema, 4-Bucket accounting, and verified 2026 cost estimator."""
from __future__ import annotations

from dataclasses import dataclass, field
import datetime as dt
import math
import os
import re
from typing import Any, NamedTuple, Optional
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


def zone_key() -> str:
    """What local days depend on: the zone's IANA name, or the OS zone's offset now (two zones can share "CST")."""
    tz = resolve_local_tz()
    return getattr(tz, "key", None) or str(dt.datetime.now(tz).utcoffset())


ASTRA63 = "gpt-6.3-astra"
# Standard USD / 1M, in order: ordinary input, 30m write, read, generated output, 12h write.
# OpenAI model and pricing pages pinned in PRICING_REFERENCES below, 2026-12-12.
_ASTRA_SHORT = (8.0, 10.0, 0.40, 40.0, 20.0)
_ASTRA_LONG = (16.0, 20.0, 0.80, 60.0, 40.0)

# Exact verified 2026 API List-Price per 1M tokens in USD:
# (uncached_input, cache_write, cache_read, generated_output, pricing_source)
MODEL_RATE_CARD_PER_1M: dict[str, tuple[float, float, float, float, str]] = {
    # Anthropic Claude family (dots normalized to dashes at lookup)
    "claude-opus-5-6": (4.00, 5.00, 0.20, 20.00, "official_snapshot"),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00, "official_snapshot"),
    "claude-opus-5": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-8": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-7": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-6": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-5": (5.00, 6.25, 0.50, 25.00, "official_snapshot"),
    "claude-opus-4-20250514": (15.00, 18.75, 1.50, 75.00, "official_snapshot"),
    "claude-3-opus-20240229": (15.00, 18.75, 1.50, 75.00, "official_snapshot"),
    "claude-sonnet-5-6": (2.00, 2.50, 0.10, 10.00, "official_snapshot"),
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00, "official_snapshot"),
    "claude-sonnet-4-6": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-4-5": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-4-20250514": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-3-5-sonnet-20241022": (3.00, 3.75, 0.30, 15.00, "official_snapshot"),
    "claude-sonnet-5": (2.00, 2.50, 0.20, 10.00, "official_snapshot"),
    # Lower tier only (prompts up to 100,000 tokens); the per-request higher tier is not modelled.
    "claude-haiku-5-5": (0.10, 0.125, 0.01, 0.50, "alias_estimated"),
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
                "cache hit; output). Estimate, not a bill: sessions run on a subscription plan. The rate card "
                "holds the 5-minute rate; a one-hour cache write costs 2 times the base input price. Where the log does "
                "not say how long, 5 minutes are assumed.")
_GEMINI_RULE = ("Gemini Developer API paid tier, Standard price of the base model id (input; context-caching read; "
                "output incl. thinking). Implicit caching only, so cache writes are priced as input. Logged ids with "
                "an effort suffix (-minimal/-low/-medium/-high/-xhigh/-max/-default) or the -tiered infix map to the "
                "base id. Estimate, not a bill: sessions run on a subscription plan (Antigravity, OpenCode).")
# Where alias, estimated and dated official rates come from (not every row of the card has an entry). `source_url`
# + `captured` (YYYY-MM-DD) cite a public price page;
# `basis: "estimated"` with no URL means no public price exists and `rule` says how the rate was chosen.
PRICING_REFERENCES: dict[str, dict[str, Optional[str]]] = {
    **{model: {"source_url": _CLAUDE_PRICING_URL, "captured": "2026-12-22", "basis": "official_reference",
               "rule": _CLAUDE_RULE}
       for model in ("claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-6", "claude-sonnet-5-5")},
    "claude-haiku-5-5": {"source_url": _CLAUDE_PRICING_URL, "captured": "2026-12-22",
                         "basis": "official_reference",
                         "rule": "Lower-tier list price ($0.10 in / $0.50 out) applied to every request. A request "
                                 "whose prompt (input, cache writes and cache reads) is over 100,000 tokens is "
                                 "billed at 5x these rates, which is not modelled, so this is an underestimate "
                                 "for such requests."},
    ASTRA63: {"source_url": "https://developers.openai.com/api/docs/models/gpt-6.3-astra",
              "pricing_url": "https://developers.openai.com/api/docs/pricing",
              "captured": "2026-12-12", "basis": "official_reference",
              "rule": "Standard through 272000 input tokens including cache per request. Above that, "
                      "long rates apply to the entire request. Fast/priority doubles all rates. "
                      "Writes require explicit 30m or 12h evidence. API equivalent only."},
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
    # basis "unpriced": deliberately NOT in MODEL_RATE_CARD_PER_1M, so the model shows as UNPRICED with tokens (never $0).
    "gpt-6.1-terra": {"source_url": None, "captured": None, "basis": "unpriced",
                      "rule": "No public price for a Terra tier id; shown as UNPRICED with tokens."},
    "codex-auto-review": {"source_url": None, "captured": None, "basis": "unpriced",
                          "rule": "Codex approval-review (guardian) sub-sessions: an overhead id with no price list. "
                                  "Counted separately from workers (totals.codex_roles) and shown UNPRICED."},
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

_ANTHROPIC_FAST_ELIGIBLE = frozenset({"claude-opus-4-8", "claude-opus-5", "claude-opus-5-5", "claude-opus-5-6",
                                      "claude-fable-5-2"})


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


# Platform decorations of a Claude id: Bedrock `[<region>.]anthropic.` prefix and `-v1:0` version, Vertex
# `@YYYYMMDD`, and the `[1m]` context marker. None of them selects a different price row.
_CLAUDE_PLATFORM_PREFIX = re.compile(r"^(?:[a-z]+(?:-[a-z]+)?\.)?anthropic\.(?=claude-)")
_CLAUDE_PLATFORM_MARKS = re.compile(r"\[1m\]|-v\d+:\d+|-v\d+$")


def _strip_claude_platform(m: str) -> str:
    """A lower-cased id without "/" path and platform decorations; effort/fast suffixes stay."""
    if "/" in m:
        m = m.split("/")[-1]
    m = _CLAUDE_PLATFORM_PREFIX.sub("", m)
    if m.startswith("claude-"):
        m = _CLAUDE_PLATFORM_MARKS.sub("", m).replace("@", "-")
    return m


def normalize_model_id(model_name: str) -> str:
    """Normalize provider prefixes, dotted Anthropic versions, snapshot dates and effort/fast suffixes."""
    if not model_name:
        return ""
    m = _strip_claude_platform(model_name.lower().strip())
    if m.startswith("claude-"):
        m = re.sub(r"(\d+)\.(\d+)", r"\1-\2", m)
        m = _CLAUDE_SUFFIXES.sub("", m)
        # A dated snapshot with its own row keeps the date; otherwise it is priced as the undated id.
        if m not in MODEL_RATE_CARD_PER_1M:
            m = _CLAUDE_SUFFIXES.sub("", re.sub(r"-\d{8}(?=$|-)", "", m))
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
    """Return ((uncached_in, cache_write, cache_read, output), pricing_source).

    For Astra 6.3 the reference tuple is short context with 30m writes. Only the
    request-aware estimator can price a segment. Mixed speeds have no flat tuple.
    """
    if not model_name:
        return (None, "unpriced")
    raw = model_name.lower().strip()
    norm = normalize_model_id(raw)
    is_fast = (speed_tier == "fast") or _has_fast_suffix(
        re.sub(r"-\d{8}(?=$|-)", "", _strip_claude_platform(raw)))

    user = _USER_RATES.get(norm) if _USER_RATES else None
    if user is not None:
        return (user, USER_PRICING_SOURCE)

    if model_name == ASTRA63:
        if speed_tier == "mixed":
            return None, "official_snapshot"
        if speed_tier in ("fast", "priority"):
            a, b, c, d, _ = _ASTRA_SHORT
            return (2 * a, 2 * b, 2 * c, 2 * d), "official_fast_mode"
        if speed_tier == "standard":
            return _ASTRA_SHORT[:4], "official_snapshot"
        return None, "unpriced"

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


WRITE_1H_MULTIPLIER = 2.0  # a Claude cache write for one hour, times the input price; `cache_write` is five minutes


def _hour_extra(model_name: str, r_in: float, r_cw: float, source: str) -> float:
    """What a one-hour cache write costs above `r_cw`. A user's own file has one rate for all writes."""
    claude = source != USER_PRICING_SOURCE and normalize_model_id(model_name).startswith("claude-")
    return WRITE_1H_MULTIPLIER * r_in - r_cw if claude else 0.0


def mean_write_rate(model_name: str, speed_tier: str, cache_write: Any, cache_write_1h: Any) -> Optional[float]:
    """USD per 1M cache-write tokens of a session with this mix of durations; None when unpriced."""
    rates, source = resolve_model_pricing(model_name, speed_tier=speed_tier)
    if rates is None:
        return None
    if type(cache_write) is not int or type(cache_write_1h) is not int or not 0 < cache_write_1h <= cache_write:
        return rates[1]
    return rates[1] + _hour_extra(model_name, rates[0], rates[1], source) * cache_write_1h / cache_write


class AstraRequest(NamedTuple):
    """Disjoint token counts. Keep usage in the parse cache so overrides remain build-local."""
    tier: str
    ordinary: int
    write_30m: int
    read: int
    generated: int
    write_12h: int

    def valid(self) -> bool:
        return (self.tier in ("standard", "fast")
                and all(type(n) is int and 0 <= n < 2**63 for n in self[1:]))

    def cost_usd(self) -> float:
        inputs = self.ordinary + self.read + self.write_30m + self.write_12h
        rates = _ASTRA_LONG if inputs > 272_000 else _ASTRA_SHORT
        factor = 2 if self.tier == "fast" else 1
        return factor * sum(n * rate for n, rate in zip(self[1:], rates)) / 1_000_000


@dataclass
class TokenBuckets:
    """4-Bucket normalized token breakdown to prevent cache-read inflation."""
    uncached_input: int = 0
    cache_write: int = 0
    cached_read: int = 0
    visible_output: int = 0
    reasoning_output: int = 0
    astra_requests: list[AstraRequest] = field(default_factory=list, repr=False)
    # Parts of `cache_write` (Claude): written for one hour; duration not in the log, priced as five minutes.
    cache_write_1h: int = 0
    cache_write_unsplit: int = 0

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
        self.astra_requests.extend(other.astra_requests)
        self.uncached_input += other.uncached_input
        self.cache_write += other.cache_write
        self.cache_write_1h += other.cache_write_1h
        self.cache_write_unsplit += other.cache_write_unsplit
        self.cached_read += other.cached_read
        self.visible_output += other.visible_output
        self.reasoning_output += other.reasoning_output

    def estimate_cost_usd(
        self, model_name: str, speed_tier: str = "standard"
    ) -> Optional[float]:
        rates, source = resolve_model_pricing(model_name, speed_tier=speed_tier)
        if model_name == ASTRA63 and source != USER_PRICING_SOURCE:
            if source == "unpriced" or not self.astra_complete():
                return None
            return math.fsum(r.cost_usd() for r in self.astra_requests)
        if rates is None:
            return None
        r_in, r_cw, r_cr, r_out = rates
        return (
            (self.uncached_input * r_in)
            + (self.cache_write * r_cw)
            + (self.cache_write_1h * _hour_extra(model_name, r_in, r_cw, source))
            + (self.cached_read * r_cr)
            + (self.generated_output * r_out)
        ) / 1_000_000.0

    def astra_complete(self) -> bool:
        rows = self.astra_requests
        return (bool(rows) and all(r.valid() for r in rows)
                and sum(r.ordinary for r in rows) == self.uncached_input
                and sum(r.write_30m + r.write_12h for r in rows) == self.cache_write
                and sum(r.read for r in rows) == self.cached_read
                and sum(r.generated for r in rows) == self.generated_output)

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
            **({"cache_write_1h": self.cache_write_1h} if self.cache_write_1h else {}),
            **({"cache_write_unsplit": self.cache_write_unsplit} if self.cache_write_unsplit else {}),
        }


COMMIT_EVIDENCE_KINDS = frozenset({"git_operation", "commit_stdout", "full_oid"})
COMMIT_EVIDENCE_STATUSES = frozenset({"ok", "contest"})
_OID_TOKEN_RE = re.compile(r"[0-9a-f]{7,40}")


@dataclass(frozen=True)
class CommitEvidence:
    """One commit-creation claim harvested from a paired tool call in an agent transcript (writer v3).

    `status == "ok"`: the call passed every provider failure gate (DESIGN_WRITER_V3 gate 2) and may be credited.
    `status == "contest"`: commit-format evidence whose call failed a gate or whose line was torn; it can never
    credit, but it still contests the commit in the joiner's uniqueness gate, so corrupting or failing one
    session's evidence can never hand a rival sole ownership (P3). Holds a path (`evidence_cwd`): it is kept in
    the harvest cache only, never in `SessionRecord.to_dict()`."""
    oid_token: str
    is_full_oid: bool
    evidence_kind: str  # git_operation | commit_stdout | full_oid
    evidence_cwd: Optional[str]
    call_epoch: float = 0.0
    result_epoch: float = 0.0
    agent_id: Optional[str] = None
    call_id: str = ""
    status: str = "ok"
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "oid_token": self.oid_token,
            "is_full_oid": self.is_full_oid,
            "evidence_kind": self.evidence_kind,
            "evidence_cwd": self.evidence_cwd,
            "call_epoch": self.call_epoch,
            "result_epoch": self.result_epoch,
            "agent_id": self.agent_id,
            "call_id": self.call_id,
            "status": self.status,
            "reason": self.reason,
        }

    @staticmethod
    def from_dict(d: Any) -> Optional["CommitEvidence"]:
        """Strict inverse of `to_dict`; any malformed field gives None (fail closed, never raises)."""
        if not isinstance(d, dict):
            return None
        tok = d.get("oid_token")
        kind = d.get("evidence_kind")
        status = d.get("status", "ok")
        if not isinstance(tok, str) or not _OID_TOKEN_RE.fullmatch(tok):
            return None
        if kind not in COMMIT_EVIDENCE_KINDS or status not in COMMIT_EVIDENCE_STATUSES:
            return None
        cwd = d.get("evidence_cwd")
        agent = d.get("agent_id")
        try:
            call_ep = float(d.get("call_epoch") or 0.0)
            res_ep = float(d.get("result_epoch") or 0.0)
        except (TypeError, ValueError):
            return None
        return CommitEvidence(
            oid_token=tok,
            is_full_oid=len(tok) == 40,
            evidence_kind=kind,
            evidence_cwd=cwd if isinstance(cwd, str) and cwd else None,
            call_epoch=call_ep,
            result_epoch=res_ep,
            agent_id=agent if isinstance(agent, str) and agent else None,
            call_id=str(d.get("call_id") or ""),
            status=status,
            reason=str(d.get("reason") or ""),
        )


@dataclass
class SessionRecord:
    """Normalized single-model segment of an agent session."""
    session_id: str
    provider: str           # claude | codex | opencode | gemini_cli | antigravity | copilot | kilo | qwen | goose | cline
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
    # EXACT_TRANSCRIPT_OID | EXACT_HOOK_OID (legacy fallback only) | GIT_SHA_META | TIME_WINDOW_HEURISTIC
    # | EPISODE_DAY_MATCH | RESULT_FILE | NONE
    causality_tier: str = "NONE"
    reverted_oids: list[str] = field(default_factory=list)
    outcome_durability: str = "N/A"  # ACTIVE | PARTIAL_REVERT | REVERTED | N/A
    forensics: Optional[dict[str, Any]] = None
    protective_basis: Optional[str] = None  # CONFIGURED_PATH | AUDIT_PATH when attribution == PROTECTIVE_VERDICT
    host_tag: Optional[str] = None
    imported_cost_usd: Optional[float] = None
    # Imported ledger rows only: the source host's session start (to_dict() adds `started_at` only when set).
    imported_started_at: Optional[str] = None
    # Imported rows only: the commits the source host linked, and by which kind of evidence (a causality tier).
    imported_commits: list[str] = field(default_factory=list)
    imported_commit_link: Optional[str] = None
    # Writer v3: whole-transcript lifetime (min/max line timestamp, UTC epoch). `epoch_sec`/`timestamp` stay
    # the last turn of this record; these two bound every commit the session can have made (gate 5).
    session_start_epoch: float = 0.0
    session_end_epoch: float = 0.0
    # Writer v3 harvest-side commit-creation evidence (paths inside): harvest cache only, never in to_dict().
    commit_evidence: list[CommitEvidence] = field(default_factory=list)
    # Per-transcript harvest diagnostics (counts only), summed by the joiner; never in to_dict().
    evidence_diag: dict[str, int] = field(default_factory=dict)
    # Writer v3: full OIDs credited EXACT (EXACT_TRANSCRIPT_OID) to this record by the joiner's 6-gate resolver.
    exact_oids: list[str] = field(default_factory=list)
    # v3.1: first request of this (model, day) record. `timestamp`/`epoch_sec` stay the LAST request, so a session
    # that crosses midnight is not read as starting at 23:59 (first_request_ts / last_request_ts in to_dict()).
    first_request_epoch: float = 0.0
    first_request_ts: str = ""
    # v3.1: tool-call paths of the whole transcript (file args, workdir, `cd X`, `git -C X`) -> count; used to
    # infer the nested repo of a hub cwd. Harvest cache only (paths inside), never in to_dict().
    tool_path_counts: dict[str, int] = field(default_factory=dict)
    attribution_basis: Optional[str] = None
    patch_id_oids: list[str] = field(default_factory=list)
    # Antigravity requests whose log line had no public model name: basis (see agy_models) -> requests.
    model_basis: dict[str, int] = field(default_factory=dict)
    # Token fields or record types of the log that could not be read (see log_format): "version|name|problem" -> count.
    format_issues: dict[str, int] = field(default_factory=dict)
    # Claude Code's own sum minus this log's requests (see log_format.background_requests). Never in to_dict().
    own_sum: dict[str, Any] = field(default_factory=dict)
    # Claude: a short hash of each counted request, to find one that stands in two session files. Harvest cache only.
    request_ids: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.model == ASTRA63:
            self.bind_astra_pricing()

    def bind_astra_pricing(self) -> None:
        # #324: the joiner groups coverage by (provider, model, speed_tier). Keep incomplete segments separate
        # even alongside priced rows of this id.
        rows = self.buckets.astra_requests
        if (self.status != "MEASURED" or self.bucket_fidelity != "4_bucket"
                or len(rows) != self.request_count or not self.buckets.astra_complete()):
            rows.clear()
            self.speed_tier = "unknown"
            return
        tiers = {r.tier for r in rows}
        self.speed_tier = next(iter(tiers)) if len(tiers) == 1 else "mixed"

    def note_request(self, epoch_sec: float, iso_ts: str) -> None:
        """Track the first request of this record (the last one is `epoch_sec`/`timestamp`)."""
        if epoch_sec > 0 and (self.first_request_epoch <= 0 or epoch_sec < self.first_request_epoch):
            self.first_request_epoch = epoch_sec
            self.first_request_ts = iso_ts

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
        cost_digits = 7 if self.model == ASTRA63 and pricing_source != USER_PRICING_SOURCE else 4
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
            "first_request_ts": self.first_request_ts or self.timestamp,
            "last_request_ts": self.timestamp,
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
            "api_equiv_cost_usd": round(cost, cost_digits) if cost is not None else None,
            "pricing_source": pricing_source,
            "lane": self.lane,
            "repo_name": self.repo_name,
            "attribution": self.attribution,
            "causality_tier": self.causality_tier,
            "outcome_durability": self.outcome_durability,
            "provenance_oids": self.provenance_oids,
            "exact_oids": self.exact_oids,
            "linked_oids": self.linked_oids,
            "reverted_oids": self.reverted_oids,
            "linked_episodes": self.linked_episodes,
            "result_files": self.result_files,
            "forensics": self.forensics,
            "protective_basis": self.protective_basis,
        }
        if self.attribution_basis:
            d["attribution_basis"] = self.attribution_basis
        if self.model_basis:
            d["model_basis"] = dict(self.model_basis)
        if self.patch_id_oids:
            d["patch_id_oids"] = self.patch_id_oids
        if self.imported_started_at:
            # Imported rows keep the source host's start through the IR and the SQLite session_json.
            d["started_at"] = self.imported_started_at
        unrecorded = {"qwen": "cache_write", "goose": "reasoning_output", "cline": "reasoning_output"}.get(self.provider)
        if unrecorded:
            d["buckets"][f"{unrecorded}_unrecorded"] = True
            d["unrecorded_buckets"] = [unrecorded]
        return d
