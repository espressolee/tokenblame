"""v2.3 follow-up (item 282): leaderboard honest-null, version/parser match, recent-window HTML
feed with --full-feed, and placeholder model ids kept out of the per-model aggregates."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_integrity import _claude_session, _commit_dict, _receipt  # noqa: E402

import tokenblame  # noqa: E402
from tokenblame import cli  # noqa: E402
from tokenblame.harvesters import PARSER_REVISION, parse_antigravity_transcript  # noqa: E402
from tokenblame.joiner import build_observatory_ir  # noqa: E402
from tokenblame.render import DEFAULT_FEED_DAYS, render_observatory_html  # noqa: E402
from tokenblame.schema import SessionRecord, TokenBuckets, is_placeholder_model  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
REPO = "/Users/me/projects/lb-repo"
REPO_MAP = {REPO: ("Projects", "lb-repo")}
T0 = dt.datetime.fromisoformat("2026-11-26T09:00:00+09:00").timestamp()


# writer v3 (#330): hook receipts grant EXACT only via the opt-in, pre-cutover legacy fallback.
LEGACY_RECEIPTS = {"legacy_receipt_fallback": True, "legacy_cutover_epoch": 4_102_444_800.0}


def _ir(sessions, commits=(), receipts=None):
    return build_observatory_ir(
        sessions=sessions, commits=list(commits), episodes=[], repo_map=REPO_MAP,
        harvest_stats={}, provenance_records=receipts, discover_repos=False, compute_survival=False,
        **LEGACY_RECEIPTS,
    )


def _repo_session(sid: str, model: str, out: int) -> SessionRecord:
    return SessionRecord(
        session_id=sid, provider="claude", model=model, status="MEASURED", bucket_fidelity="4_bucket",
        day="2026-11-26", timestamp="2026-11-26T09:00:00+09:00", epoch_sec=T0, cwd=REPO,
        buckets=TokenBuckets(uncached_input=500, visible_output=out),
    )


def _leaderboard_line(html: str) -> str:
    m = re.search(r"Repository Survival &amp; Burn Leaderboard(.*?)</div>\s*</div>", html, re.S)
    assert m, "leaderboard panel missing"
    return m.group(1)


# --------------------------------------------------------------------------- claim 1
class TestLeaderboardHonestNull(unittest.TestCase):
    def test_no_verified_and_no_burn_session_is_null_not_zero(self):
        # a small explore session in a repo: neither a verified nor a high-burn session stands behind the row
        ir = _ir([_repo_session("s-x", "claude-opus-5-5", 2_000)])
        row = ir["repo_leaderboard"][0]
        self.assertEqual(row["verified_sessions"], 0)
        self.assertEqual(row["high_burn_sessions"], 0)
        self.assertIsNone(row["verified_cost_usd"])
        self.assertIsNone(row["high_burn_cost_usd"])
        html = render_observatory_html(ir, view_mode="public")
        line = _leaderboard_line(html)
        self.assertNotIn("$0.00", line)
        self.assertIn("Verified UNMEASURED", line)
        self.assertIn("Burn UNMEASURED", line)

    def test_unpriced_high_burn_session_is_null(self):
        ir = _ir([_repo_session("s-hb", "unpriced-preview-model", 40_000)])
        row = ir["repo_leaderboard"][0]
        self.assertEqual(row["high_burn_sessions"], 1)
        self.assertIsNone(row["high_burn_cost_usd"])

    def test_priced_high_burn_and_verified_sessions_keep_a_number(self):
        oid = "c" * 40
        verified = _claude_session("s-ok", T0, REPO)
        burn = _repo_session("s-hb", "claude-opus-5-5", 40_000)
        burn.epoch_sec = T0 + 7 * 86400  # far from the commit, so it stays unlinked
        burn.day = "2026-12-03"
        ir = _ir([verified, burn], [_commit_dict(oid, T0 + 300, REPO)],
                 [_receipt(oid, "s-ok", REPO, T0 + 300, oid_source="stdout_oid")])
        self.assertEqual(verified.attribution, "VERIFIED_OUTCOME")
        self.assertEqual(burn.attribution, "HIGH_BURN_NO_COMMIT")
        row = ir["repo_leaderboard"][0]
        self.assertIsInstance(row["verified_cost_usd"], float)
        self.assertGreater(row["verified_cost_usd"], 0.0)
        self.assertIsInstance(row["high_burn_cost_usd"], float)
        self.assertGreater(row["high_burn_cost_usd"], 0.0)
        line = _leaderboard_line(render_observatory_html(ir, view_mode="public"))
        self.assertIn(f"Verified ${row['verified_cost_usd']:,.2f}", line)
        self.assertIn(f"Burn ${row['high_burn_cost_usd']:,.2f}", line)

    def test_pre_fix_ir_row_without_cost_keys_renders_unmeasured(self):
        ir = _ir([_repo_session("s-x", "claude-opus-5-5", 2_000)])
        for k in ("verified_cost_usd", "high_burn_cost_usd"):
            ir["repo_leaderboard"][0].pop(k)
        line = _leaderboard_line(render_observatory_html(ir, view_mode="public"))
        self.assertNotIn("$0.00", line)


# --------------------------------------------------------------------------- claim 2
class TestVersionMatchesParser(unittest.TestCase):
    def test_package_version_is_the_parser_revision(self):
        self.assertEqual(PARSER_REVISION, "v3.1")
        self.assertEqual(tokenblame.__version__, "3.1.1")
        py = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "3.1.1"', py)

    def test_html_title_names_the_parser_version(self):
        ir = _ir([_repo_session("s-x", "claude-opus-5-5", 2_000)])
        self.assertIn("<title>TokenBlame v3.1.1 ", render_observatory_html(ir))


# --------------------------------------------------------------------------- claim 3
def _large_ir(days: int = 400, sessions_per_day: int = 6, commits_per_day: int = 1) -> dict:
    """Synthetic IR with one active feed day per calendar day, newest first."""
    ir = _ir([_repo_session("seed", "claude-opus-5-5", 2_000)])
    last = dt.date(2026, 12, 9)
    tmpl = ir["feed"][0]["session_list"][0]
    feed = []
    for i in range(days):
        day = (last - dt.timedelta(days=i)).isoformat()
        sl = []
        for j in range(sessions_per_day):
            s = json.loads(json.dumps(tmpl))
            s["session_id"] = f"sess-{i:04d}-{j}"
            s["day"] = day
            s["forensics"] = {"loop_warning": f"RETRY_LOOP(Edit x{j + 3})", "top_spikes": [], "tool_counts": {"Edit": j + 3}}
            sl.append(s)
        commits = [{"oid": f"{i:04d}{k:04d}{'a' * 32}", "short_oid": f"{i:04d}{k:04d}", "lanes": ["Projects"],
                    "repos": ["lb-repo"], "subject": f"synthetic commit {i}-{k}",
                    "clock_ts": f"{day}T{23 - k // 60:02d}:{59 - k % 60:02d}:00+09:00"}
                   for k in range(commits_per_day)]  # newest first, as the joiner emits
        feed.append({"day": day, "commits": commits_per_day, "episodes": 0, "fresh_input": 500 * sessions_per_day,
                     "cached_read": 0, "generated_output": 2000 * sessions_per_day, "cost_usd": 1.0,
                     "commit_list": commits, "episode_list": [], "session_list": sl})
    ir["feed"] = feed
    return ir


def _feed_days(html: str) -> list[str]:
    feed = html.split('<section id="feed">', 1)[1].split("</section>", 1)[0]
    return re.findall(r'<details class="day-group" data-day="([^"]+)"', feed)


class TestFeedWindow(unittest.TestCase):
    def test_default_renders_only_the_recent_window(self):
        ir = _large_ir()
        days = _feed_days(render_observatory_html(ir))
        self.assertEqual(DEFAULT_FEED_DAYS, 30)
        self.assertEqual(len(days), 30)
        self.assertEqual(days[0], "2026-12-09")
        self.assertEqual(days[-1], "2026-11-10")
        # the IR itself (store, summary --days) keeps every day
        self.assertEqual(len(ir["feed"]), 400)

    def test_full_feed_renders_every_day(self):
        ir = _large_ir()
        self.assertEqual(len(_feed_days(render_observatory_html(ir, feed_days=None))), 400)

    def test_window_is_calendar_days_not_active_day_count(self):
        ir = _large_ir(days=60)
        ir["feed"] = ir["feed"][::7]  # one active day a week
        days = _feed_days(render_observatory_html(ir))
        self.assertEqual(days, [d["day"] for d in ir["feed"] if d["day"] >= "2026-11-10"])

    def test_truncation_is_stated_in_the_page(self):
        html = render_observatory_html(_large_ir())
        self.assertIn("--full-feed", html)
        self.assertIn("30 of 400 active days", html)
        full = render_observatory_html(_large_ir(), feed_days=None)
        self.assertNotIn("--full-feed", full.split('<section id="feed">', 1)[1])

    def test_dense_day_lists_the_top_sessions_and_states_the_rest(self):
        from tokenblame.render import DEFAULT_FEED_SESSIONS_PER_DAY
        ir = _large_ir(days=3, sessions_per_day=40)
        for fd in ir["feed"]:
            for j, s in enumerate(fd["session_list"]):
                s["buckets"]["generated_output"] = 10_000 - j  # already sorted by output, as the joiner emits
        html = render_observatory_html(ir)
        feed = html.split('<section id="feed">', 1)[1].split("</section>", 1)[0]
        self.assertEqual(DEFAULT_FEED_SESSIONS_PER_DAY, 25)
        self.assertEqual(feed.count('data-kind="session"'), 3 * 25)
        self.assertEqual(feed.count("15 smaller sessions not listed"), 3)
        self.assertIn("<span>40 sessions</span>", feed)  # the day pill keeps the true count
        # session j carries RETRY_LOOP(Edit x{j+3}): the top 25 by output are j=0..24
        self.assertIn("RETRY_LOOP(Edit x27)", feed)
        self.assertNotIn("RETRY_LOOP(Edit x28)", feed)
        full = render_observatory_html(ir, feed_days=None).split('<section id="feed">', 1)[1]
        self.assertEqual(full.count('data-kind="session"'), 3 * 40)
        self.assertNotIn("smaller sessions not listed", full)

    def test_dense_day_lists_the_latest_commits_and_states_the_rest(self):
        from tokenblame.render import DEFAULT_FEED_COMMITS_PER_DAY
        ir = _large_ir(days=2, sessions_per_day=1, commits_per_day=70)
        feed = render_observatory_html(ir).split('<section id="feed">', 1)[1].split("</section>", 1)[0]
        self.assertEqual(DEFAULT_FEED_COMMITS_PER_DAY, 25)
        self.assertEqual(feed.count('data-kind="commit"'), 2 * 25)
        self.assertEqual(feed.count("45 earlier commits not listed"), 2)
        self.assertIn("<span>70 commits</span>", feed)
        self.assertIn("synthetic commit 0-24<", feed)
        self.assertNotIn("synthetic commit 0-25<", feed)
        full = render_observatory_html(ir, feed_days=None).split('<section id="feed">', 1)[1]
        self.assertEqual(full.count('data-kind="commit"'), 2 * 70)

    def test_default_html_is_much_smaller_than_full(self):
        ir = _large_ir()
        small = len(render_observatory_html(ir).encode("utf-8"))
        full = len(render_observatory_html(ir, feed_days=None).encode("utf-8"))
        self.assertLess(small * 5, full)

    def test_build_flag_reaches_the_renderer(self):
        res = {"totals": {"measured_buckets": {"generated_output": 1, "fresh_input": 1, "cached_read": 0},
                          "api_equiv_cost_usd": None, "commits": 0, "durability": {}},
               "discovered_repos_count": 0, "html_path": "/tmp/x.html"}
        for argv, want in ((["build"], False), (["build", "--full-feed"], True)):
            with mock.patch.object(cli, "build_command", return_value=res) as bc:
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(argv), 0)
            self.assertEqual(bc.call_args.kwargs.get("full_feed"), want)

    def test_build_command_passes_window_to_both_pages(self):
        seen = []

        def fake_render(ir, **kw):
            seen.append(kw.get("feed_days", "missing"))
            return "<html></html>"

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            with mock.patch.object(cli, "harvest_all", return_value=([], {})), \
                    mock.patch.object(cli, "build_observatory_ir", return_value=_ir([])), \
                    mock.patch.object(cli, "render_observatory_html", side_effect=fake_render), \
                    mock.patch.object(cli, "write_observatory_store"):
                cli.build_command(None, None, out, None, None, shareable=True)
                cli.build_command(None, None, out, None, None, shareable=True, full_feed=True)
        self.assertEqual(seen, [DEFAULT_FEED_DAYS, DEFAULT_FEED_DAYS, None, None])


# --------------------------------------------------------------------------- claim 4
class TestPlaceholderModel(unittest.TestCase):
    def test_predicate(self):
        for m in ("MODEL_PLACEHOLDER_M318", "MODEL_PLACEHOLDER_M7", "model_placeholder_m42", "MODEL_PLACEHOLDER"):
            self.assertTrue(is_placeholder_model(m), m)
        for m in ("claude-opus-5-5", "antigravity-ide", "gemini-4-neon-high", "", None, "my-placeholder-notes"):
            self.assertFalse(is_placeholder_model(m), m)

    def _write(self, td: str, lines: list[dict]) -> Path:
        p = Path(td) / "brain" / "conv-ph" / ".system_generated" / "logs" / "transcript.jsonl"
        p.parent.mkdir(parents=True)
        p.write_text("".join(json.dumps(x) + "\n" for x in lines))
        return p

    def test_antigravity_placeholder_step_folds_into_the_unknown_model(self):
        with tempfile.TemporaryDirectory() as td:
            p = self._write(td, [
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-11-19T18:00:00Z",
                 "model": "gemini-4-neon-high", "input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 50},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": "2026-11-19T18:03:58Z",
                 "model": "MODEL_PLACEHOLDER_M318", "input_tokens": 70, "cache_read_tokens": 300, "output_tokens": 7},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-11-19T18:05:00Z",
                 "input_tokens": 30, "cache_read_tokens": 100, "output_tokens": 3},
            ])
            with mock.patch.dict(os.environ, {"TOKENBLAME_TZ": "UTC"}):
                recs = parse_antigravity_transcript(p, {})
        by_model = {r.model: r for r in recs}
        self.assertEqual(sorted(by_model), ["antigravity-ide", "gemini-4-neon-high"])
        # tokens are kept: the placeholder step is counted under the unknown-model bucket
        self.assertEqual(by_model["antigravity-ide"].buckets.visible_output, 10)
        self.assertEqual(by_model["antigravity-ide"].buckets.cached_read, 400)

    def test_cached_placeholder_record_is_kept_out_of_aggregates(self):
        # a record from a harvest cache written before the parser fix still carries the raw id
        s = SessionRecord(
            session_id="conv-ph", provider="antigravity", model="MODEL_PLACEHOLDER_M318", status="MEASURED",
            bucket_fidelity="4_bucket", day="2026-11-20", timestamp="2026-11-20T02:03:58+08:00", epoch_sec=T0,
            cwd=None, request_count=1, buckets=TokenBuckets(uncached_input=4973, cached_read=133340, visible_output=747),
        )
        ir = _ir([s])
        names = [m["model"] for m in ir["models"]]
        self.assertNotIn("MODEL_PLACEHOLDER_M318", names)
        self.assertNotIn("MODEL_PLACEHOLDER_M318", ir["prefix_health"]["by_model"])
        self.assertIn("antigravity-ide", ir["prefix_health"]["by_model"])
        self.assertEqual(ir["totals"]["measured_buckets"]["generated_output"], 747)
        html = render_observatory_html(ir)
        self.assertNotIn("MODEL_PLACEHOLDER", html)
        self.assertNotIn("MODEL_PLACEHOLDER", json.dumps(ir))


# --------------------------------------------------------------------------- P0 gate (a)
_COST_KEY = re.compile(r"cost|usd|spend", re.IGNORECASE)
_NOT_USD = re.compile(r"disclaimer|definition|_input_equiv$", re.IGNORECASE)


def _cost_fields(obj, path="$"):
    """Yield (path, value) for every USD-valued key anywhere in a JSON-like tree."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}"
            if _COST_KEY.search(str(k)) and not _NOT_USD.search(str(k)) and not isinstance(v, (dict, list)):
                yield p, v
            yield from _cost_fields(v, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _cost_fields(v, f"{path}[{i}]")


def _zero_priced_world():
    """Every attribution path the joiner has, built only from unpriced sessions."""
    unp = "unpriced-preview-model"
    oid = "d" * 40
    verified = _claude_session("s-ver", T0, REPO)
    verified.model = unp
    explore = _repo_session("s-exp", unp, 2_000)
    burn = _repo_session("s-hb", unp, 40_000)
    burn.epoch_sec, burn.day = T0 + 7 * 86400, "2026-12-03"
    nongit = _repo_session("s-ng", unp, 3_000)
    nongit.cwd = "/Users/me/scratch"
    agy = SessionRecord(session_id="conv-1", provider="antigravity", model="MODEL_PLACEHOLDER_M9", status="MEASURED",
                        bucket_fidelity="4_bucket", day="2026-11-27", timestamp="2026-11-27T09:00:00+09:00",
                        epoch_sec=T0 + 86400, cwd=None, buckets=TokenBuckets(uncached_input=10, visible_output=5))
    sessions = [verified, explore, burn, nongit, agy]
    ir = _ir(sessions, [_commit_dict(oid, T0 + 300, REPO)],
             [_receipt(oid, "s-ver", REPO, T0 + 300, oid_source="stdout_oid")])
    return ir, sessions


class TestZeroPricedFieldsAreNeverZero(unittest.TestCase):
    """Release gate: a USD field with no priced session behind it is None/UNMEASURED, never 0.0."""

    def setUp(self):
        self.ir, self.sessions = _zero_priced_world()
        attrs = {s.attribution for s in self.sessions}
        self.assertTrue({"VERIFIED_OUTCOME", "HIGH_BURN_NO_COMMIT", "NON_GIT_WORKSPACE"} <= attrs, attrs)

    def _assert_no_zero(self, tree, where):
        fields = list(_cost_fields(tree))
        self.assertTrue(fields, f"{where}: walker found no cost fields")
        bad = [(p, v) for p, v in fields if v is not None and not (isinstance(v, str) and not re.search(r"\d", v))]
        self.assertEqual(bad, [], f"{where}: USD field built from zero priced sessions is not None")

    def test_ir_tree(self):
        self._assert_no_zero(self.ir, "IR")

    def test_shareable_ir_tree(self):
        from tokenblame.redact import build_shareable_ir
        self._assert_no_zero(build_shareable_ir(self.ir, salt="s"), "shareable IR")

    def test_columns_report_and_headline(self):
        from tokenblame.columns import column_report, columns_headline
        rows = [r for fd in self.ir["feed"] for r in fd["session_list"]]
        with mock.patch.dict(os.environ, {"TOKENBLAME_CONTROL_PLANE_PATHS": REPO}):
            self._assert_no_zero(column_report(rows, {}, [], None), "column_report")
            headline = columns_headline(rows)
        self.assertIsNone(headline["control_plane_cost_share"])

    def test_store_and_summary_payloads(self):
        from tokenblame.store import write_observatory_store
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            write_observatory_store(out / "observatory.sqlite", self.ir, self.sessions, [], [])
            with redirect_stdout(io.StringIO()):
                for days in (None, 3650):
                    self._assert_no_zero(cli.summary_command(out, out, out, days=days, as_json=True),
                                         f"store summary days={days}")
            (out / "observatory.sqlite").unlink()
            (out / "observatory-ir.json").write_text(json.dumps(self.ir), encoding="utf-8")
            with redirect_stdout(io.StringIO()):
                for days in (None, 3650):
                    self._assert_no_zero(cli.summary_command(out, out, out, days=days, as_json=True),
                                         f"IR summary days={days}")

    def test_html_pages(self):
        from tokenblame.redact import build_shareable_ir
        for name, page in (("private", render_observatory_html(self.ir)),
                           ("public", render_observatory_html(self.ir, view_mode="public")),
                           ("shareable", render_observatory_html(build_shareable_ir(self.ir, salt="s")))):
            body = page.split("<script>", 1)[0]
            self.assertNotRegex(body, r"\$0\.00\b", name)
            self.assertNotRegex(body, r'data-cost="0(\.0+)?"', name)
            self.assertIn("UNMEASURED", body, name)

    def test_heatmap_tooltip_does_not_turn_blank_cost_into_zero(self):
        from tokenblame.render import INTERACTION_SCRIPT
        self.assertIn('c.dataset.cost === ""', INTERACTION_SCRIPT)
        self.assertIn("UNMEASURED", INTERACTION_SCRIPT)


# --------------------------------------------------------------------------- P0 gate (b)
class TestPricingFile(unittest.TestCase):
    def _file(self, td, payload) -> Path:
        p = Path(td) / "prices.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return p

    def test_no_default_file(self):
        from tokenblame.schema import resolve_model_pricing
        self.assertEqual(resolve_model_pricing("unpriced-preview-model"), (None, "unpriced"))
        import inspect
        self.assertIsNone(inspect.signature(cli.build_command).parameters["pricing_file"].default)
        with mock.patch.object(cli, "build_command", return_value=None) as bc:
            with redirect_stdout(io.StringIO()):
                try:
                    cli.main(["build"])
                except TypeError:
                    pass  # the stub result is not printable; only the call matters
        self.assertIsNone(bc.call_args.kwargs.get("pricing_file"))

    def test_loader_rejects_bad_files(self):
        from tokenblame.schema import load_pricing_file
        bad = [
            [],                                                        # not an object
            {"x": 1},                                                  # no "models"
            {"models": {"m": {"input": 1, "output": 2}}},              # missing cache rates
            {"models": {"m": {"input": -1, "cache_write": 1, "cache_read": 1, "output": 1}}},
            {"models": {"m": {"input": "1", "cache_write": 1, "cache_read": 1, "output": 1}}},
            {"models": {"m": {"input": 1, "cache_write": 1, "cache_read": 1, "output": 1, "typo": 2}}},
        ]
        with tempfile.TemporaryDirectory() as td:
            for payload in bad:
                with self.assertRaises(ValueError, msg=payload):
                    load_pricing_file(self._file(td, payload))

    def test_file_prices_only_inside_its_scope_and_is_labelled(self):
        from tokenblame.schema import load_pricing_file, resolve_model_pricing, user_pricing
        with tempfile.TemporaryDirectory() as td:
            rates = load_pricing_file(self._file(td, {"models": {
                "Unpriced-Preview-Model": {"input": 1.0, "cache_write": 1.25, "cache_read": 0.1, "output": 4.0},
                "claude-opus-5-5": {"input": 9.0, "cache_write": 9.0, "cache_read": 9.0, "output": 9.0}}}))
        with user_pricing(rates):
            self.assertEqual(resolve_model_pricing("unpriced-preview-model"),
                             ((1.0, 1.25, 0.1, 4.0), "user_pricing_file"))
            self.assertEqual(resolve_model_pricing("claude-opus-5-5")[1], "user_pricing_file")
        self.assertEqual(resolve_model_pricing("unpriced-preview-model"), (None, "unpriced"))
        self.assertEqual(resolve_model_pricing("claude-opus-5-5")[1], "official_snapshot")

    def test_build_reports_which_sessions_the_file_priced(self):
        sessions = [_repo_session("s-a", "unpriced-preview-model", 2_000),
                    _repo_session("s-b", "unpriced-preview-model", 3_000),
                    _repo_session("s-c", "other-unpriced-model", 1_000),
                    _repo_session("s-d", "claude-opus-5-5", 1_000)]
        with tempfile.TemporaryDirectory() as td:
            pf = self._file(td, {"models": {
                "unpriced-preview-model": {"input": 1.0, "cache_write": 1.25, "cache_read": 0.1, "output": 4.0},
                "never-seen-model": {"input": 1.0, "cache_write": 1.0, "cache_read": 1.0, "output": 1.0}}})
            out = Path(td) / "out"

            def offline_ir(**kw):  # never scan the real home for repos
                return build_observatory_ir(**{**kw, "repo_map": REPO_MAP, "discover_repos": False,
                                               "compute_survival": False})

            with mock.patch.object(cli, "harvest_all", return_value=(sessions, {})), \
                    mock.patch.object(cli, "build_observatory_ir", side_effect=offline_ir):
                res = cli.build_command(None, None, out, None, None, pricing_file=pf)
            ir = json.loads((out / "observatory-ir.json").read_text(encoding="utf-8"))
        rep = res["pricing_file"]
        self.assertEqual(rep["priced_sessions"], 2)
        self.assertEqual(rep["by_model"]["unpriced-preview-model"]["sessions"], 2)
        self.assertEqual(rep["by_model"]["unpriced-preview-model"]["was"], "unpriced")
        self.assertEqual(sorted(rep["by_model"]["unpriced-preview-model"]["session_ids"]), ["s-a", "s-b"])
        self.assertEqual(rep["unused_models"], ["never-seen-model"])
        self.assertEqual(rep["still_unpriced_sessions"], 1)
        row = {m["model"]: m for m in ir["models"]}["unpriced-preview-model"]
        self.assertEqual(row["pricing_source"], "user_pricing_file")
        self.assertGreater(row["api_equiv_cost_usd"], 0.0)
        self.assertEqual(ir["totals"]["pricing_coverage"]["user_file_sessions"], 2)
        self.assertEqual(ir["totals"]["pricing_coverage"]["unpriced_sessions"], 1)
        # the override is scoped to that build
        from tokenblame.schema import resolve_model_pricing
        self.assertEqual(resolve_model_pricing("unpriced-preview-model"), (None, "unpriced"))

    def test_cli_flag_and_bad_file_exit_code(self):
        res = {"totals": {"measured_buckets": {"generated_output": 1, "fresh_input": 1, "cached_read": 0},
                          "api_equiv_cost_usd": None, "commits": 0, "durability": {}},
               "discovered_repos_count": 0, "html_path": "/tmp/x.html",
               "pricing_file": {"path": "p.json", "priced_sessions": 3, "by_model": {"m": {"sessions": 3}},
                                "unused_models": [], "still_unpriced_sessions": 0}}
        with mock.patch.object(cli, "build_command", return_value=res) as bc:
            with redirect_stdout(io.StringIO()) as buf:
                self.assertEqual(cli.main(["build", "--pricing-file", "p.json"]), 0)
        self.assertEqual(bc.call_args.kwargs.get("pricing_file"), Path("p.json"))
        self.assertIn("Pricing file: priced 3 sessions", buf.getvalue())
        with tempfile.TemporaryDirectory() as td:
            bad = self._file(td, {"models": {"m": {"input": 1}}})
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                self.assertEqual(cli.main(["build", "--pricing-file", str(bad), "--out-dir", td]), 2)
        self.assertIn("pricing file", err.getvalue())


if __name__ == "__main__":
    unittest.main()
