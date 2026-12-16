"""大A晴雨表原生集成（2026-12-12）：接口形状/鉴权、历史迁移幂等、
调度门控、空数据、runner 打桩落库。抓取全部打桩，不真连四平台。
2026-12-11 周五（交易日）、12-12 周六、12-14 周一（交易日）。
"""
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from tests._common import app
from barometer import common, pipeline, runner, store

CN_TZ = timezone(timedelta(hours=8))
_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    now = datetime.now(timezone.utc).isoformat()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at, is_admin)"
            " VALUES('admin','x','2026-11-26',1)")
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at)"
            " VALUES('t1',1,'2026-11-26',?)", (now,))


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _reset():
    with app.db() as conn:
        for t in ("barometer_daily", "barometer_source_cache",
                  "barometer_forum_map", "barometer_meta"):
            conn.execute(f"DELETE FROM {t}")


def _insert(day="2026-12-11", composite=62, **kw):
    row = {
        "date": day, "composite": composite, "baoma": 60, "xiaobai": 63,
        "sanhu": 63,
        "channels": {"eastmoney": 61.5, "sina": 58.0, "ths": None, "tgb": 66.2},
        "coverage": 88.5, "confidence": 82, "sample_posts": 1234,
        "source_count": 290, "method_version": store.METHOD_VERSION,
        "signals": {"optimism": 61.0, "fomo": 55.0, "panic": 8.0,
                    "newcomer": 52.0, "intensity": 57.0, "attention": 59.0},
        "detail": {}, "updated_at": "2026-12-11T16:40:00+08:00",
    }
    row.update(kw)
    with app.db() as conn:
        store.upsert_daily(conn, row)


class TestApiShape(unittest.TestCase):
    def setUp(self):
        _reset()
        self.client = TestClient(app.app)

    def test_requires_login(self):
        self.assertEqual(self.client.get("/api/market/barometer").status_code, 401)

    def test_empty_shape(self):
        r = self.client.get("/api/market/barometer", cookies={"session": "t1"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"latest": None, "history": [], "status": "empty"})

    def test_latest_and_history_shape(self):
        _insert("2026-12-10", 55)
        _insert("2026-12-11", 62)
        r = self.client.get("/api/market/barometer", cookies={"session": "t1"})
        d = r.json()
        self.assertEqual(d["latest"]["date"], "2026-12-11")
        self.assertEqual(d["latest"]["composite"], 62)
        self.assertEqual(d["latest"]["channels"],
                         {"eastmoney": 61.5, "sina": 58.0, "ths": None, "tgb": 66.2})
        self.assertEqual(d["latest"]["sample_posts"], 1234)
        self.assertEqual(d["latest"]["confidence"], 82)
        self.assertEqual(set(d["latest"]["signals"]),
                         {"optimism", "fomo", "panic", "newcomer",
                          "intensity", "attention"})
        self.assertEqual([h["date"] for h in d["history"]],
                         ["2026-12-10", "2026-12-11"])
        self.assertIn(d["status"], ("ok", "pending"))


class TestStatus(unittest.TestCase):
    def setUp(self):
        _reset()

    def _payload(self, now):
        with app.db() as conn:
            return store.api_payload(conn, now)

    def test_pending_when_today_missing_after_1630(self):
        _insert("2026-12-10", 55)
        d = self._payload(datetime(2026, 12, 11, 17, 0, tzinfo=CN_TZ))
        self.assertEqual(d["status"], "pending")
        self.assertEqual(d["latest"]["date"], "2026-12-10")

    def test_ok_before_1630_and_on_weekend(self):
        _insert("2026-12-10", 55)
        d = self._payload(datetime(2026, 12, 11, 10, 0, tzinfo=CN_TZ))
        self.assertEqual(d["status"], "ok")
        _insert("2026-12-11", 62)
        d = self._payload(datetime(2026, 12, 12, 12, 0, tzinfo=CN_TZ))
        self.assertEqual(d["status"], "ok")


class TestSchedulingGate(unittest.TestCase):
    def test_due_gate(self):
        fri = lambda h, m: datetime(2026, 12, 11, h, m, tzinfo=CN_TZ)
        self.assertFalse(app._barometer_due(fri(16, 29), False))
        self.assertTrue(app._barometer_due(fri(16, 30), False))
        self.assertFalse(app._barometer_due(fri(17, 0), True))
        sat = datetime(2026, 12, 12, 17, 0, tzinfo=CN_TZ)
        self.assertFalse(app._barometer_due(sat, False))
        # 表全空（新部署/迁移失败）：不分交易日立即跑，免周末一直准备中
        self.assertTrue(app._barometer_due(sat, False, table_empty=True))
        self.assertTrue(app._barometer_due(fri(9, 0), False, table_empty=True))
        # 表非空维持原门控
        self.assertFalse(app._barometer_due(sat, False, table_empty=False))

    def test_table_empty_probe(self):
        _reset()
        self.assertTrue(app._barometer_table_empty())
        _insert("2026-12-11", 62)
        self.assertFalse(app._barometer_table_empty())

    def test_next_slot_skips_weekend(self):
        fri_evening = datetime(2026, 12, 11, 17, 0, tzinfo=CN_TZ)
        nxt = app._barometer_next_slot(fri_evening)
        self.assertEqual(nxt, datetime(2026, 12, 14, 16, 30, tzinfo=CN_TZ))
        fri_afternoon = datetime(2026, 12, 11, 16, 0, tzinfo=CN_TZ)
        self.assertEqual(app._barometer_next_slot(fri_afternoon),
                         datetime(2026, 12, 11, 16, 30, tzinfo=CN_TZ))


LEGACY_POINTS = [
    {"date": "2026-12-09", "composite": 48, "baoma": 47, "novice": 49,
     "retail": 48, "coverage": 80.0, "confidence": 75, "samplePosts": 900,
     "sourceCount": 280, "methodology": "community_text_four_channel_grassroots_three_trading_day_v3",
     "signals": {"optimism": 49.0, "fomo": 50.0, "panic": 10.0,
                 "newcomer": 51.0, "intensity": 52.0, "attention": 53.0},
     "sectors": []},
    {"date": "2026-12-10", "composite": 55, "baoma": 54, "novice": 56,
     "retail": 55, "coverage": 85.0, "confidence": 80, "samplePosts": 1000,
     "sourceCount": 290, "methodology": "community_text_four_channel_grassroots_three_trading_day_v3",
     "signals": {"optimism": 55.0}, "sectors": []},
    {"date": "not-a-date", "composite": 99},
]


class TestLegacyImport(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_parse_history_json_and_data_js(self):
        self.assertEqual(len(store.parse_legacy_payload(json.dumps(LEGACY_POINTS))), 3)
        wrapped = {"history": LEGACY_POINTS}
        self.assertEqual(len(store.parse_legacy_payload(json.dumps(wrapped))), 3)
        data_js = "window.INDEX_DATA = " + json.dumps(wrapped) + ";\n"
        self.assertEqual(len(store.parse_legacy_payload(data_js)), 3)

    def test_import_idempotent_never_overwrites(self):
        with app.db() as conn:
            self.assertEqual(store.import_history_points(conn, LEGACY_POINTS), 2)
            self.assertEqual(store.import_history_points(conn, LEGACY_POINTS), 0)
            changed = [dict(LEGACY_POINTS[0], composite=99)]
            self.assertEqual(store.import_history_points(conn, changed), 0)
            row = conn.execute(
                "SELECT composite, xiaobai, sanhu, method_version"
                " FROM barometer_daily WHERE date='2026-12-09'").fetchone()
        self.assertEqual(row[0], 48)
        self.assertEqual((row[1], row[2]), (49, 48))  # novice->xiaobai retail->sanhu
        self.assertIn("three_trading_day_v3", row[3])

    def test_maybe_import_only_when_empty_and_failure_ok(self):
        with app.db() as conn:
            self.assertEqual(
                store.maybe_import_legacy(conn, fetch=lambda: None), 0)
            self.assertEqual(
                store.maybe_import_legacy(conn, fetch=lambda: LEGACY_POINTS), 2)
            self.assertEqual(
                store.maybe_import_legacy(conn, fetch=lambda: LEGACY_POINTS), 0)


def _fake_snapshot(composite=62):
    return {
        "marketDate": "2026-12-11",
        "updatedAt": "2026-12-11T16:40:00+08:00",
        "confidence": 82,
        "scores": {"baoma": 60, "novice": 63, "retail": 63,
                   "composite": composite},
        "signals": {"optimism": 61.0, "fomo": 55.0, "panic": 8.0,
                    "newcomer": 52.0, "intensity": 57.0, "attention": 59.0,
                    "breadth": 62.5, "heat": 57.0},
        "channels": {"eastmoney": 61.5, "sina": 58.0, "ths": None, "tgb": 66.2},
        "diagnostics": {"coverage": 88.5, "allSamplePosts": 1234,
                        "sourceCount": 290, "platformCount": 4},
        "historyPoint": {"date": "2026-12-11", "composite": composite,
                         "coverage": 88.5, "confidence": 82,
                         "samplePosts": 1234, "sourceCount": 290,
                         "methodology": store.METHOD_VERSION, "sectors": []},
        "failures": [],
    }


class TestRunnerStubbed(unittest.TestCase):
    def setUp(self):
        _reset()

    def test_run_once_imports_then_writes_and_overwrites_same_day(self):
        now = datetime(2026, 12, 11, 16, 35, tzinfo=CN_TZ)
        res = runner.run_once(
            _TMP_DB, now,
            build_snapshot=lambda **kw: _fake_snapshot(62),
            fetch_legacy=lambda: LEGACY_POINTS)
        self.assertEqual((res["date"], res["composite"], res["imported"]),
                         ("2026-12-11", 62, 2))
        res2 = runner.run_once(
            _TMP_DB, now,
            build_snapshot=lambda **kw: _fake_snapshot(64),
            fetch_legacy=lambda: LEGACY_POINTS)
        self.assertEqual(res2["imported"], 0)  # 表非空不再导入
        with app.db() as conn:
            rows = conn.execute(
                "SELECT date, composite FROM barometer_daily ORDER BY date"
            ).fetchall()
        self.assertEqual([(r[0], r[1]) for r in rows],
                         [("2026-12-09", 48), ("2026-12-10", 55),
                          ("2026-12-11", 64)])  # 同日覆盖幂等

    def test_run_failure_writes_no_daily_row(self):
        def boom(**kw):
            raise RuntimeError("新鲜社区源仅成功 1/308、1 个平台")
        with self.assertRaises(RuntimeError):
            runner.run_once(_TMP_DB, datetime(2026, 12, 11, 16, 35, tzinfo=CN_TZ),
                            build_snapshot=boom, fetch_legacy=lambda: None)
        with app.db() as conn:
            n = conn.execute("SELECT COUNT(*) FROM barometer_daily").fetchone()[0]
        self.assertEqual(n, 0)


class TestFrontendCard(unittest.TestCase):
    def test_card_between_etf_and_volume_and_note(self):
        html = (Path(__file__).resolve().parent.parent
                / "static" / "index.html").read_text(encoding="utf-8")
        self.assertLess(html.index('id="etf-flow-card"'),
                        html.index('id="barometer-card"'))
        self.assertLess(html.index('id="barometer-card"'),
                        html.index('id="mk-cn-latest"'))
        self.assertIn("80/35 为设计预期、未回测验证，背景参考", html)
        self.assertIn("loadEtfFlow(); loadBarometer(); loadSectorOverview(); loadMarketCn();", html)
        self.assertIn('["晴雨表", "barometer"]', html)


class TestBuildSnapshotRegression(unittest.TestCase):
    """build_snapshot 真跑到打分（只打桩 fetch 层，不真连四平台）。
    回归：pipeline 曾写 common.common.NOW，一跑 AttributeError；
    旧测试把 build_snapshot 整个打桩，没测出。"""

    def test_build_snapshot_with_stubbed_fetch(self):
        now = datetime(2026, 12, 11, 16, 35, tzinfo=CN_TZ)  # 周五盘后

        def fake_fetch(spec):
            posts = [
                common.make_post(
                    post_id=f"{spec['key']}-{i}",
                    text="坚定看多马上上涨" if i % 2 else "担心下跌注意风险",
                    published=now - timedelta(hours=2, minutes=i),
                    comments=0, clicks=0, likes=0,
                    source_key=str(spec["key"]),
                    source_code=str(spec.get("code") or ""),
                    source_name=str(spec["name"]),
                    platform=str(spec["platform"]),
                    author_key=f"author-{spec['key']}-{i}",
                )
                for i in range(6)
            ]
            return {
                "key": spec["key"], "code": spec.get("code"),
                "name": spec["name"], "platform": spec["platform"],
                "url": "", "posts": posts,
                "fetchedAt": now.isoformat(), "fresh": True,
                **common.collection_metadata(
                    raw_times=[p["published"] for p in posts],
                    posts=posts, raw_rows=len(posts), page_count=1,
                    cap_hit=False, chronological=True,
                    fresh_fetched_now=True, fetched_at=now,
                    third_day_reached=True),
                "coverageStatus": "ok", "paginationMode": "page",
                "rawRowsEstimated": False,
            }

        with patch.object(pipeline, "fetch_source", fake_fetch):
            snap = pipeline.build_snapshot(now=now)
        self.assertEqual(snap["marketDate"], "2026-12-11")
        self.assertIn("composite", snap["scores"])
        self.assertEqual(snap["diagnostics"]["platformCount"], 4)


if __name__ == "__main__":
    unittest.main()
