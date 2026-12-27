"""Privacy-sealed `--shareable` anonymizer for public portfolio / viral sharing."""
from __future__ import annotations

from collections import Counter
from functools import lru_cache
import hashlib
import os
import re
from typing import Any, Optional

from tokenblame import log_format, quota
from tokenblame.config import author_filter_warning
from tokenblame.observations import order_digest, tool_category
from tokenblame.schema import MODEL_RATE_CARD_PER_1M, PRICING_REFERENCES

GENERIC_LANES = frozenset({
    "Projects", "Non-Git", "Workspace", "Unmapped", "Unknown", "unspecified", ""
})
SAFE_TOOL_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")


_MCP_PUBLIC_NAME = "mcp"
_CUSTOM_PUBLIC_NAME = "custom"
_PUBLIC_PROVIDERS = frozenset({"claude", "codex", "opencode", "gemini_cli", "antigravity", "copilot", "kilo", "qwen",
                               "goose", "cline"})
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


# The words of public model names, beside those of the rate card. A name in an agent's settings can be anything, also a
# customer or a project (`gpt-5.5-acme`), so a shared report shows only names made of these words, digits and single
# letters. A new public name that is not listed yet costs a readable label, nothing else.
_MODEL_WORDS = frozenset((
    "anthropic openai google meta xai deepseek mistral moonshot moonshotai zhipu alibaba microsoft nvidia cohere amazon "
    "claude opus sonnet haiku fable mythos instant gpt codex chatgpt astra sol terra mini nano micro pro ultra turbo oss "
    "gemini gemma flash lite neon carbon hydrogen argon qwen qwq coder plus reasoner chat llama maverick scout mixtral "
    "codestral devstral ministral magistral grok glm kimi minimax phi command nova yi granite nemotron composer "
    "minimal low medium high xhigh max default tiered fast free auto frontier thinking instruct base it distill vision "
    "exp experimental preview latest beta us eu apac global antigravity ide copilot kilo opencode goose cline cursor "
    "custom unknown unspecified local model placeholder synthetic review demo large small").split())
# A number of five digits or more is a word too, and no public one, unless it is a date such as 20250514.
_WORDS = re.compile(r"[a-z]{2,}|[^\x00-\x7f]+|(?<!\d)(?!20\d\d(?:0[1-9]|1[0-2])(?:[0-2]\d|3[01])(?!\d))\d{5,}")
_MODEL_ALIAS = re.compile(r"local-model-[0-9a-f]{6}")
_FINE_TUNED = re.compile(r"ft:([^:]+):.*|fine-tuned-(.+)-[0-9a-f]{6}", re.DOTALL)
# An address: four numbers, a port (`:30b` is a size), `.local`, or an `@` before something else than a date or a version.
_ADDRESS = re.compile(r"\d+\.\d+\.\d+\.\d+|:\d{2,5}(?![\dA-Za-z])|\.local\b"
                      r"|@(?!(?:v?\d{1,3}|20\d\d|20\d{6}|20\d\d-\d\d-\d\d)$)")


def is_public_model_id(text: str) -> bool:
    """A plain model id that names nothing but a public model."""
    if not is_plain_model_id(text) or _ADDRESS.search(text):
        return False
    known = _MODEL_WORDS.union(*(_WORDS.findall(m) for m in (*MODEL_RATE_CARD_PER_1M, *PRICING_REFERENCES)))
    words = _WORDS.findall(text.lower())
    return bool(_MODEL_ALIAS.fullmatch(text)) or (
        known.issuperset(words) and (bool(words) or bool(re.match(r"o\d", text))))


def public_model_name(text: str, salt: str) -> str:
    """The name of a public model as it is; any other name becomes an alias that is the same wherever `salt` is. A
    fine-tuned model keeps the public name it was made from."""
    if not text or is_public_model_id(text):
        return text
    tuned = _FINE_TUNED.fullmatch(text)
    if tuned and is_public_model_id(tuned[1] or tuned[2]):
        return text if tuned[2] else _hash_token(f"fine-tuned-{tuned[1]}", text, salt, 6)
    return _hash_token("local-model", text, salt, 6)


def _sanitize_forensics(fx: Any) -> Optional[dict[str, Any]]:
    if not isinstance(fx, dict):
        return None
    clean_counts: dict[str, int] = {}
    for k, v in (fx.get("tool_counts") or {}).items():
        ks = _public_tool_name(k)
        if ks and type(v) is int:
            clean_counts[ks] = clean_counts.get(ks, 0) + v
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


REFUSED_REASONS = frozenset({
    "bad_name", "db_refused", "db_unreadable", "db_unstable", "link", "link_or_not_directory", "not_regular",
    "root_changed", "root_is_link", "root_missing", "root_not_absolute", "root_not_directory", "root_unreadable",
    "unreadable", "unsupported_platform", "vanished",
})

# Everything a shareable file may hold. `_BOXES` and `_MAPS` are the objects and lists that are opened, `_FIELDS` the
# values, each with the type it must have. What is not listed stays home; a value of another type is left out or becomes
# null, "other" or an alias. A new field of the report is decided here: tests/test_shared_files.py fails until then.
_BOXES = frozenset("""
    antigravity_sessions_refused attribution_breakdown author_filter auto_review bloat bot_state buckets burden_episodes
    causality_breakdown claude_stats_cache_calibration codex_roles codex_sqlite_diagnostics cohorts commit_list
    commit_stage_counts conservation CONTROL_PLANE cost_subtotals coverage d3_burden durability episode_list episodes
    estimated_tokens estimated_transcript evidence_by_kind evidence_by_status excluded_paths feed filters format_warnings
    futile_burn handoffs harvest_diag harvest_stats heatmap HIGH_BURN_NO_COMMIT hints hub_cwd_inference immature_window
    imported_ledgers legacy line_survival_30d_by_repo_type loop_inflation measured_buckets model_basis models
    nocheat_summary NON_GIT_WORKSPACE outcome_sources outcomes overall PATCH_ID_OUTCOME prefix_health pricing_coverage
    PROTECTIVE_VERDICT quota rate_origin REPO_EXPLORATION repo_leaderboard repo_type_counts repos_by_source
    RESULT_FILE_OUTCOME retry_loop sampled_30d_coverage session_list SHA_META_OUTCOME short_sessions software static_docs
    surviving_efficiency t30d t60d t90d thresholds top top_sessions totals transcript_attribution_diagnostics turns_1_2
    unrecorded_buckets verdicts VERIFIED_OUTCOME window_buckets WINDOW_OUTCOME worker""".split())
_MAPS = {"by_model": "model", "codex_sqlite_only_by_model": "model", "by_month": "day"}  # the type of their keys
_FIELDS = {name: kind for kind, names in {
    "number": """
        ABSTAIN added_lines added_lines_30d ai_attributed_commits ai_commits ai_reverted ai_reverted_commits
        alias_or_fast_sessions allow_patterns antigravity_copies_identical_collapsed
        antigravity_copies_tokenless_superseded antigravity_copy_conflicts api_equiv_cost_usd attributed_repo_sessions
        baseline_dropped_by_author BASELINE_FAIL BLOCK bot_patterns bot_state break_even_cache_read_tokens
        break_even_turn burn_24h_api_equiv_usd burn_24h_sessions burn_rate_24h_usd_per_hour burst_min_turns cache_hits
        cache_misses cache_read cache_write cache_write_1h cache_write_5m cache_write_unrecorded cache_write_unsplit
        cached_read cached_read_per_distinct_outcome cached_read_per_verified_session cached_read_total
        calibration_window_sessions calibration_window_usd cap changed_paths cline_sessions codex_fork_replay_lines
        codex_plain_oid_no_exit codex_running_no_exit codex_sqlite_cumulative_tokens_unbucketed codex_sqlite_only
        codex_sqlite_only_threads codex_zst_errors codex_zst_files codex_zst_parsed codex_zst_shadowed_by_jsonl
        codex_zst_skipped codex_zst_skipped_no_backend commit_stdout commit_survival_pct commits configured
        confirmed_commits confirmed_cost_usd confirmed_sessions consecutive_failures_min contest contest_only
        context_bloat_tax_usd control_plane_sessions copilot_sessions cost_usd count credited cutover_epoch
        d3_blocked_hours d3_corrections d3_manual_cmds d3_manual_command_requests d3_owner_corrections_after_delivery
        d3_reexplain d3_reexplain_requests days deduplicated_rows discovered_repos_count
        distinct_target_repos distinct_verified_outcomes eligible_commits eligible_paths enabled
        enumeration_failed_repos EPISODE_DAY_MATCH episodes est_input_tokens est_output_tokens
        estimated_100pct_output_tokens estimated_100pct_usd estimated_generated_output estimated_output_pct
        estimated_rotations_recoverable_usd estimated_sessions estimated_usd evaluated_sessions evidence_outcomes_sum
        evidence_total EXACT exact_commits EXACT_HOOK_OID exact_matches_records exact_sessions exact_single_owner
        exact_tokens EXACT_TRANSCRIPT_OID excess_cache_read_tokens explore_sessions extension fallback_commits
        fallback_used files_imported first_test_turn flagged_sessions fresh_in fresh_input full_oid generated_output
        git_config_auto git_operation GIT_SHA_META goose_sessions handoffs high_burn_cost_usd high_burn_sessions
        hint_agrees_exact hint_no_oid hint_oid_not_discovered hint_only hints_partition hit_rate hook_rows_total
        horizon_days hours_to_reset immature_commits immature_sessions input is_sidechain kilo_sessions
        LEGACY_HOOK_EXACT legacy_hook_exact legacy_rows_not_evaluated legacy_vs_transcript_conflict
        line_survival_30d_pct lines_added lines_surviving_30d linked_commits_count live live_24h_flagged loaded
        malformed matured_commits measured_4bucket_sessions measured_commits measured_paths measured_sessions
        merged_imported_sessions min_age_days min_confirmed_commits min_confirmed_sessions min_surviving_lines
        min_turns missing_early_turn_sessions no_public_model_name no_repo no_repos non_git_sessions NONE not_recorded
        not_yet_commits official_sessions official_usd oid_ambiguous oid_missing ok opencode_sessions opt_out_none out
        output output_share_pct outside_abstained outside_call_window outside_distinct_target_repos outside_lifetime
        outside_min_share outside_min_votes outside_records_reassigned outside_sessions_reassigned
        outside_skipped_not_hub overlap_days overlap_rollout_tokens overlap_sqlite_tokens overlap_threads PASS
        PATCH_ID_HOOK patch_id_sessions pct pending_unmerged_commits pending_unmerged_lines priced_sessions
        protective_sessions provenance_receipts_count qwen_sessions r_cr r_cw ratio raw_imported_rows reasoning_output
        reasoning_output_unrecorded recommended_rotations records records_reassigned rejected_bad_provider
        rejected_source_provider_mismatch rejected_stdout_prefix_collision remaining_api_equiv_usd
        remaining_output_tokens remaining_pct repo_mismatch repos_measured request_count requests restart_cost_usd
        RESULT_FILE result_file_sessions retained_purged_files retained_purged_records retention_pct reverted_commits
        rounds_to_merge runway_hours sampled_30d_added_lines sampled_30d_surviving_lines sampled_30d_unobserved_lines
        seed_tokens seed_tokens_override selected_commits selected_paths session_database sessions
        sessions_not_measured sessions_past_break_even sessions_reassigned sessions_with_evidence sessions_with_exact
        sessions_with_loop_counters sessions_without_loop_counters SHA_META sha_meta_sessions shareable_redacted
        short_session_max_turns should_rotate size skipped_contested_receipt skipped_post_cutover skipped_temp
        skipped_transcript_claimed software sqlite_only_max sqlite_only_median sqlite_only_min sqlite_only_p95
        sqlite_only_threads sqlite_only_tokens sqlite_reported_total sqlite_to_rollout_ratio stage_exact_matches
        stage_legacy_matches stage_partition static_docs stats_cache_only_days stats_cache_tokens survival_rate
        survived_mutants_flagged surviving_lines surviving_lines_30d T temp_repo threads tier0_findings_flagged
        tier_alias_usd TIME_WINDOW_HEURISTIC tokens torn_lines_with_token total total_cached_read_tokens total_commits
        total_context_bloat_tax_usd total_estimated_rotations_recoverable_usd total_excess_cache_read_tokens
        total_measured total_measured_tokens transcript_tokens turn turn_count turns uncached_input unconfigured
        unexposed_sessions unexposed_turns unfiltered_baseline_commits UNLINKED unobserved_commits unobserved_lines
        unobserved_paths unpriced_generated_output unpriced_output_pct unpriced_sessions usd_per_100_surviving_lines
        usd_per_1pct used_pct used_pct_estimated user_file_sessions user_file_usd verified_cost_usd
        verified_outcome_sessions verified_sessions vetoed_commits vetoed_conflict visible_output WINDOW
        window_api_equiv_usd window_sessions window_turns wired with_early_turns workspace_task_count x zst_corrupt
        zst_files zst_no_backend""",
    "word": """
        allowed_causality_tiers attribution author_kind bucket bucket_fidelity cache_write_rates causality_tier
        cost_disclaimer diff_algorithm env kind line_retention_metric_scope oracle oracle_scope outcome_durability
        pricing_source problem protective_basis rounds_reason runway_status saved_rate_source schema seed_source
        since_guard source speed_tier status tier unrecorded_buckets usd_per_pct""",
    "sentence": """
        definition lower_bound_note missing_denominator note rate_warning reason uncalibrated_reason warning""",
    "day": "day first_day last_day",
    "time": """
        as_of created_at first_request_ts generated_at last_request_ts next_reset projected_exhaustion_at reset_anchor
        started_at timestamp window_spend_end window_start""",
    "times": "calibration_window",
    "model": "model", "provider": "agent provider", "plan": "plan", "version": "version", "field": "field",
    "tool": "label", "loop": "worst_loop", "forensics": "forensics",
    "repo": "repo repo_name repos", "lane": "lane lanes line",
    "c": "exact_oids git_sha linked_oids oid patch_id_oids provenance_oids reverted_by reverted_oids shas short_oid",
    "ep": "episode_id linked_episodes", "host": "host_tag host_tags", "rf": "result_files",
    "sess": "parent_session_id session_id",
    "null": "canonical_repo_root cwd git_branch git_origin_url handoff_item repo_root",
    "[redacted commit subject]": "subject", "[redacted outcome summary]": "task",
}.items() for name in names.split()}
_FIELDS.update(dict.fromkeys(REFUSED_REASONS, "number"))
_ALIAS_LENGTH = {"c": 8, "ep": 6, "host": 6, "rf": 8, "sess": 8}
_WORDS_SHOWN = frozenset("""
    MEASURED UNMEASURED UNPRICED PARTIALLY_PRICED INSUFFICIENT_SAMPLE IMMATURE_WINDOW PENDING_UNMERGED FILTERED PARTIAL
    UNFILTERED NOT_APPLICABLE CALIBRATED UNCALIBRATED EXHAUSTED CLEARS_RESET EXHAUSTS_BEFORE_RESET UNEXPOSED_LOCALLY
    FORMAT_NOT_READ ACTIVE REVERTED PARTIAL_REVERT N/A UNATTRIBUTED CROSS_CWD_TOOL_PATH CONFIGURED_PATH AUDIT_PATH
    TOKENBLAME_WL_ROOT TOKENBLAME_WB_ROOT TIER1_PREFIX_HEALTH TIER2_LOOP_INFLATION 5m_and_1h myers author_time
    PRICED_SUBSET_ESTIMATE_NOT_BILL_INCLUDES_ALIAS_TIERS current_head_retention_of_recent_30d_commits
    gwl-token-ledger-shareable/2.0 tokenblame-bloat/1.0 tokenblame-quota/1.0 tokenblame-surviving-efficiency/1.0
    4_bucket total_only unexposed estimated_transcript standard fast priority mixed unknown cache_write reasoning_output
    official_snapshot official_fast_mode user_pricing_file unpriced env opt_out_none git_config_auto unconfigured no_repos
    owner bot external unfiltered episode handoff burst consecutive_failures override trajectory early_turns
    early_turns_no_cw cache_write_est no_cache_read uncached_fallback cached_read_fallback zero saved_file flag
    claude_429_first_rejection_100pct codex_rate_limits missing_metadata invalid_metadata ambiguous_metadata
    none test merge outside_review cross_session_review open claim propose blocked done cancel""".split()).union(
    (name for name in (*_BOXES, *_FIELDS) if name.isupper()),  # the kinds of attribution and causality
    (rate[4] for rate in MODEL_RATE_CARD_PER_1M.values()), log_format.PROBLEMS)
_DAY = re.compile(r"\d{4}-\d\d(-\d\d)?|unknown")
_VERSION = re.compile(r"\d{1,4}(\.\d{1,4}){0,2}")  # four numbers can be an address, a long one an id
_TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d([.]\d{1,9})?)?(Z|[+-]\d\d:?\d\d)?")
_RETRY_REASON = re.compile(rf"(\d+ consecutive |burst )({_LOOP_LBL})"
                           r"( failures within \d+ turns| \(same command\) in \d+/\d+ turns, no progress)")
# The parts of the names that a warning about a log may give to a field: those that the readers look for.
_LOG_FIELDS = frozenset("""
    accounting accumulated_cache_read_tokens accumulated_cache_write_tokens accumulated_input_tokens
    accumulated_output_tokens accumulated_total_tokens agentId assistant_usage_events authType branch cache
    cache_creation_input_tokens cache_read_input_tokens cache_read_tokens cache_write_input_tokens cache_write_tokens
    cached cached_input_tokens cachedContentTokenCount cachedTokens cacheReads cacheReadTokens cacheWrites
    cacheWriteTokens call_id callId candidatesTokenCount cli_version commit_hash completed content context
    context_changed copilot copilot_usage_model copilotVersion cost_source count created created_at created_timestamp
    cwd cwdOnTaskInitialization data database db directory end events forked_from_id forkedFrom generationID git
    git_branch git_origin_url git_sha gitBranch gitRoot headCommit id import info input input_tokens inputTokens
    isSidechain iterations journal_link json jsonl last_token_usage line log message messages messageUuid metadata
    metrics model model_change modelID modelId modelInfo modelMetrics name newModel occurredAt origin_url output
    output_tokens output_tokens_details outputTokens parent_id parent_session_id parent_thread_id part path payload
    project_id promptTokenCount provider provider_name providerId read reasoning reasoning_output_tokens
    reasoning_tokens reasoningTokens repository_url requestId requests response_item role root say selectedModel
    sequence session session-state session-store session_id session_meta session_type sessionId sessions
    sessionStartTime sha shutdown source sourceSessionId start started_at startTime state status step_index store
    subtype tasks text thinking thinking_tokens thoughts thoughtsTokenCount thoughtsTokens threads time time_created
    timestamp token_count tokens tokens_used tokensIn tokensOut tool tool_calls tool_name tool_use_id toolCalls
    total_token_usage total_tokens totalTokenCount totalTokens ts turn_context type ui_messages usage usage_ledger
    usage_record usageAccountingWatermarks usageMetadata uuid version working_dir workspace_root write""".split())
_OWN_SENTENCES = (
    "Local 4-bucket telemetry only; unindexed remote hosts and web-chat sessions are excluded.",
    "window sessions are all unpriced", "no priced 4-bucket spend in window",
    "used_pct is 0 without --usd-per-pct", "missing --used-pct or --usd-per-pct",
    "stats-cache.json absent or unreadable", "no day with tokens in both sources",
    "stats-cache.json counts streaming chunks; never added to TokenBlame totals",
    "cached_read / (cached_read + fresh_input)", "measured sessions with request_count <= 0",
    "forensics.early_turns (turn 0-0 fresh_input/cached_read) on 0 of 0 measured sessions",
    "VERIFIED_OUTCOME sessions = 0 among 0 measured sessions",
    "UNVERIFIED: 0 baseline (git-worklog) commits could not be author-checked (repo not scanned, unreadable or object "
    "missing) and are counted unfiltered.",
    "UNVERIFIED: 0 repos could not be enumerated (git timeout or error); their commits are missing from this build, not "
    "zero. Rebuild to retry (successful repos stay cached).",
    "UNVERIFIED: Git does not answer in 0 repos; lines, survival and reverts of their commits that are not known from an "
    "earlier build are not measured in this build, not zero.")


@lru_cache(maxsize=1)
def _sentences() -> tuple[str, ...]:
    """The sentences the program itself writes into a report, with 0 for each number."""
    own = (*(author_filter_warning(*a, unconfigured_repos=1, total_repos=1)
             for a in (("opt_out_none",), ("unconfigured",), ("env",))),
           *(note for rows in log_format.UNRECORDED_BUCKETS_BY_PROVIDER.values() for _, note in rows),
           quota.ESTIMATE_NOTE, quota.STALE_RATE, *_OWN_SENTENCES)
    return tuple(sorted((re.sub(r"\d+", "0", s) for s in own), key=len, reverse=True))


def _sentence(text: str) -> Optional[str]:
    m = _RETRY_REASON.fullmatch(text)
    if m:
        return f"{m[1]}{_public_tool_name(m[2]) or _CUSTOM_PUBLIC_NAME}{m[3]}"
    rest = re.sub(r"\d+", "0", text)
    for own in _sentences():
        rest = rest.replace(own, "")
    return None if rest.strip() else text


def _aliases(ir: dict[str, Any], kind: str) -> dict[str, str]:
    """`repo-01`, `repo-02`, … for the names in the fields of this kind, the most frequent first."""
    seen: Counter[str] = Counter()

    def count(value: Any, name: str) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                count(inner, key)
        elif isinstance(value, list):
            for inner in value:
                count(inner, name)
        elif value and _FIELDS.get(name) == kind and str(value) not in GENERIC_LANES:
            seen[str(value)] += 1

    for part in ("futile_burn", "bloat", "repo_leaderboard", "burden_episodes", "feed", "loop_inflation"):
        count(ir.get(part), part)
    return {name: f"{kind}-{i:02d}" for i, (name, _) in enumerate(seen.most_common(), start=1)}


def build_shareable_ir(ir: dict[str, Any], salt: Optional[str] = None) -> dict[str, Any]:
    """The report without names: a new object with the listed fields only, exact in tokens, survival and spikes."""
    eff_salt = salt or os.urandom(16).hex()
    alias = {kind: _aliases(ir, kind) for kind in ("repo", "lane")}

    def shown(value: Any, kind: str) -> Any:
        """`value` as it may leave this machine in a field of this kind."""
        if kind == "forensics":
            return _sanitize_forensics(value)
        if kind.startswith("["):
            return kind
        if kind == "times":
            times = [shown(v, "time") for v in value] if isinstance(value, list) else []
            return times if len(times) == 2 else None
        if isinstance(value, list):
            return [v for v in (shown(v, kind) for v in value) if v is not None]
        if value is None or kind == "null" or isinstance(value, dict):
            return None
        if type(value) in (int, float, bool):
            return value if kind == "number" else shown(str(value), kind)  # an account can stand where a word belongs
        if not isinstance(value, str):
            return None
        if kind in _ALIAS_LENGTH:
            return _hash_token(kind, value, eff_salt, _ALIAS_LENGTH[kind]) if value else value
        if kind in alias:
            return value if value in GENERIC_LANES else alias[kind].get(value) or _hash_token(kind, value, eff_salt, 4)
        if kind == "word":
            return value if value in _WORDS_SHOWN else "other"
        if kind == "sentence":
            return _sentence(value)
        if kind == "day":
            return value if _DAY.fullmatch(value) else "unknown"
        if kind == "time":
            return value if value in _WORDS_SHOWN or _TIME.fullmatch(value) else None
        if kind == "version":
            return value if _VERSION.fullmatch(value) else None
        if kind == "field":
            return value if _LOG_FIELDS.issuperset(value.split(".")) else log_format.HIDDEN
        if kind == "model":
            return public_model_name(value, eff_salt)
        if kind == "tool":
            return _public_tool_name(value) or _CUSTOM_PUBLIC_NAME
        return {"provider": _public_provider, "plan": _public_plan, "loop": _safe_loop_warning}[kind](value)

    def opened(box: Any, name: str) -> Any:
        if isinstance(box, list):
            return [opened(v, name) for v in box if isinstance(v, (dict, list))]
        if name in _MAPS:
            return {shown(str(k), _MAPS[name]): opened(v, "") for k, v in box.items() if isinstance(v, dict)}
        out: dict[str, Any] = {}
        for key, value in box.items():
            objects = isinstance(value, dict) or (isinstance(value, list) and any(isinstance(v, dict) for v in value))
            if (key in _BOXES or key in _MAPS) and (objects or not value and key not in _FIELDS):
                out[key] = opened(value, key) if value else value
            elif key in _FIELDS and type(value) is int and (key == "repos" or name == "repos_by_source"):
                out[key] = value  # how many repositories; elsewhere `repos` is a list of names and `env` a word
            elif key in _FIELDS and (_FIELDS[key] != "number" or value is None or type(value) in (int, float, bool)):
                out[key] = shown(value, _FIELDS[key])
        if "short_oid" in out:
            out["short_oid"] = out.get("oid")  # one commit, one alias
        return out

    out = opened(ir, "")
    for w in (out.get("totals") or {}).get("format_warnings") or []:
        if w["problem"] == log_format.UNKNOWN_TYPE:
            w["field"] = log_format.HIDDEN
    return {**out, "schema": "gwl-token-ledger-shareable/2.0", "shareable_redacted": True}
