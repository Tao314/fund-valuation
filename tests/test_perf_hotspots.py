"""Python hotspot fixes (2026-12-24 profile): trends prune index +
hourly gate, thread-local DB connection reuse (WAL/NORMAL), bounded
TTL memo for *_cached row readers, in-memory cache caps, admin
count-stats 60s cache. Numeric caliber unchanged."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from tests._common import app

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


class TestTrendsPrune(unittest.TestCase):
    def test_date_index_exists(self):
        with app.db() as conn:
            names = {r[1] for r in conn.execute(
                "PRAGMA index_list(stock_trends_cache)").fetchall()}
        self.assertIn("idx_stock_trends_cache_date", names)

    def test_prune_gate_hourly(self):
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO stock_trends_cache"
                "(secid, date, payload, fetched_at) VALUES(?,?,?,?)",
                ("0.000001", "2020-01-01", "{}", time.time()))
        app._last_trends_prune_at = time.time()
        self.assertIsNone(app._maybe_prune_trends_cache())
        with app.db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM stock_trends_cache "
                "WHERE date='2020-01-01'").fetchone()[0]
        self.assertEqual(n, 1)  # gate held, row untouched
        app._last_trends_prune_at = 0.0
        app._maybe_prune_trends_cache()
        with app.db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM stock_trends_cache "
                "WHERE date='2020-01-01'").fetchone()[0]
        self.assertEqual(n, 0)


class TestDbReuse(unittest.TestCase):
    def test_same_connection_and_pragmas(self):
        with app.db() as c1:
            pass
        with app.db() as c2:
            mode = c2.execute("PRAGMA journal_mode").fetchone()[0]
            sync = c2.execute("PRAGMA synchronous").fetchone()[0]
        self.assertIs(c1, c2)
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(sync, 1)  # NORMAL

    def test_nested_commit_and_rollback(self):
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO upstream_state(key, value) "
                "VALUES('t-nested', '1')")
            with app.db() as inner:
                self.assertIs(conn, inner)
        with app.db() as conn:
            v = conn.execute(
                "SELECT value FROM upstream_state WHERE key='t-nested'"
            ).fetchone()[0]
        self.assertEqual(v, "1")
        with self.assertRaises(RuntimeError):
            with app.db() as conn:
                conn.execute(
                    "UPDATE upstream_state SET value='2' "
                    "WHERE key='t-nested'")
                raise RuntimeError("boom")
        with app.db() as conn:
            v = conn.execute(
                "SELECT value FROM upstream_state WHERE key='t-nested'"
            ).fetchone()[0]
        self.assertEqual(v, "1")  # rolled back, connection still usable


class TestRowMemo(unittest.TestCase):
    def test_ftype_memo_and_invalidate(self):
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fund_type_cache"
                "(fund_code, ftype, fetched_at) VALUES(?,?,?)",
                ("999001", "债券型-长债", time.time()))
        app._memo_invalidate("ftype", "999001")
        self.assertEqual(app._ftype_cached("999001"), "债券型-长债")
        with app.db() as conn:  # direct write bypassing invalidation
            conn.execute(
                "UPDATE fund_type_cache SET ftype='混合型-偏股' "
                "WHERE fund_code='999001'")
        self.assertEqual(app._ftype_cached("999001"), "债券型-长债")
        app._memo_invalidate("ftype", "999001")
        self.assertEqual(app._ftype_cached("999001"), "混合型-偏股")

    def test_memo_cap(self):
        for i in range(app._ROW_MEMO_CAP + 50):
            app._memo_put("cap-test", str(i), i)
        keys = [k for k in app._row_memo if k[1] == "cap-test"]
        self.assertLessEqual(len(keys), app._ROW_MEMO_CAP)


class TestCacheCaps(unittest.TestCase):
    def test_bounded_quotes(self):
        cached = {f"s{i}": i for i in range(6000)}
        merged = app._bounded_quotes(cached, {"fresh": 1})
        self.assertEqual(len(merged), app._QUOTE_CACHE_CAP)
        self.assertIn("fresh", merged)
        self.assertNotIn("s0", merged)

    def test_cache_put_fifo(self):
        cache = {}
        for i in range(300):
            app._cache_put(cache, i, i, 256)
        self.assertEqual(len(cache), 256)
        self.assertNotIn(0, cache)
        self.assertIn(299, cache)

    def test_prune_memory_caches(self):
        old = time.time() - 7200
        app._est_cache[424242] = (old, {})
        app._prune_memory_caches()
        self.assertNotIn(424242, app._est_cache)


class TestAdminStatsCache(unittest.TestCase):
    def test_counts_cached_60s(self):
        app._admin_stats_cache.clear()
        with patch.object(app, "require_admin", lambda s: None):
            first = app.admin_system_status(session="x")
            with app.db() as conn:
                conn.execute(
                    "INSERT INTO users(username, password_hash, created_at) "
                    "VALUES('cache-probe', 'x', '2026-01-01')")
            second = app.admin_system_status(session="x")
            self.assertEqual(first["stats"]["users"],
                             second["stats"]["users"])  # 60s cache
            app._admin_stats_cache["at"] = time.time() - 61
            third = app.admin_system_status(session="x")
            self.assertEqual(third["stats"]["users"],
                             first["stats"]["users"] + 1)
        app._admin_stats_cache.clear()


if __name__ == "__main__":
    unittest.main()
