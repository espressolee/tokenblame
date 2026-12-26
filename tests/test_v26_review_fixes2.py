"""Repair 2/2 (final) for the v2.6 Codex re-review (ctx_3f1814e8de60): ported counterexamples R1-R6.

Reviewer originals: harlequin/out/rereview318/test_attacks.py and test_adversarial.py (TestBloat).
Each class names the finding it ports. Policy choices that differ from the reviewer's literal assertion
are stated next to the test (host-tag: refused with exit 2 instead of scrubbed with exit 0;
surrogate: refused at import instead of persisted).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tokenblame import bloat, cli, ledger, store, survival  # noqa: E402
from tokenblame.redact import is_plain_model_id  # noqa: E402

UTC = dt.timezone.utc


def row(**changes):
    result = dict(schema_version=ledger.LEDGER_SCHEMA_VERSION, provider="claude",
                  session_id="s1", host_tag="host-a", model="claude-opus-4-6",
                  started_at="2026-10-01T10:00:00+00:00", ended_at="2026-10-01T11:00:00+00:00",
                  turn_count=10, uncached_input=1000, cache_write=2000, cached_read=3000,
                  visible_output=400, reasoning_output=100, api_equiv_cost_usd=0.0315)
    result.update(changes)
    return result


def session(**changes):
    obj = ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(row())))
    for key, value in changes.items():
        setattr(obj, key, value)
    return obj


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def export_cli(self, directory, *extra, **changes):
        store.write_observatory_store(directory / "observatory.sqlite", {}, [session(**changes)], [], [])
        return self.run_cli(["export-ledger", "--out-dir", str(directory), "--no-refresh", "--json", *extra])

    def quota(self, directory, paths):
        argv = ["quota", "--out-dir", str(directory), "--no-refresh", "--json",
                "--reset-anchor", "2026-10-01T00:00:00Z", "--used-pct", "50", "--as-of", "2026-10-02T00:00:00Z"]
        for p in paths:
            argv.extend(["--import-ledger", str(p)])
        return self.run_cli(argv)


# ---------------------------------------------------------------- R1a case-insensitive credential prefixes
class TestR1aCaseVariantCredential(_TmpCase):
    def test_case_variant_credential_model_not_exported_by_cli(self):
        canary = "SK-review318-secret"
        code, text, err = self.export_cli(self.tmp, model=canary)
        self.assertEqual(code, 0, err)
        self.assertNotIn(canary, text, "case-variant credential model survives real store -> export CLI")

    def test_case_variant_credential_model_not_in_shareable_build_cli(self):
        canary = "SK-review318-secret"
        source = self.tmp / "source.jsonl"
        ledger.write_ledger_jsonl(source, [row(model=canary)])
        # Isolate unrelated local sources; parsing, merge, IR, redaction, renderer, store and CLI are real.
        with contextlib.ExitStack() as stack:
            for name, value in [("harvest_all", ([], {})), ("load_git_worklog", ([], {})),
                                ("load_episodes", []), ("load_wb_handoffs", []),
                                ("load_workspace_context", {}), ("load_commit_provenance", []),
                                ("nocheat_verdicts_for", [])]:
                stack.enter_context(mock.patch.object(cli, name, return_value=value))
            stack.enter_context(mock.patch("tokenblame.joiner.discover_local_git_repos", return_value={}))
            code, _, err = self.run_cli(["build", "--out-dir", str(self.tmp / "build"), "--shareable", "--json",
                                         "--import-ledger", str(source)])
        self.assertEqual(code, 0, err)
        rendered = (self.tmp / "build/shareable-observatory.html").read_text(encoding="utf-8")
        self.assertNotIn(canary, rendered, "case-variant credential survives public CLI shareable HTML")

    def test_ordinary_models_still_plain(self):
        for model in ("claude-opus-5-5", "gpt-5.1-codex", "qwen3:8b", "deepseek-r1", "gemini-2.5-pro",
                      "claude-opus-4@20250514"):
            with self.subTest(model=model):
                self.assertTrue(is_plain_model_id(model))


_PREFIXES = ("sk-", "sk_", "pk-", "rk_", "ghp_", "gho_", "ghs_", "github_pat_", "glpat-", "xoxb-", "xoxp-",
             "AKIA", "AIza", "hf_", "npm_", "eyJ")
# Lookalikes: fullwidth letters, Kelvin sign (folds to k), long s (folds to s), Cyrillic dze / es.
_LOOKALIKE = {"s": ("ｓ", "ſ", "ѕ"), "k": ("ｋ", "K"), "p": ("ｐ", "р"), "g": ("ｇ",), "h": ("ｈ",),
              "e": ("ｅ", "е"), "a": ("ａ", "а"), "i": ("ｉ", "і")}


def _credential_variant(rng: random.Random) -> str:
    prefix = rng.choice(_PREFIXES)
    chars = []
    for ch in prefix:
        roll = rng.random()
        if roll < 0.15 and ch.lower() in _LOOKALIKE:
            chars.append(rng.choice(_LOOKALIKE[ch.lower()]))
        elif roll < 0.6:
            chars.append(ch.swapcase())
        else:
            chars.append(ch)
    alnum = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    body = "".join(rng.choice(alnum) for _ in range(rng.randrange(12, 32)))
    if prefix == "eyJ":
        body += "." + "".join(rng.choice(alnum) for _ in range(10))
    lead = rng.choice(["", "", "x-", "build."])
    return lead + "".join(chars) + body


class TestR1SeededCredentialVariants(unittest.TestCase):
    def test_seeded_600_case_and_unicode_credential_variants_never_exported(self):
        rng = random.Random(3182612)
        for i in range(600):
            canary = _credential_variant(rng)
            with self.subTest(case=i, canary=canary):
                self.assertFalse(is_plain_model_id(canary), "credential variant shown as a plain model id")
                recs = ledger.export_ledger_records([session(model=canary, session_id=canary)])
                self.assertNotIn(canary, json.dumps(recs, ensure_ascii=False))
                try:
                    tag = ledger.sanitize_host_tag(canary)
                except ValueError as exc:
                    self.assertNotIn(canary, str(exc), "refusal message echoes the credential")
                else:
                    self.fail(f"credential-shaped host_tag accepted as {tag!r}")


# ---------------------------------------------------------------- R1b host tag
class TestR1bHostTag(_TmpCase):
    def test_known_credential_host_tag_refused_by_export_cli(self):
        # Policy: an explicit --host-tag the scrubber recognizes as a credential is refused (exit 2), not exported.
        for canary in ("sk-review318-secret", "SK-review318-secret"):
            with self.subTest(canary=canary):
                code, text, err = self.export_cli(self.tmp, "--host-tag", canary)
                self.assertNotIn(canary, text, "known-prefix secret survives explicit host-tag sanitization")
                self.assertNotIn(canary, err, "refusal echoes the credential")
                self.assertEqual(code, 2, err)

    def test_known_credential_host_tag_refused_on_import(self):
        for canary in ("sk-review318-secret", "Pk-review318-secret", "xoxb-review318"):
            with self.subTest(canary=canary):
                with self.assertRaises(ValueError) as ctx:
                    ledger.parse_ledger_row(json.dumps(row(host_tag=canary)))
                self.assertNotIn(canary, str(ctx.exception))

    def test_ordinary_host_tags_still_accepted(self):
        for tag in ("linux-gpu-01", "host-a", "skynet-01", "desk-01", "wsl-box", "corp-ssh-node"):
            with self.subTest(tag=tag):
                self.assertEqual(ledger.sanitize_host_tag(tag), tag)


# ---------------------------------------------------------------- R1c session-ID allowlist
class TestR1cSessionIdAllowlist(_TmpCase):
    def test_prefix_free_secret_session_id_not_exported_by_cli(self):
        canary = "disclose-the-password"
        code, text, err = self.export_cli(self.tmp, session_id=canary)
        self.assertEqual(code, 0, err)
        self.assertNotIn(canary, text, "prefix-free secret session id survives store -> export CLI")

    def test_known_provider_session_id_shapes_are_hashed_too(self):
        for sid in ("0b8f4c1e-6a2d-4f0e-9b1a-3c5d7e9f1a2b",           # claude / gemini / antigravity / codex
                    "0B8F4C1E-6A2D-4F0E-9B1A-3C5D7E9F1A2B",
                    "rollout-2026-10-01T10-00-00-0b8f4c1e-6a2d-4f0e-9b1a-3c5d7e9f1a2b",  # codex file stem
                    "agent-a1b2c3d4",                                  # claude sub-agent file stem
                    "ses_4f2a9b8c7d6e5f4a3b2c1d0e9f",                  # opencode
                    "session-2026-10-01T10-00-4a1b2c3d",               # gemini file stem
                    "3f9a0c7e1b2d4e6f"):                               # bare hex id
            with self.subTest(sid=sid):
                self.assertRegex(ledger.export_ledger_records([session(session_id=sid)])[0]["session_id"],
                                 r"\Asess-[0-9a-f]{12}\Z")

    def test_hashed_session_id_is_stable_across_reexport(self):
        first = ledger.export_ledger_records([session(session_id="free-text-id")])[0]
        self.assertNotIn("free-text-id", json.dumps(first))
        again = ledger.export_ledger_records(
            [ledger.imported_row_to_session_record(ledger.parse_ledger_row(json.dumps(first)))])[0]
        self.assertEqual(again["session_id"], first["session_id"], "re-export re-hashes an already hashed id")


# ---------------------------------------------------------------- R2 survival cost precedence
class TestR2SurvivalImportedCost(_TmpCase):
    def test_custom_import_cost_matches_all_consumers(self):
        source = self.tmp / "custom.jsonl"
        ledger.write_ledger_jsonl(source, [row(api_equiv_cost_usd=7.0)])
        sessions, _ = ledger.merge_sessions_with_ledgers([], [source])
        obj = sessions[0]
        self.assertEqual(obj.to_dict()["api_equiv_cost_usd"], 7.0)
        store.write_observatory_store(self.tmp / "observatory.sqlite", {}, sessions, [], [])
        with contextlib.closing(sqlite3.connect(self.tmp / "observatory.sqlite")) as conn:
            self.assertEqual(conn.execute("select cost_usd from sessions_fact").fetchone()[0], 7.0)
        code, text, err = self.quota(self.tmp, [])
        self.assertEqual(code, 0, err)
        quota_cost = json.loads(text)["window_api_equiv_usd"]
        self.assertEqual(quota_cost, 7.0)
        epoch = dt.datetime(2026, 1, 1, tzinfo=UTC).timestamp()
        oids = {f"oid{i}": dict(epoch_sec=epoch) for i in range(5)}
        lines = {oid: dict(added=20, surviving=20) for oid in oids}
        # Imported wire has no Git links: the helper input is explicitly given confirmed links.
        obj.linked_oids = list(oids)
        obj.causality_tier = "GIT_SHA_META"
        measured = survival.compute_surviving_efficiency([obj], oids, lines,
                                                         as_of_epoch=epoch + 40 * 86400)["models"][0]
        self.assertEqual(measured["confirmed_cost_usd"], quota_cost,
                         "SessionRecord survival re-estimates a source-host $7 custom price")


# ---------------------------------------------------------------- R3 start time through SQLite
class TestR3StartTimePersistence(_TmpCase):
    def test_imported_start_time_survives_store_and_export_cli(self):
        source = self.tmp / "source.jsonl"
        ledger.write_ledger_jsonl(source, [row()])
        records, _ = ledger.merge_sessions_with_ledgers([], [source])
        store.write_observatory_store(self.tmp / "observatory.sqlite", {}, records, [], [])
        code, text, err = self.run_cli(["export-ledger", "--out-dir", str(self.tmp), "--no-refresh", "--json"])
        self.assertEqual(code, 0, err)
        exported = json.loads(text)["records"][0]
        self.assertEqual(exported["started_at"], row()["started_at"],
                         "SQLite persistence drops imported_started_at before public CLI re-export")
        self.assertEqual(exported["ended_at"], row()["ended_at"])


# ---------------------------------------------------------------- R4 oversized cost
class TestR4OversizedCost(_TmpCase):
    def test_oversized_cost_is_valueerror_not_crash(self):
        try:
            ledger.parse_ledger_row(json.dumps(row(api_equiv_cost_usd=10 ** 309)))
        except ValueError:
            return
        except Exception as exc:  # noqa: BLE001 - the finding is exactly a non-ValueError escape
            self.fail(f"strict parser crashes on integer cost: {type(exc).__name__}: {exc}")
        self.fail("oversized cost was accepted")

    def test_large_finite_integer_cost_still_accepted(self):
        self.assertEqual(ledger.parse_ledger_row(json.dumps(row(api_equiv_cost_usd=12)))["api_equiv_cost_usd"], 12.0)

    def test_oversized_cost_conflict_cli_exits_two(self):
        paths = [self.tmp / "a.jsonl", self.tmp / "b.jsonl"]
        for p, cost in zip(paths, [1, 10 ** 309]):
            p.write_text(json.dumps(row(api_equiv_cost_usd=cost)) + "\n", encoding="utf-8")
        try:
            code, _, err = self.quota(self.tmp, paths)
        except Exception as exc:  # noqa: BLE001
            self.fail(f"quota CLI leaks {type(exc).__name__} before conflict refusal: {exc}")
        self.assertEqual(code, 2, err)

    def test_native_quota_oversized_cost_process_exits_two(self):
        source = self.tmp / "huge-cost.jsonl"
        source.write_text(json.dumps(row(api_equiv_cost_usd=10 ** 309)) + "\n", encoding="utf-8")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        argv = [sys.executable, "-m", "tokenblame.cli", "quota", "--out-dir", str(self.tmp),
                "--no-refresh", "--json", "--reset-anchor", "2026-10-01T00:00:00Z",
                "--used-pct", "50", "--as-of", "2026-10-02T00:00:00Z", "--import-ledger", str(source)]
        result = subprocess.run(argv, capture_output=True, text=True, env=env, cwd=str(ROOT), timeout=120)
        self.assertEqual(result.returncode, 2,
                         f"native quota process crashes with exit {result.returncode} instead of refusal exit 2: "
                         f"{result.stderr[-300:]}")


# ---------------------------------------------------------------- R5 isolated surrogate
class TestR5Surrogate(_TmpCase):
    def test_escaped_isolated_surrogate_refused_at_import(self):
        # Policy: refused at import (ValueError), so nothing accepted can fail later in the SQLite writer.
        for field in ("session_id", "model", "provider"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    ledger.parse_ledger_row(json.dumps(row(**{field: "session\ud800"})))

    def test_accepted_rows_persist_to_store(self):
        parsed = ledger.parse_ledger_row(json.dumps(row(session_id="sessión-中")))
        store.write_observatory_store(self.tmp / "o.sqlite", {}, [ledger.imported_row_to_session_record(parsed)],
                                      [], [])


# ---------------------------------------------------------------- R6 retained F6: bloat helper overflow
class TestR6BloatOverflow(unittest.TestCase):
    def test_overflow_is_rejected_or_represented_without_crash(self):
        try:
            value = bloat.analyze_session_bloat(dict(model="claude-opus-4-6", turn_count=10,
                                                     cached_read=10 ** 309, cache_write=1000))
        except ValueError:
            return
        except (OverflowError, ZeroDivisionError) as exc:
            self.fail(f"unbounded accepted ledger integer crashes bloat: {type(exc).__name__}: {exc}")
        self.assertIsNotNone(value)


if __name__ == "__main__":
    unittest.main()
