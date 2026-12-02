"""Prewarm pool sync: skip unchanged ranking boards (2026-12-02 memory fix).

_prewarm_pool_codes() used to json.loads every rank_cache payload on each
10-minute sync (~33MB of board JSON). Boards recompute at most every 12h,
so payloads are now only re-parsed when their fetched_at changed.
All DB writes go to a temp file.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._common import app

_TMPDIR = None
_TMP_DB = None

FIELDS = ["daily", "w1", "m1", "m3", "m6", "y1", "ytd"]


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _rows(n, prefix="F", start=0):
    """n synthetic returns rows: code F000000.., every field strictly
    increasing with the row index, so top-30 is rows 5..34 (0-based)."""
    rows = []
    for i in range(start, start + n):
        row = {"code": "%s%06d" % (prefix, i)}
        for j, f in enumerate(FIELDS):
            row[f] = float(i * 10 + j)
        rows.append(row)
    return rows


def _seed(key, payload, fetched_at):
    with app.db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO rank_cache(key, payload, fetched_at)"
            " VALUES(?,?,?)",
            (key, json.dumps(payload, ensure_ascii=False), fetched_at))


class TestPrewarmPoolCodes(unittest.TestCase):
    def setUp(self):
        app._prewarm_pool_cache.clear()
        with app.db() as conn:
            conn.execute("DELETE FROM rank_cache")
            conn.execute("DELETE FROM user_funds")

    def test_top30_per_period(self):
        _seed("returns_all",
              {"rows": _rows(35), "updated_at": "2026-12-02T00:00:00+00:00", "cat": "all"},
              "2026-12-02T00:00:00+00:00")
        codes = app._prewarm_pool_codes()
        # every field increases with i: top-30 = rows 5..34
        for i in range(5, 35):
            self.assertIn("F%06d" % i, codes)
        for i in range(0, 5):
            self.assertNotIn("F%06d" % i, codes)

    def test_unchanged_fetched_at_skips_reparse(self):
        _seed("returns_all",
              {"rows": _rows(35), "updated_at": "2026-12-02T00:00:00+00:00", "cat": "all"},
              "2026-12-02T00:00:00+00:00")
        first = app._prewarm_pool_codes()
        # rewrite payload with completely different codes, same fetched_at
        with app.db() as conn:
            conn.execute(
                "UPDATE rank_cache SET payload=? WHERE key='returns_all'",
                (json.dumps({"rows": _rows(35, prefix="G"),
                             "updated_at": "2026-12-02T00:00:00+00:00",
                             "cat": "all"}, ensure_ascii=False),))
        second = app._prewarm_pool_codes()
        self.assertEqual(first, second)
        self.assertNotIn("G000005", second)

    def test_changed_fetched_at_reparses(self):
        _seed("returns_all",
              {"rows": _rows(35), "updated_at": "2026-12-02T00:00:00+00:00", "cat": "all"},
              "2026-12-02T00:00:00+00:00")
        app._prewarm_pool_codes()
        _seed("returns_all",
              {"rows": _rows(35, prefix="G"), "updated_at": "2026-12-02T12:00:00+00:00", "cat": "all"},
              "2026-12-02T12:00:00+00:00")
        codes = app._prewarm_pool_codes()
        self.assertIn("G000005", codes)
        self.assertNotIn("F000005", codes)

    def test_vol_and_qdii_boards_whole_pool(self):
        _seed("vol3_1m", {"items": [{"code": "V000001"}, {"code": "V000002"}],
                          "updated_at": "2026-12-02T00:00:00+00:00"},
              "2026-12-02T00:00:00+00:00")
        _seed("qdii_us_v3", {"items": [{"code": "Q000001"}],
                              "updated_at": "2026-12-02T00:00:00+00:00"},
              "2026-12-02T00:00:00+00:00")
        codes = app._prewarm_pool_codes()
        self.assertIn("V000001", codes)
        self.assertIn("V000002", codes)
        self.assertIn("Q000001", codes)

    def test_removed_board_pruned(self):
        _seed("returns_all",
              {"rows": _rows(35), "updated_at": "2026-12-02T00:00:00+00:00", "cat": "all"},
              "2026-12-02T00:00:00+00:00")
        app._prewarm_pool_codes()
        self.assertIn("returns_all", app._prewarm_pool_cache)
        with app.db() as conn:
            conn.execute("DELETE FROM rank_cache WHERE key='returns_all'")
        codes = app._prewarm_pool_codes()
        self.assertNotIn("returns_all", app._prewarm_pool_cache)
        self.assertNotIn("F000005", codes)

    def test_corrupt_payload_is_empty_not_fatal(self):
        with app.db() as conn:
            conn.execute(
                "INSERT INTO rank_cache(key, payload, fetched_at)"
                " VALUES('returns_all', 'not-json{', '2026-12-02T00:00:00+00:00')")
        _seed("vol3_1m", {"items": [{"code": "V000001"}],
                          "updated_at": "2026-12-02T00:00:00+00:00"},
              "2026-12-02T00:00:00+00:00")
        codes = app._prewarm_pool_codes()  # must not raise
        self.assertIn("V000001", codes)
        # corrupt board cached as empty: second call still fine, no re-parse
        self.assertEqual(codes, app._prewarm_pool_codes())

    def test_cache_value_is_single_string(self):
        # Anti-pinning invariant (2026-12-02): the cached value must be one
        # comma-joined string per board, not a set of small strings --
        # keeping ~200 small strings alive pinned ~13MB of arenas.
        _seed("returns_all",
              {"rows": _rows(35), "updated_at": "2026-12-02T00:00:00+00:00", "cat": "all"},
              "2026-12-02T00:00:00+00:00")
        app._prewarm_pool_codes()
        fetched_at, joined = app._prewarm_pool_cache["returns_all"]
        self.assertEqual(fetched_at, "2026-12-02T00:00:00+00:00")
        self.assertIsInstance(joined, str)
        self.assertEqual(set(joined.split(",")), {"F%06d" % i for i in range(5, 35)})

    def test_watchlist_codes_always_included(self):
        with app.db() as conn:
            conn.execute(
                "INSERT INTO user_funds(user_id, fund_code, fund_name, created_at)"
                " VALUES(1, 'W000001', 'W', '2026-12-02')")
        self.assertIn("W000001", app._prewarm_pool_codes())


if __name__ == "__main__":
    unittest.main()
