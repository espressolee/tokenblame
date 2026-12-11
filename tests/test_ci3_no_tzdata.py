"""CI run 48715117377: windows-latest has no IANA tz database (no `tzdata` package) and the project
has zero runtime dependencies, so no module may need one at import time, and a named zone must degrade
to the OS local offset instead of raising."""
from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import importlib.util
import io
import pkgutil
import sys
import unittest
import zoneinfo
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _no_db(key, *a, **k):
    raise zoneinfo.ZoneInfoNotFoundError(f"No time zone found with key {key}")


def _is_tb(n):
    return n == "tokenblame" or n.startswith("tokenblame.")


class _Fresh:
    """Fresh tokenblame imports inside the block; the original module objects come back afterwards."""

    def __enter__(self):
        self.saved = {n: m for n, m in sys.modules.items() if _is_tb(n)}
        for n in self.saved:
            del sys.modules[n]

    def __exit__(self, *exc):
        for n in [n for n in sys.modules if _is_tb(n)]:
            del sys.modules[n]
        sys.modules.update(self.saved)
        return False


class NoTzdataTests(unittest.TestCase):
    def test_every_module_imports_without_a_tz_database(self):
        with mock.patch.object(zoneinfo, "ZoneInfo", _no_db), _Fresh():
            pkg = importlib.import_module("tokenblame")
            names = [m.name for m in pkgutil.iter_modules(pkg.__path__)]
            self.assertTrue(names)
            for name in names:
                importlib.import_module(f"tokenblame.{name}")

    def test_named_zone_falls_back_with_one_note(self):
        with mock.patch.object(zoneinfo, "ZoneInfo", _no_db), _Fresh():
            schema = importlib.import_module("tokenblame.schema")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                a = schema.resolve_local_tz("Asia/Seoul")
                b = schema.resolve_local_tz("America/Los_Angeles")
            self.assertIsInstance(a, dt.tzinfo)
            self.assertIsInstance(b, dt.tzinfo)
            self.assertEqual(err.getvalue().count("tzdata"), 1, err.getvalue())
            self.assertIs(schema.resolve_local_tz("UTC"), dt.timezone.utc)

    def test_invalid_zone_still_raises_when_a_database_exists(self):
        schema = importlib.import_module("tokenblame.schema")
        try:
            zoneinfo.ZoneInfo("Etc/UTC")
        except Exception:
            self.skipTest("this platform has no tz database")
        with self.assertRaises(Exception):
            schema.resolve_local_tz("Not/AZone")

    def test_synthetic_demo_builds_without_a_tz_database(self):
        with mock.patch.object(zoneinfo, "ZoneInfo", _no_db), _Fresh():
            spec = importlib.util.spec_from_file_location("make_demo_nz", ROOT / "docs" / "demo" / "make_demo.py")
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            html = mod.build_demo_html()
            self.assertGreater(len(html), 1000)


if __name__ == "__main__":
    unittest.main()
