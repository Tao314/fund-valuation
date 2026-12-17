"""细主题板块一二期（2026-12-16）：精选主题种子、股票→主题映射三路
拼、基金双主题归属（024481 验证口径）、bk 指数解析/连涨、板块总览
接口与自选、无映射回退粗行业。全部打桩/临时库，不碰上游。"""
import asyncio
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient

from tests._common import app, FakeResp

_TMPDIR = None
_TMP_DB = None

# 024481 财通品质甄选混合C 前十大（2026Q3，方案文档持仓数据）
HOLDINGS_024481 = [
    {"code": "300408", "name": "三环集团", "weight": 7.96},
    {"code": "301377", "name": "鼎泰高科", "weight": 7.59},
    {"code": "688313", "name": "仕佳光子", "weight": 7.20},
    {"code": "688519", "name": "南亚新材", "weight": 7.00},
    {"code": "688498", "name": "源杰科技", "weight": 6.96},
    {"code": "301511", "name": "德福科技", "weight": 6.58},
    {"code": "300570", "name": "太辰光", "weight": 6.04},
    {"code": "301200", "name": "大族数控", "weight": 5.92},
    {"code": "300308", "name": "中际旭创", "weight": 4.94},
    {"code": "300502", "name": "新易盛", "weight": 4.86},
]
# F10 实测首位概念（2026-12-16）：南亚/德福首位 CPO、大族首位先进
# 封装、三环首位 CPO，均靠人工钉选纠回主业；其余首位即主主题。
F10_024481 = {
    "300408": [("cpo", 1), ("passive", 2)],
    "301377": [("pcb", 1), ("robot", 6)],
    "688313": [("cpo", 1), ("semi", 4)],
    "688519": [("cpo", 1), ("pcb", 2)],
    "688498": [("cpo", 1)],
    "301511": [("cpo", 1), ("pcb", 2)],
    "300570": [("cpo", 1)],
    "301200": [("advanced_pkg", 1), ("pcb", 3)],
    "300308": [("cpo", 1)],
    "300502": [("cpo", 1)],
}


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
            " VALUES('admin','x','2026-12-16',1)")
        conn.execute(
            "INSERT INTO sessions(token, user_id, created_at, last_seen_at)"
            " VALUES('t1',1,'2026-12-16',?)", (now,))


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _reset_mapping():
    with app.db() as conn:
        conn.execute("DELETE FROM stock_theme WHERE source <> 'manual'")
        conn.execute("DELETE FROM stock_theme_fetch")
        conn.execute("DELETE FROM fund_theme")
        conn.execute("DELETE FROM user_sector_watch")
        conn.execute("DELETE FROM holdings_cache")
        conn.execute("DELETE FROM user_funds")


def _insert_holdings(fund_code, codes):
    with app.db() as conn:
        conn.execute(
            "INSERT INTO holdings_cache(fund_code, holdings_json,"
            " fetched_at) VALUES(?,?,0)",
            (fund_code, json.dumps(
                [{"code": c, "name": c, "weight": 10.0} for c in codes])))


def _insert_f10(mapping):
    with app.db() as conn:
        for code, themes in mapping.items():
            for tid, rank in themes:
                conn.execute(
                    "INSERT OR REPLACE INTO stock_theme"
                    "(code, theme_id, rank, source, fetched_at)"
                    " VALUES(?,?,?,'ths_f10',0)", (code, tid, rank))


class TestSeedAndSources(unittest.TestCase):
    def test_seed_count_and_verified_codes(self):
        seed = app.SECTOR_THEME_SEED
        self.assertTrue(30 <= len(seed) <= 40, len(seed))
        by_id = {t[0]: t for t in seed}
        self.assertEqual(by_id["pcb"][2], "885959")
        self.assertEqual(by_id["cpo"][2], "886033")
        self.assertEqual(by_id["robot"][2], "885517")
        self.assertEqual(by_id["innovative_drug"][2], "886015")
        # 锂矿/CXO：新浪成分补映射 + 替代指数口径标注
        self.assertEqual(by_id["lithium_mine"][5], "gn_lk")
        self.assertEqual(by_id["lithium_mine"][2], "881267")
        self.assertIn("替代", by_id["lithium_mine"][7])
        self.assertEqual(by_id["cxo"][5], "gn_CXOgn")
        self.assertEqual(by_id["cxo"][2], "885927")
        self.assertIn("替代", by_id["cxo"][7])
        # bk 码不重复
        bks = [t[2] for t in seed]
        self.assertEqual(len(bks), len(set(bks)))

    def test_manual_pins(self):
        self.assertEqual(app.SECTOR_MANUAL_PINS["300408"], "passive")
        self.assertEqual(app.SECTOR_MANUAL_PINS["688519"], "pcb")
        self.assertEqual(app.SECTOR_MANUAL_PINS["301511"], "pcb")
        self.assertEqual(app.SECTOR_MANUAL_PINS["301200"], "pcb")

    def test_source_registration_five_places(self):
        keys = [c[0] for c in app._SOURCE_CATALOG]
        for key in ("ths_bk", "ths_f10_concept", "sina_sector"):
            self.assertIn(key, keys)
            self.assertIn(key, app._UPSTREAM_TIMEOUT_CAPS)
        grouped = [k for _g, ks in app._SOURCE_GROUPS for k in ks]
        for key in ("ths_bk", "ths_f10_concept", "sina_sector"):
            self.assertIn(key, grouped)
        self.assertEqual(app._classify_source(
            "https://d.10jqka.com.cn/v6/line/bk_885959/01/today.js"), "ths_bk")
        self.assertEqual(app._classify_source(
            "https://basic.10jqka.com.cn/300408/concept.html"),
            "ths_f10_concept")
        self.assertEqual(app._classify_source(
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
            "json_v2.php/Market_Center.getHQNodeData?node=gn_lk"),
            "sina_sector")
        ok, _ = app._validate_upstream_payload(
            "https://d.10jqka.com.cn/v6/line/bk_885959/01/today.js",
            FakeResp('quotebridge_v6_line_bk_885959_01_today({"name":"PCB"})',
                     content=b"x"))
        self.assertTrue(ok)
        ok, _ = app._validate_upstream_payload(
            "https://basic.10jqka.com.cn/300408/concept.html",
            FakeResp('<td class="gnName" clid="886033">', content=b"x"))
        self.assertTrue(ok)
        ok, _ = app._validate_upstream_payload(
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
            "json_v2.php/Market_Center.getHQNodeData?node=gn_lk",
            FakeResp('[{"code":"603259"}]', content=b"x"))
        self.assertTrue(ok)
        ok, _ = app._validate_upstream_payload(
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/"
            "json_v2.php/Market_Center.getHQNodeData?node=gn_lk",
            FakeResp("[]", content=b"x"))
        self.assertFalse(ok)

    def test_tables_seeded(self):
        with app.db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM sector_theme WHERE enabled=1"
            ).fetchone()[0]
            self.assertEqual(n, len(app.SECTOR_THEME_SEED))
            for table in ("stock_theme", "fund_theme", "user_sector_watch"):
                conn.execute(f"SELECT * FROM {table} LIMIT 1")


class TestParsers(unittest.TestCase):
    def test_f10_concepts(self):
        html = ('<td class="gnName"  clid="886033">\n共封装光学(CPO)\t</td>'
                '<td class="gnName"  clid="886112">\nMLCC概念\t</td>')
        self.assertEqual(app._parse_ths_f10_concepts(html),
                         [("886033", "共封装光学(CPO)", 1),
                          ("886112", "MLCC概念", 2)])
        self.assertEqual(app._parse_ths_f10_concepts(""), [])

    def test_sina_codes(self):
        self.assertEqual(
            app._parse_sina_sector_codes(
                '[{"code":"603259"},{"code":"bad"},{}]'), ["603259"])
        self.assertEqual(app._parse_sina_sector_codes("not json"), [])

    def test_bk_today_last(self):
        today = app._parse_bk_today(
            'quotebridge_v6_line_bk_885959_01_today({"bk_885959":'
            '{"1":"20261216","7":"1994.388","11":"2049.716",'
            '"name":"PCB概念"}})', "885959")
        self.assertEqual(today["date"], "20261216")
        self.assertAlmostEqual(today["current"], 2049.716)
        self.assertIsNone(app._parse_bk_today("garbage", "885959"))
        rows = app._parse_bk_last(
            'quotebridge_v6_line_bk_885959_01_last({"data":'
            '"20261214,1,2,0.5,100.0,10,20,,,,0;'
            '20261215,1,2,0.5,102.0,10,20,,,,0","name":"PCB概念"})')
        self.assertEqual(rows, [("20261214", 100.0), ("20261215", 102.0)])

    def test_streak(self):
        self.assertEqual(app._bk_streak([100, 101, 102, 103]), 3)
        self.assertEqual(app._bk_streak([100, 99, 98, 99]), 1)
        self.assertEqual(app._bk_streak([100, 101, 100, 99]), -2)
        self.assertEqual(app._bk_streak([100, 101, 101]), 0)
        self.assertEqual(app._bk_streak([100]), 0)
        self.assertEqual(app._bk_streak([]), 0)

    def test_bk_payload_intraday_and_closed(self):
        last = [("20261214", 100.0), ("20261215", 102.0)]
        intraday = app._bk_index_payload(
            {"date": "20261216", "current": 104.04}, last, "20261216")
        self.assertAlmostEqual(intraday["change_pct"], 2.0)
        self.assertEqual(intraday["streak"], 2)
        self.assertTrue(intraday["is_today"])
        closed = app._bk_index_payload(
            {"date": "20261215", "current": 102.0}, last, "20261219")
        self.assertAlmostEqual(closed["change_pct"], 2.0)
        self.assertFalse(closed["is_today"])
        self.assertIsNone(app._bk_index_payload(None, [], "20261216"))


class TestAttribution(unittest.TestCase):
    def setUp(self):
        _reset_mapping()

    def test_024481_dual_cpo_pcb(self):
        _insert_f10(F10_024481)
        with app.db() as conn:
            main = app._stock_main_themes(
                conn, [h["code"] for h in HOLDINGS_024481])
        # 三环钉被动元件不计 CPO；南亚/德福/大族钉 PCB
        self.assertEqual(main["300408"], "passive")
        self.assertEqual(main["688519"], "pcb")
        weights = app._fund_theme_weights(HOLDINGS_024481, main)
        self.assertEqual(weights[0][0], "cpo")
        self.assertAlmostEqual(weights[0][1], 30.0, places=1)
        self.assertEqual(weights[1][0], "pcb")
        self.assertAlmostEqual(weights[1][1], 27.1, places=1)
        display = app._sector_display_themes(weights)
        self.assertEqual([t for t, _ in display], ["cpo", "pcb"])
        self.assertEqual([round(w, 1) for _, w in display], [30.0, 27.1])

    def test_source_priority(self):
        with app.db() as conn:
            rows = [
                ("600001", "bank", 1, "industry"),
                ("600001", "semi", 3, "ths_f10"),
                ("600002", "battery", 1, "ths_f10"),
                ("600002", "lithium_mine", 1, "sina"),
                ("600003", "cpo", 1, "ths_f10"),
                ("600003", "pcb", 5, "ths_f10"),
            ]
            for code, tid, rank, source in rows:
                conn.execute(
                    "INSERT OR REPLACE INTO stock_theme"
                    "(code, theme_id, rank, source, fetched_at)"
                    " VALUES(?,?,?, ?,0)", (code, tid, rank, source))
            main = app._stock_main_themes(conn, ["600001", "600002", "600003"])
        self.assertEqual(main["600001"], "semi")        # F10 > 行业
        self.assertEqual(main["600002"], "lithium_mine")  # 新浪 > F10
        self.assertEqual(main["600003"], "cpo")          # rank 小者胜

    def test_display_thresholds_and_fallback(self):
        # 无映射 -> 空（调用方回退粗行业）
        self.assertEqual(app._sector_display_themes([]), [])
        self.assertEqual(app._fund_theme_weights(HOLDINGS_024481, {}), [])
        # 第一主题 <5% 不贴标签
        self.assertEqual(app._sector_display_themes([("pcb", 4.9)]), [])
        # 第二主题 <5% 只显第一
        self.assertEqual(
            app._sector_display_themes([("pcb", 20.0), ("cpo", 4.9)]),
            [("pcb", 20.0)])
        # 双显不看差距（024481 差距 2.9pp 仍双显）
        self.assertEqual(
            len(app._sector_display_themes([("cpo", 30.0), ("pcb", 27.1)])), 2)

    def test_recompute_fund_theme_and_counts(self):
        _insert_f10(F10_024481)
        with app.db() as conn:
            conn.execute(
                "INSERT INTO holdings_cache(fund_code, holdings_json,"
                " fetched_at) VALUES('024481',?,0)",
                (json.dumps(HOLDINGS_024481),))
            n = app._recompute_fund_themes(conn)
            rows = conn.execute(
                "SELECT theme_id, weight_pct, rank FROM fund_theme"
                " WHERE fund_code='024481' ORDER BY rank").fetchall()
        self.assertEqual(n, 1)
        self.assertEqual([r["theme_id"] for r in rows],
                         ["cpo", "pcb", "passive"])
        self.assertAlmostEqual(rows[0]["weight_pct"], 30.0, places=1)
        self.assertAlmostEqual(rows[1]["weight_pct"], 27.09, places=2)


class TestBackfill(unittest.TestCase):
    def setUp(self):
        _reset_mapping()
        app._sector_sina_synced_at = 0.0

    def test_backfill_once_stubbed(self):
        with app.db() as conn:
            conn.execute(
                "INSERT INTO user_funds(user_id, fund_code, fund_name,"
                " created_at) VALUES(1,'024481','财通品质甄选混合C','x')")
            conn.execute(
                "INSERT INTO holdings_cache(fund_code, holdings_json,"
                " fetched_at) VALUES('024481',?,0)",
                (json.dumps(HOLDINGS_024481),))
            conn.execute(
                "INSERT OR REPLACE INTO stock_industry(code, industry,"
                " fetched_at) VALUES('601398','货币金融服务',0)")

        async def fake_concepts(code):
            return F10_024481.get(code, [])

        async def fake_sina():
            with app.db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO stock_theme"
                    "(code, theme_id, rank, source, fetched_at)"
                    " VALUES('603259','cxo',1,'sina',0)")
            return 1

        with patch.object(app, "_fetch_stock_concepts", fake_concepts), \
                patch.object(app, "_sync_sina_theme_map", fake_sina):
            stats = asyncio.run(app._sector_backfill_once(limit=50))
        self.assertEqual(stats["f10_ok"], 10)
        self.assertEqual(stats["remaining"], 0)
        self.assertEqual(stats["funds"], 1)
        with app.db() as conn:
            main = app._stock_main_themes(conn, ["601398", "603259"])
            top = conn.execute(
                "SELECT theme_id FROM fund_theme WHERE fund_code='024481'"
                " AND rank=1").fetchone()
        self.assertEqual(main["601398"], "bank")   # 行业映射
        self.assertEqual(main["603259"], "cxo")    # 新浪成分
        self.assertEqual(top["theme_id"], "cpo")

    def test_backfill_failure_marked_not_retried(self):
        # 真失败（非限流/瞬时）记 fail，1 天内不重试，移出 remaining
        _insert_holdings("000001", ["600519"])
        calls = []

        async def boom(code):
            calls.append(code)
            raise ValueError("bad payload")

        with patch.object(app, "_fetch_stock_concepts", boom), \
                patch.object(app, "_sync_sina_theme_map",
                             AsyncMock(return_value=0)):
            stats = asyncio.run(app._sector_backfill_once(limit=50))
            stats2 = asyncio.run(app._sector_backfill_once(limit=50))
        self.assertEqual((stats["f10_fail"], stats["f10_retry"],
                          stats["remaining"]), (1, 0, 0))
        self.assertEqual((stats2["f10_fail"], stats2["f10_retry"]), (0, 0))
        self.assertEqual(calls, ["600519"])
        with app.db() as conn:
            status = conn.execute(
                "SELECT status FROM stock_theme_fetch WHERE code='600519'"
            ).fetchone()[0]
        self.assertEqual(status, "fail")

    def test_throttled_marks_retry_not_fail_and_waits_ttl(self):
        # 限流记 retry 不记 fail；retry TTL 内不重抓但计入 remaining；
        # TTL 过后重抓。
        _insert_holdings("000001", ["600519"])
        calls = []

        async def throttled(code):
            calls.append(code)
            raise app._ThrottledFetch("ths f10 concept empty: 600519")

        with patch.object(app, "_fetch_stock_concepts", throttled), \
                patch.object(app, "_sync_sina_theme_map",
                             AsyncMock(return_value=0)):
            stats = asyncio.run(app._sector_backfill_once(limit=50))
            stats2 = asyncio.run(app._sector_backfill_once(limit=50))
            with app.db() as conn:
                row = conn.execute(
                    "SELECT status FROM stock_theme_fetch"
                    " WHERE code='600519'").fetchone()
                conn.execute(
                    "UPDATE stock_theme_fetch SET fetched_at="
                    "fetched_at-? WHERE code='600519'",
                    (app._SECTOR_F10_RETRY_TTL + 10,))
            stats3 = asyncio.run(app._sector_backfill_once(limit=50))
        self.assertEqual((stats["f10_retry"], stats["f10_fail"],
                          stats["remaining"]), (1, 0, 1))
        self.assertEqual(row[0], "retry")
        self.assertEqual((stats2["f10_retry"], stats2["f10_fail"],
                          stats2["remaining"]), (0, 0, 1))  # 等待中
        self.assertEqual(stats3["f10_retry"], 1)             # TTL 后重抓
        self.assertEqual(calls, ["600519", "600519"])

    def test_candidates_exclude_non_stock(self):
        _insert_holdings("000001", ["600519", "510300", "113050",
                                    "159915", "900901", "508001"])
        with app.db() as conn:
            batch, remaining = app._sector_backfill_candidates(conn, 10)
        self.assertEqual(batch, ["600519"])
        self.assertEqual(remaining, 1)

    def test_transient_classification(self):
        req = httpx.Request("GET", "https://basic.10jqka.com.cn/")
        def status_err(code):
            return httpx.HTTPStatusError(
                "x", request=req,
                response=httpx.Response(code, request=req))
        for e in (app._ThrottledFetch("empty"),
                  RuntimeError("upstream suppressed: ths_f10_concept"
                               " circuit open"),
                  status_err(403), status_err(429),
                  status_err(500), status_err(503),
                  httpx.ConnectError("x", request=req),
                  httpx.ReadTimeout("x", request=req)):
            self.assertTrue(app._is_transient_f10_error(e), repr(e))
        for e in (ValueError("bad payload"),
                  RuntimeError("something else"),
                  status_err(404), status_err(400)):
            self.assertFalse(app._is_transient_f10_error(e), repr(e))

    def test_fetch_concepts_breaker_fast_fail_and_empty_throttled(self):
        upstream = AsyncMock()
        with patch.object(app, "_breaker_open", return_value=True), \
                patch.object(app, "upstream_get", upstream):
            with self.assertRaises(app._ThrottledFetch):
                asyncio.run(app._fetch_stock_concepts("600519"))
        upstream.assert_not_called()  # 熔断开时不发请求、不排队空转

        empty = AsyncMock(return_value=FakeResp(
            "<html></html>", content=b"<html></html>"))
        with patch.object(app, "_breaker_open", return_value=False), \
                patch.object(app, "_f10_throttle", AsyncMock()), \
                patch.object(app, "upstream_get", empty):
            with self.assertRaises(app._ThrottledFetch):
                asyncio.run(app._fetch_stock_concepts("600519"))

    def test_ensure_tables_cleanup_stale_fails(self):
        cutoff = app._SECTOR_F10_FAIL_CLEANUP_BEFORE
        rows = [
            ("510300", time.time(), "fail"),   # 非股票 fail：删
            ("113050", cutoff - 100, "fail"),  # 非股票+截止前：删
            ("600519", cutoff - 100, "fail"),  # 截止前限流误记：删
            ("000001", cutoff + 100, "fail"),  # 截止后真 fail：留
            ("300750", cutoff - 100, "ok"),    # ok 不动
            ("002415", cutoff - 100, "retry"),  # retry 不动
            ("159915", time.time(), "ok"),     # 非股票 ok 不在清理范围
        ]
        with app.db() as conn:
            conn.executemany(
                "INSERT INTO stock_theme_fetch(code, fetched_at, status)"
                " VALUES(?,?,?)", rows)
            app._ensure_sector_tables(conn)
            kept = {r[0]: r[1] for r in conn.execute(
                "SELECT code, status FROM stock_theme_fetch")}
        self.assertEqual(kept, {"000001": "fail", "300750": "ok",
                                "002415": "retry", "159915": "ok"})


class TestStockCode(unittest.TestCase):
    def test_stock_prefixes(self):
        for code in ("600519", "601398", "603259", "605123", "688981",
                     "689009", "000001", "001979", "002415", "003816",
                     "300750", "301269", "430047", "830799", "871981",
                     "889001", "920819"):
            self.assertTrue(app._is_a_share_stock_code(code), code)

    def test_non_stock_codes(self):
        for code in ("510300", "562500", "588000", "159915", "161725",
                     "113050", "123456", "200001", "900901", "508001",
                     "180801", "204001", "131810", "399001", "302001",
                     "004001", "602001", "", "60051", "6005199",
                     "abcdef", None, 600519):
            self.assertFalse(app._is_a_share_stock_code(code), repr(code))


class TestOverviewApi(unittest.TestCase):
    def setUp(self):
        _reset_mapping()
        self.client = TestClient(app.app)
        self.client.cookies.set("session", "t1")
        _insert_f10(F10_024481)
        with app.db() as conn:
            conn.execute(
                "INSERT INTO holdings_cache(fund_code, holdings_json,"
                " fetched_at) VALUES('024481',?,0)",
                (json.dumps(HOLDINGS_024481),))
            app._recompute_fund_themes(conn)

    def _fake_bk(self, bk):
        async def fake(code):
            table = {"885959": {"date": "20261216", "change_pct": 1.5,
                                "streak": 3, "is_today": True},
                     "886033": {"date": "20261216", "change_pct": 2.5,
                                "streak": -1, "is_today": True}}
            return table.get(code, {"date": "20261216", "change_pct": 0.1,
                                    "streak": 1, "is_today": True})
        return fake

    def test_overview_shape_sort_and_counts(self):
        with patch.object(app, "_fetch_bk_index", self._fake_bk(None)):
            r = self.client.get("/api/market/sector-overview?sort=change")
            self.assertEqual(r.status_code, 200)
            d = r.json()
            self.assertEqual(d["total"], len(app.SECTOR_THEME_SEED))
            self.assertEqual(d["sort"], "change")
            self.assertIn("本站已收录持仓基金", d["fund_count_note"])
            first = d["items"][0]
            for field in ("theme_id", "name", "kind", "bk_code",
                          "change_pct", "streak", "fund_count", "watched"):
                self.assertIn(field, first)
            cpo = next(x for x in d["items"] if x["theme_id"] == "cpo")
            self.assertEqual(cpo["fund_count"], 1)
            self.assertEqual(cpo["change_pct"], 2.5)
            # 按涨跌幅降序：CPO 在 PCB 前
            ids = [x["theme_id"] for x in d["items"]]
            self.assertLess(ids.index("cpo"), ids.index("pcb"))
            r2 = self.client.get("/api/market/sector-overview?sort=streak")
            ids2 = [x["theme_id"] for x in r2.json()["items"]]
            self.assertLess(ids2.index("pcb"), ids2.index("cpo"))
            r3 = self.client.get("/api/market/sector-overview?sort=bad")
            self.assertEqual(r3.status_code, 400)

    def test_watch_add_remove_and_pin_top(self):
        with patch.object(app, "_fetch_bk_index", self._fake_bk(None)):
            r = self.client.post("/api/market/sector-watch",
                                 json={"theme_id": "pcb"})
            self.assertEqual(r.json(), {"ok": True, "theme_id": "pcb",
                                        "watched": True})
            d = self.client.get(
                "/api/market/sector-overview?sort=change").json()
            self.assertEqual(d["items"][0]["theme_id"], "pcb")  # 自选置顶
            self.assertTrue(d["items"][0]["watched"])
            r = self.client.delete(
                "/api/market/sector-watch?theme_id=pcb")
            self.assertEqual(r.json()["watched"], False)
            d = self.client.get(
                "/api/market/sector-overview?sort=change").json()
            pcb = next(x for x in d["items"] if x["theme_id"] == "pcb")
            self.assertFalse(pcb["watched"])
            r = self.client.post("/api/market/sector-watch",
                                 json={"theme_id": "nope"})
            self.assertEqual(r.status_code, 404)

    def test_auth_required(self):
        anon = TestClient(app.app)
        self.assertEqual(
            anon.get("/api/market/sector-overview").status_code, 401)
        self.assertEqual(
            anon.post("/api/market/sector-watch",
                      json={"theme_id": "pcb"}).status_code, 401)
        self.assertEqual(
            anon.delete("/api/market/sector-watch?theme_id=pcb").status_code,
            401)


class TestCardFallback(unittest.TestCase):
    """无主题映射时卡片 sector 回退粗行业（不空白）：直接验归属层
    display 为空 + 前端旧 sector 形状兼容的后端前提。"""

    def test_no_mapping_display_empty(self):
        _reset_mapping()
        with app.db() as conn:
            main = app._stock_main_themes(
                conn, [h["code"] for h in HOLDINGS_024481])
        # 只有人工钉选四只：PCB 19.5 / 被动 7.96，第一主题 PCB，
        # 映射不齐时不硬凑 CPO
        weights = app._fund_theme_weights(HOLDINGS_024481, main)
        self.assertEqual(weights[0][0], "pcb")
        self.assertAlmostEqual(weights[0][1], 19.5, places=1)
        empty_main = {k: v for k, v in main.items()
                      if k not in app.SECTOR_MANUAL_PINS}
        self.assertEqual(
            app._sector_display_themes(
                app._fund_theme_weights(HOLDINGS_024481, empty_main)), [])


if __name__ == "__main__":
    unittest.main()
