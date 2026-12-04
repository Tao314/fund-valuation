"""QDII overseas fallback (TrueNAV 1.2 QDII 适配, 2026-12-01).

968061 摩根太平洋科技人民币对冲: jjcc returns content:"" (verified
live, like 968062/968063; 024481 works), so holdings fall back to the
Tiantian overseas archive JSONP. Tests are offline except for the
fixtures below, which are verbatim live responses for 2026-09-30
(hkfcode 1002075741, two pages of five). All DB writes go to a temp
file; upstream fetchers are mocked.
"""
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from tests._common import REPO_ROOT, app, cn, frozen_time, FakeResp

PAGE0 = 'xxx({"Code":"1","Message":"Ok","Data":[{"_id":"10020757412026-09-30Taiwan Semiconductor Manufacturing","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"中国台湾","ITEMNAME":"Taiwan Semiconductor Manufacturing","PCTNV":5.6},{"_id":"10020757412026-09-30Samsung Electronics","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"韩国","ITEMNAME":"Samsung Electronics","PCTNV":4.2},{"_id":"10020757412026-09-30SK hynix","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"韩国","ITEMNAME":"SK hynix","PCTNV":3.8},{"_id":"10020757412026-09-30Nintendo","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"日本","ITEMNAME":"Nintendo","PCTNV":3.4},{"_id":"10020757412026-09-30Kioxia Holdings","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"日本","ITEMNAME":"Kioxia Holdings","PCTNV":3.0}],"pageindex":0,"pagesize":5,"TotalCount":10,"PageCount":2,"Date":"2026-09-30"})'
PAGE1 = 'xxx({"Code":"1","Message":"Ok","Data":[{"_id":"10020757412026-09-30Tencent Holdings","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"中国内地","ITEMNAME":"Tencent Holdings","PCTNV":2.8},{"_id":"10020757412026-09-30Zhongji Innolight","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"中国内地","ITEMNAME":"Zhongji Innolight","PCTNV":2.6},{"_id":"10020757412026-09-30Shengyi Technology","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"中国内地","ITEMNAME":"Shengyi Technology","PCTNV":2.5},{"_id":"10020757412026-09-30NetEase","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"中国内地","ITEMNAME":"NetEase","PCTNV":2.5},{"_id":"10020757412026-09-30Recruit Holdings","ENDDATE":"2026-09-30","HKFCODE":"1002075741","IREGION":"日本","ITEMNAME":"Recruit Holdings","PCTNV":2.5}],"pageindex":1,"pagesize":5,"TotalCount":10,"PageCount":2,"Date":"2026-09-30"})'
PAGE_EMPTY = 'xxx({"Code":"1","Message":"Ok","Data":[],"pageindex":0,"pagesize":5,"TotalCount":0,"PageCount":0,"Date":"2026-09-30"})'

# Mapped top-10 (code, market, weight) for 2026-09-30.
TOP10 = [
    ("2330", "TW", 5.6), ("005930", "KR", 4.2), ("000660", "KR", 3.8),
    ("7974", "JP", 3.4), ("285A", "JP", 3.0), ("00700", "HK", 2.8),
    ("300308", "A", 2.6), ("600183", "A", 2.5), ("09999", "HK", 2.5),
    ("6098", "JP", 2.5),
]
SYMBOLS = ["178.2330", "177.005930", "177.000660", "176.7974", "176.285A",
           "hk00700", "sz300308", "sh600183", "hk09999", "176.6098"]

_TMPDIR = None
_TMP_DB = None


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(username, password_hash, created_at, is_admin)"
            " VALUES('admin','x','2026-11-26',1)")
        conn.execute(
            "INSERT INTO user_funds(user_id, fund_code, fund_name, sort_order, created_at)"
            " VALUES(1,'968061','摩根太平洋科技人民币对冲',0,'2026-11-26')")


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def _overseas_holdings():
    """Top-10 as fetch_overseas_holdings maps them (code/market/weight)."""
    names = ["Taiwan Semiconductor Manufacturing", "Samsung Electronics",
             "SK hynix", "Nintendo", "Kioxia Holdings", "Tencent Holdings",
             "Zhongji Innolight", "Shengyi Technology", "NetEase",
             "Recruit Holdings"]
    regions = ["中国台湾", "韩国", "韩国", "日本", "日本",
               "中国内地", "中国内地", "中国内地", "中国内地", "日本"]
    out = []
    for (code, market, w), name, region in zip(TOP10, names, regions):
        out.append({"code": code, "name": name, "weight": w,
                    "market": market, "region": region})
    return out


class _Base(unittest.TestCase):
    def setUp(self):
        app._holdings_memo.clear()
        app._market_map_cache.clear()


class TestParseOverseas(_Base):
    def test_real_pages_parse(self):
        p0 = app.parse_overseas_holdings(PAGE0)
        self.assertEqual(p0["report_date"], "2026-09-30")
        self.assertEqual((p0["page_count"], p0["total_count"]), (2, 10))
        self.assertEqual(len(p0["holdings"]), 5)
        self.assertEqual(p0["holdings"][0]["name"],
                         "Taiwan Semiconductor Manufacturing")
        self.assertEqual(p0["holdings"][0]["weight"], 5.6)
        self.assertEqual(p0["holdings"][0]["region"], "中国台湾")
        p1 = app.parse_overseas_holdings(PAGE1)
        self.assertEqual(len(p1["holdings"]), 5)
        self.assertEqual(p1["holdings"][0]["name"], "Tencent Holdings")
        self.assertEqual(p1["holdings"][0]["weight"], 2.8)

    def test_empty_data_is_valid_empty_page(self):
        parsed = app.parse_overseas_holdings(PAGE_EMPTY)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["holdings"], [])

    def test_bad_code_and_malformed_are_none(self):
        self.assertIsNone(app.parse_overseas_holdings(
            'xxx({"Code":"0","Message":"err","Data":[]})'))
        self.assertIsNone(app.parse_overseas_holdings("not jsonp"))
        self.assertIsNone(app.parse_overseas_holdings(""))

    def test_quarter_label(self):
        self.assertEqual(app._overseas_quarter_label("2026-09-30"), "2026年3季度")
        self.assertEqual(app._overseas_quarter_label("2026-06-30"), "2026年2季度")
        self.assertIsNone(app._overseas_quarter_label("garbage"))

    def test_quarter_ends(self):
        self.assertEqual(
            app._overseas_quarter_ends(date(2026, 12, 1)),
            ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31"])
        self.assertEqual(
            app._overseas_quarter_ends(date(2026, 9, 30)),
            ["2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30"])
        self.assertEqual(
            app._overseas_quarter_ends(date(2026, 4, 15)),
            ["2026-03-31", "2025-12-31", "2025-09-30", "2025-06-30"])


class TestNameMatch(_Base):
    def test_samsung_preferred_never_matches_common(self):
        # Live 2026-12-01: suggest lists the 005935 preferred share
        # first for "Samsung Electronics"; a bare prefix match took it.
        self.assertFalse(app._name_match(
            "Samsung Electronics", "Samsung Electronics Preferred"))
        self.assertFalse(app._name_match("三星电子", "三星电子优先股"))
        self.assertFalse(app._name_match("三星电子优先股", "三星电子"))

    def test_exact_matches_accepted(self):
        self.assertTrue(app._name_match("Samsung Electronics", "Samsung Electronics"))
        self.assertTrue(app._name_match("三星电子", "三星电子"))
        self.assertTrue(app._name_match("台积电", "台积电"))
        self.assertTrue(app._name_exact("SK hynix", "SK Hynix"))
        self.assertTrue(app._name_match("SK hynix", "SK Hynix"))

    def test_plain_prefix_still_matches(self):
        self.assertTrue(app._name_match("台积电股份", "台积电"))


class TestSuggestTwoPass(unittest.IsolatedAsyncioTestCase):
    async def test_preferred_listed_first_still_resolves_common(self):
        rows = [
            {"QuoteID": "177.005935", "SecurityTypeName": "韩股",
             "Name": "Samsung Electronics Preferred"},
            {"QuoteID": "177.005930", "SecurityTypeName": "韩股",
             "Name": "Samsung Electronics"},
        ]

        async def fake_upstream(url, referer=None, timeout=10, headers=None):
            return FakeResp(text=json.dumps(
                {"QuotationCodeTable": {"Data": rows}}, ensure_ascii=False))

        with patch.object(app, "upstream_get", fake_upstream):
            secid = await app._suggest_stock_secid(
                "005930", "Samsung Electronics", ["韩股"])
        self.assertEqual(secid, "177.005930")


class TestOverseasMapping(_Base):
    def test_seed_rows_present(self):
        with app.db() as conn:
            n = conn.execute(
                "SELECT COUNT(*) FROM overseas_stock_map").fetchone()[0]
            hkf = conn.execute(
                "SELECT hkfcode FROM overseas_fund_map WHERE fund_code='968061'"
            ).fetchone()[0]
        self.assertEqual(n, 10)
        self.assertEqual(hkf, "1002075741")

    def test_top10_maps_to_known_codes(self):
        names = ["Taiwan Semiconductor Manufacturing", "Samsung Electronics",
                 "SK hynix", "Nintendo", "Kioxia Holdings", "Tencent Holdings",
                 "Zhongji Innolight", "Shengyi Technology", "NetEase",
                 "Recruit Holdings"]
        regions = ["中国台湾", "韩国", "韩国", "日本", "日本",
                   "中国内地", "中国内地", "中国内地", "中国内地", "日本"]
        weights = [w for _, _, w in TOP10]
        for name, region, w, (code, market, _) in zip(
                names, regions, weights, TOP10):
            mapped = app._overseas_map_holding(
                {"name": name, "weight": w, "region": region})
            self.assertEqual((mapped["code"], mapped["market"]), (code, market))

    def test_unmapped_keeps_region_market_only(self):
        # JP/KR/TW region is enough for a market (no code invented);
        # 中国内地 names a company, not a listing — no market guessed.
        m = app._overseas_map_holding(
            {"name": "Murata Manufacturing", "weight": 2.0, "region": "日本"})
        self.assertEqual((m["code"], m["market"]), ("", "JP"))
        m = app._overseas_map_holding(
            {"name": "Some Unknown Co", "weight": 2.0, "region": "中国内地"})
        self.assertEqual((m["code"], m["market"]), ("", None))

    def test_hkfcode_lookup(self):
        self.assertEqual(app._overseas_hkfcode("968061"), "1002075741")
        self.assertEqual(app._overseas_hkfcode("968062"), "1002075741")
        self.assertIsNone(app._overseas_hkfcode("024481"))


class TestQuoteSymbols(unittest.IsolatedAsyncioTestCase):
    async def test_top10_symbols_cover_five_markets(self):
        # JP/KR/TW via Eastmoney secid, HK/A via Sina — no network.
        for h, sym in zip(_overseas_holdings(), SYMBOLS):
            self.assertEqual(await app.holding_quote_symbol(h, None), sym)

    async def test_unmapped_has_no_symbol(self):
        h = {"code": "", "name": "Murata Manufacturing", "weight": 2.0,
             "market": "JP", "region": "日本"}
        self.assertIsNone(await app.holding_quote_symbol(h, None))

    async def test_legacy_holding_without_market_unchanged(self):
        self.assertEqual(
            await app.holding_quote_symbol({"code": "600519"}, None), "sh600519")
        self.assertEqual(
            await app.holding_quote_symbol({"code": "00700"}, None), "hk00700")


class _FakeOverseasUpstream:
    """jjcc empty + overseas pages; counts calls per source."""

    def __init__(self, overseas_mode="ok"):
        self.calls = {"jjcc": 0, "overseas": 0}
        self.mode = overseas_mode

    async def __call__(self, url, referer=None, timeout=10, headers=None):
        if "FundArchivesDatas" in url:
            self.calls["jjcc"] += 1
            return FakeResp(text='var apidata={ content:"" }')
        if "overseas.1234567.com.cn" in url:
            self.calls["overseas"] += 1
            if self.mode == "http429":
                req = httpx.Request("GET", url)
                raise httpx.HTTPStatusError(
                    "429 Too Many Requests", request=req,
                    response=httpx.Response(429, request=req))
            if "pageindex=0" in url:
                return FakeResp(text=PAGE0)
            if "pageindex=1" in url:
                return FakeResp(text=PAGE1)
            return FakeResp(text=PAGE_EMPTY)
        raise AssertionError(f"unexpected upstream {url}")


class TestFetchHoldingsOverseas(_Base, unittest.IsolatedAsyncioTestCase):
    def _freeze(self):
        return frozen_time(cn(2026, 12, 1, 15, 0))

    async def test_chain_jjcc_empty_then_overseas(self):
        fake = _FakeOverseasUpstream()
        with self._freeze(), \
                patch.object(app, "upstream_get", fake), \
                patch.object(app, "FUYAO_ENABLED", False):
            out = await app.fetch_holdings("968061")
        self.assertEqual(out["source"], "overseas")
        self.assertFalse(out["stale"])
        self.assertEqual(out["report_date"], "2026-09-30")
        self.assertEqual(out["report_label"], "2026年3季度")
        self.assertEqual(
            [(h["code"], h["market"], h["weight"]) for h in out["holdings"]],
            TOP10)
        self.assertEqual((fake.calls["jjcc"], fake.calls["overseas"]), (1, 2))
        with app.db() as conn:
            row = conn.execute(
                "SELECT source, report_date FROM holdings_cache"
                " WHERE fund_code='968061'").fetchone()
        self.assertEqual((row["source"], row["report_date"]),
                         ("overseas", "2026-09-30"))
        # Second call serves the DB cache: no more upstream at all
        # (memory memo cleared first so the DB branch is really taken).
        app._holdings_memo.clear()
        with self._freeze(), \
                patch.object(app, "upstream_get", fake), \
                patch.object(app, "FUYAO_ENABLED", False):
            out2 = await app.fetch_holdings("968061")
        self.assertEqual(out2["source"], "overseas")
        self.assertEqual((fake.calls["jjcc"], fake.calls["overseas"]), (1, 2))

    async def test_overseas_429_keeps_stale_cache_and_checks_once_a_day(self):
        code = "968062"
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO holdings_cache"
                "(fund_code, holdings_json, report_label, report_date, source, fetched_at)"
                " VALUES(?,?,?,?,?,?)",
                (code, json.dumps(
                    [{"code": "600519", "name": "贵州茅台", "weight": 9.5}]),
                 "2026年3季度", "2026-09-30", "jjcc",
                 0.0))  # expired long ago
        fake = _FakeOverseasUpstream(overseas_mode="http429")
        with self._freeze(), \
                patch.object(app, "upstream_get", fake), \
                patch.object(app, "FUYAO_ENABLED", False):
            out = await app.fetch_holdings(code)
        self.assertTrue(out["stale"])
        self.assertEqual(len(out["holdings"]), 1)  # cached row kept
        self.assertEqual(out["holdings"][0]["code"], "600519")
        self.assertEqual((fake.calls["jjcc"], fake.calls["overseas"]), (1, 1))
        with app.db() as conn:
            row = conn.execute(
                "SELECT holdings_json, report_date, source FROM holdings_cache"
                " WHERE fund_code=?", (code,)).fetchone()
        self.assertEqual((row["report_date"], row["source"]),
                         ("2026-09-30", "jjcc"))
        # Second call today: jjcc retried (pre-existing behaviour), but
        # the overseas archive is NOT hit again (daily check).
        with self._freeze(), \
                patch.object(app, "upstream_get", fake), \
                patch.object(app, "FUYAO_ENABLED", False):
            out2 = await app.fetch_holdings(code)
        self.assertTrue(out2["stale"])
        self.assertEqual((fake.calls["jjcc"], fake.calls["overseas"]), (2, 1))

    async def test_not_pilot_never_calls_overseas(self):
        fake = _FakeOverseasUpstream()
        with self._freeze(), \
                patch.object(app, "upstream_get", fake), \
                patch.object(app, "FUYAO_ENABLED", False):
            out = await app.fetch_holdings("024481")
        self.assertEqual(out["holdings"], [])
        self.assertTrue(out["stale"])
        self.assertEqual(fake.calls["overseas"], 0)

    def test_older_overseas_never_replaces_cache(self):
        code = "968063"
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO holdings_cache"
                "(fund_code, holdings_json, report_label, report_date, source, fetched_at)"
                " VALUES(?,?,?,?,?,?)",
                (code, json.dumps(
                    [{"code": "2330", "name": "TSMC", "weight": 5.6}]),
                 "2026年3季度", "2026-09-30", "overseas", 0.0))
            old = conn.execute(
                "SELECT * FROM holdings_cache WHERE fund_code=?",
                (code,)).fetchone()
        older = {"holdings": [{"code": "2330", "name": "TSMC", "weight": 5.4}],
                 "report_label": "2026年2季度", "report_date": "2026-06-30"}
        self.assertFalse(app._cache_holdings(code, older, "overseas", old))
        with app.db() as conn:
            row = conn.execute(
                "SELECT report_date FROM holdings_cache WHERE fund_code=?",
                (code,)).fetchone()
        self.assertEqual(row["report_date"], "2026-09-30")
        newer = {"holdings": [{"code": "2330", "name": "TSMC", "weight": 5.7}],
                 "report_label": "2026年4季度", "report_date": "2026-12-31"}
        self.assertTrue(app._cache_holdings(code, newer, "overseas", old))
        with app.db() as conn:
            row = conn.execute(
                "SELECT report_date FROM holdings_cache WHERE fund_code=?",
                (code,)).fetchone()
        self.assertEqual(row["report_date"], "2026-12-31")


class TestQualityGate(_Base):
    def test_full_quotes_ok(self):
        self.assertEqual(
            app._overseas_estimate_ok(32.9, 32.9, "2026-09-30", date(2026, 12, 1)),
            (True, None))

    def test_thin_quotes_degrade(self):
        ok, reason = app._overseas_estimate_ok(32.9, 5.6, "2026-09-30", date(2026, 12, 1))
        self.assertFalse(ok)
        self.assertEqual(reason, "行情不足，仅显示官方净值")

    def test_half_quotes_is_the_boundary(self):
        self.assertEqual(
            app._overseas_estimate_ok(32.9, 16.45, "2026-09-30", date(2026, 12, 1)),
            (True, None))

    def test_stale_report_degrades(self):
        ok, reason = app._overseas_estimate_ok(32.9, 32.9, "2025-01-01", date(2026, 12, 1))
        self.assertFalse(ok)
        self.assertEqual(reason, "持仓报告过旧，仅显示官方净值")

    def test_no_coverage_degrades(self):
        ok, reason = app._overseas_estimate_ok(0.0, 0.0, "2026-09-30", date(2026, 12, 1))
        self.assertFalse(ok)


class TestComputeEstimatesGate(unittest.IsolatedAsyncioTestCase):
    NAV = {"nav_date": "2026-11-30", "dwjz": 18.0, "jzzzl": 0.5,
           "prev_nav_date": "2026-11-27", "prev_dwjz": 17.9,
           "prev_jzzzl": 0.4, "stale": False}

    def setUp(self):
        app._holdings_memo.clear()
        app._market_map_cache.clear()

    def _mock(self, quotes):
        saved = {}
        for name in ("fetch_nav", "fetch_holdings", "fetch_stock_market_map",
                     "fetch_stock_position", "fetch_quotes", "fetch_fund_type",
                     "fetch_industry", "_beta_row", "_ensure_beta"):
            saved[name] = getattr(app, name)

        async def fake_nav(code, *a):
            return dict(self.NAV)

        async def fake_holdings(code):
            return {"holdings": _overseas_holdings(),
                    "report_label": "2026年3季度",
                    "report_date": "2026-09-30",
                    "source": "overseas", "stale": False}

        async def fake_mmap(code):
            return {}

        async def fake_position(code):
            return None

        async def fake_quotes(symbols):
            return dict(quotes)

        async def fake_ftype(code):
            return "香港互认基金"

        async def fake_industry(code):
            return None

        app.fetch_nav = fake_nav
        app.fetch_holdings = fake_holdings
        app.fetch_stock_market_map = fake_mmap
        app.fetch_stock_position = fake_position
        app.fetch_quotes = fake_quotes
        app.fetch_fund_type = fake_ftype
        app.fetch_industry = fake_industry
        app._beta_row = lambda code: None
        app._ensure_beta = lambda code: None
        return saved

    def _unmock(self, saved):
        for name, fn in saved.items():
            setattr(app, name, fn)

    async def test_full_quotes_publish_estimate(self):
        quotes = {s: {"name": s, "prev_close": 10.0, "current": 10.1,
                      "change_pct": 1.0, "quote_time": "2026-12-01 15:00"}
                  for s in SYMBOLS}
        saved = self._mock(quotes)
        try:
            with frozen_time(cn(2026, 12, 1, 15, 0)):
                out = await app._compute_estimates(1)
        finally:
            self._unmock(saved)
        self.assertEqual(len(out["funds"]), 1)
        f = out["funds"][0]
        # (5.6+4.2+3.8+3.4+3.0+2.8+2.6+2.5+2.5+2.5) * 1.0 / 100 = 0.329.
        self.assertAlmostEqual(f["est_change_pct"], 0.33)
        self.assertAlmostEqual(f["est_nav"], 18.0592, places=4)
        self.assertEqual(f["holdings_source"], "overseas")
        self.assertIsNone(f["degraded_reason"])
        self.assertAlmostEqual(f["coverage_pct"], 32.9)

    async def test_thin_quotes_degrade_to_nav_only(self):
        quotes = {"178.2330": {"name": "TSMC", "prev_close": 10.0,
                               "current": 10.1, "change_pct": 1.0,
                               "quote_time": "2026-12-01 15:00"}}
        saved = self._mock(quotes)
        try:
            with frozen_time(cn(2026, 12, 1, 15, 0)):
                out = await app._compute_estimates(1)
        finally:
            self._unmock(saved)
        f = out["funds"][0]
        self.assertIsNone(f["est_change_pct"])
        self.assertIsNone(f["est_nav"])
        self.assertEqual(f["dwjz"], 18.0)  # official NAV still shown
        self.assertEqual(f["degraded_reason"], "行情不足，仅显示官方净值")
        self.assertEqual(f["holdings_source"], "overseas")


class TestBetaStillSkippedForMrf(unittest.IsolatedAsyncioTestCase):
    async def test_mrf_beta_row_stays_n0(self):
        self.assertIsNone(await app.compute_fund_beta("968061"))
        with app.db() as conn:
            row = conn.execute(
                "SELECT n FROM fund_beta WHERE fund_code='968061'").fetchone()
        self.assertEqual(row["n"], 0)


# TWSE/TPEx fixtures: verbatim-shaped live rows (2026-12-01 file;
# Date is ROC 1151201). Tests that need "today" use 1151202 rows.
TWSE_ROWS = [
    {"Date": "1151202", "Code": "2330", "Name": "台積電",
     "TradeVolume": "40249937", "TradeValue": "92405821913",
     "OpeningPrice": "2270.00", "HighestPrice": "2335.00",
     "LowestPrice": "2270.00", "ClosingPrice": "2300.00",
     "Change": "20.00", "Transaction": "104751"},
    {"Date": "1151202", "Code": "2454", "Name": "聯發科",
     "TradeVolume": "1234567", "TradeValue": "1234567890",
     "OpeningPrice": "1500.00", "HighestPrice": "1520.00",
     "LowestPrice": "1490.00", "ClosingPrice": "1510.00",
     "Change": "-5.00", "Transaction": "12345"},
]
TPEX_ROWS = [
    {"Date": "1151202", "SecuritiesCompanyCode": "6488",
     "CompanyName": "環球晶", "Open": "1140.00", "High": "1150.00",
     "Low": "1130.00", "Close": "1130.00", "Change": "-10.00",
     "TradingShares": "54321", "TransactionAmount": "61234567",
     "TransactionNumber": "987"},
]


class TestTwRocDate(_Base):
    def test_roc_to_iso(self):
        self.assertEqual(app._tw_roc_to_iso("1151201"), "2026-12-01")
        self.assertEqual(app._tw_roc_to_iso("11509"), "2026-09")
        self.assertIsNone(app._tw_roc_to_iso("2026-12-01"))
        self.assertIsNone(app._tw_roc_to_iso(""))
        self.assertIsNone(app._tw_roc_to_iso(None))


class TestFetchTwseQuotes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app._twse_snapshot_cache.clear()

    def _fake(self, twse_rows=TWSE_ROWS, tpex_rows=TPEX_ROWS, calls=None):
        async def fake_upstream(url, referer=None, timeout=10, headers=None):
            if calls is not None:
                calls.append(url)
            if "openapi.twse.com.tw" in url:
                return FakeResp(text=json.dumps(twse_rows, ensure_ascii=False))
            if "www.tpex.org.tw/openapi" in url:
                return FakeResp(text=json.dumps(tpex_rows, ensure_ascii=False))
            raise AssertionError(f"unexpected upstream {url}")
        return fake_upstream

    async def test_today_row_returns_quote(self):
        with patch.object(app, "upstream_get", self._fake()):
            out = await app._fetch_twse_quotes(
                ["178.2330"], today=date(2026, 12, 2))
        q = out["178.2330"]
        self.assertEqual(q["name"], "台積電")
        self.assertAlmostEqual(q["prev_close"], 2280.0)
        self.assertAlmostEqual(q["current"], 2300.0)
        self.assertAlmostEqual(q["change_pct"], 20.0 / 2280.0 * 100)
        self.assertTrue(q["quote_time"])

    async def test_flat_day_returns_zero_change_row(self):
        rows = [dict(TWSE_ROWS[0], Change="0.0000", ClosingPrice="2280.00")]
        with patch.object(app, "upstream_get", self._fake(twse_rows=rows)):
            out = await app._fetch_twse_quotes(
                ["178.2330"], today=date(2026, 12, 2))
        q = out["178.2330"]
        self.assertEqual(q["change_pct"], 0.0)
        self.assertEqual(q["prev_close"], 2280.0)
        self.assertEqual(q["current"], 2280.0)

    async def test_stale_date_is_no_quote(self):
        rows = [dict(r, Date="1151201") for r in TWSE_ROWS]
        with patch.object(app, "upstream_get", self._fake(twse_rows=rows)):
            out = await app._fetch_twse_quotes(
                ["178.2330"], today=date(2026, 12, 2))
        self.assertEqual(out, {})

    async def test_missing_code_is_no_quote(self):
        calls = []
        with patch.object(app, "upstream_get", self._fake(calls=calls)):
            out = await app._fetch_twse_quotes(
                ["178.9999"], today=date(2026, 12, 2))
        self.assertEqual(out, {})
        self.assertEqual(len(calls), 2)  # TWSE then TPEx, both miss

    async def test_tpex_fallback(self):
        twse_rows = [r for r in TWSE_ROWS if r["Code"] != "2330"]
        with patch.object(app, "upstream_get", self._fake(twse_rows=twse_rows)):
            out = await app._fetch_twse_quotes(
                ["178.6488"], today=date(2026, 12, 2))
        q = out["178.6488"]
        self.assertEqual(q["name"], "環球晶")
        self.assertAlmostEqual(q["prev_close"], 1140.0)
        self.assertAlmostEqual(q["current"], 1130.0)
        self.assertAlmostEqual(q["change_pct"], -10.0 / 1140.0 * 100)

    async def test_bad_payload_is_no_quote_no_raise(self):
        async def bad_upstream(url, referer=None, timeout=10, headers=None):
            return FakeResp(text="not json")
        with patch.object(app, "upstream_get", bad_upstream):
            out = await app._fetch_twse_quotes(
                ["178.2330"], today=date(2026, 12, 2))
        self.assertEqual(out, {})

        async def failing_upstream(url, referer=None, timeout=10, headers=None):
            raise httpx.ConnectError("boom", request=httpx.Request("GET", url))
        with patch.object(app, "upstream_get", failing_upstream):
            out = await app._fetch_twse_quotes(
                ["178.2330"], today=date(2026, 12, 2))
        self.assertEqual(out, {})

    async def test_snapshot_cached_within_ttl(self):
        calls = []
        with patch.object(app, "upstream_get", self._fake(calls=calls)):
            await app._fetch_twse_quotes(["178.2330"], today=date(2026, 12, 2))
            await app._fetch_twse_quotes(["178.2454"], today=date(2026, 12, 2))
        self.assertEqual(len(calls), 1)  # second call reuses the snapshot


class TestTwseRoutingInRefresh(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app._twse_snapshot_cache.clear()
        app._quote_cache.update(at=0.0, quotes={})

    def tearDown(self):
        app._twse_snapshot_cache.clear()
        app._quote_cache.update(at=0.0, quotes={})

    async def test_tw_goes_to_twse_jp_kr_stay_on_ulist(self):
        async def fake_upstream(url, referer=None, timeout=10, headers=None):
            if "openapi.twse.com.tw" in url:
                return FakeResp(text=json.dumps(TWSE_ROWS, ensure_ascii=False))
            if "ulist.np/get" in url:
                return FakeResp(text=json.dumps({
                    "data": {"diff": [
                        {"f12": "7974", "f14": "任天堂", "f2": 8000.0,
                         "f3": 1.5, "f18": 7880.0}]}}))
            raise AssertionError(f"unexpected upstream {url}")

        with patch.object(app, "upstream_get", fake_upstream), \
                frozen_time(cn(2026, 12, 2, 15, 0)):
            out = await app._refresh_quotes(["178.2330", "176.7974"])
        self.assertAlmostEqual(out["178.2330"]["change_pct"], 20.0 / 2280.0 * 100)
        self.assertAlmostEqual(out["176.7974"]["change_pct"], 1.5)
        self.assertEqual(out["176.7974"]["current"], 8000.0)




# Yahoo chart fixtures: live-verified 2026-12-02 mid-session
# (regularMarketTime 11:28 JST / 11:23 KST, chartPreviousClose set,
# previousClose absent — Yahoo daily meta carries chartPreviousClose).
YAHOO_JPKR = {
    "176.7974": ("7974.T", 8612.0, 8719.0),
    "177.005930": ("005930.KS", 197900.0, 193200.0),
    "177.000660": ("000660.KS", 1302000.0, 1260000.0),
    "176.285A": ("285A.T", 10200.0, 9480.0),
    "176.6098": ("6098.T", 17745.0, 17235.0),
}
_YAHOO_RMT = int(datetime(2026, 12, 2, 2, 28, tzinfo=timezone.utc).timestamp())  # 11:28 JST
_YAHOO_RMT_STALE = int(datetime(2026, 12, 1, 2, 28, tzinfo=timezone.utc).timestamp())


def _yahoo_chart_payload(ysym, price, prev, rmt=_YAHOO_RMT,
                         prev_key="chartPreviousClose"):
    meta = {"symbol": ysym, "regularMarketPrice": price,
            "regularMarketTime": rmt, "shortName": ysym}
    if prev_key:
        meta[prev_key] = prev
    return {"chart": {"result": [{"meta": meta}], "error": None}}


def _yahoo_jpkr_payloads(rmt=_YAHOO_RMT):
    return {ysym: _yahoo_chart_payload(ysym, price, prev, rmt=rmt)
            for ysym, price, prev in YAHOO_JPKR.values()}


def _sina_top10_lines():
    # hk: 0 EN, 1 CN, 2 open, 3 prev, 4 high, 5 low, 6 cur, 7 chg,
    # 8 chg%, 17 date, 18 time. A: 0 name, 1 open, 2 prev, 3 cur,
    # 30 date, 31 time.
    def hk(sym, name, prev, cur):
        f = [""] * 19
        f[0], f[1], f[3], f[6] = sym, name, str(prev), str(cur)
        f[17], f[18] = "2026-12-02", "15:00"
        return 'var hq_str_' + sym + '="' + ",".join(f) + '";'

    def a(sym, name, prev, cur):
        f = [""] * 32
        f[0], f[2], f[3] = name, str(prev), str(cur)
        f[30], f[31] = "2026-12-02", "15:00"
        return 'var hq_str_' + sym + '="' + ",".join(f) + '";'

    return "\n".join([
        hk("hk00700", "Tencent", 490.0, 505.0),
        hk("hk09999", "NetEase", 200.0, 204.0),
        a("sz300308", "Zhongji", 98.0, 101.0),
        a("sh600183", "Shengyi", 20.0, 20.5),
    ])


class TestYahooEmSymbol(_Base):
    def test_jp_kr_map(self):
        self.assertEqual(app._yahoo_em_symbol("176.7974"), "7974.T")
        self.assertEqual(app._yahoo_em_symbol("176.285A"), "285A.T")
        self.assertEqual(app._yahoo_em_symbol("176.6098"), "6098.T")
        self.assertEqual(app._yahoo_em_symbol("177.005930"), "005930.KS")
        self.assertEqual(app._yahoo_em_symbol("177.000660"), "000660.KS")

    def test_tw_and_others_are_none(self):
        self.assertIsNone(app._yahoo_em_symbol("178.2330"))  # TW stays TWSE
        self.assertIsNone(app._yahoo_em_symbol("116.00700"))
        self.assertIsNone(app._yahoo_em_symbol("1.600519"))
        self.assertIsNone(app._yahoo_em_symbol(""))


class TestFetchYahooEmQuotes(unittest.IsolatedAsyncioTestCase):
    def _fake(self, payloads=None, fail_hosts=(), calls=None):
        payloads = payloads or {}

        async def fake_upstream(url, referer=None, timeout=10, headers=None):
            if calls is not None:
                calls.append(url)
            host = url.split("://", 1)[1].split(".", 1)[0]
            if host in fail_hosts:
                raise httpx.ConnectError("boom", request=httpx.Request("GET", url))
            ysym = url.split("/chart/")[1].split("?")[0]
            self.assertIn("range=1d&interval=1d", url)
            payload = payloads.get(ysym)
            if payload is None:
                payload = {"chart": {"result": None, "error": {"code": "Not Found"}}}
            return FakeResp(text=json.dumps(payload))
        return fake_upstream

    async def test_today_quotes(self):
        with patch.object(app, "upstream_get",
                          self._fake(_yahoo_jpkr_payloads())):
            out = await app._fetch_yahoo_em_quotes(
                list(YAHOO_JPKR), today=date(2026, 12, 2))
        self.assertEqual(set(out), set(YAHOO_JPKR))
        for secid, (ysym, price, prev) in YAHOO_JPKR.items():
            q = out[secid]
            self.assertAlmostEqual(q["current"], price)
            self.assertAlmostEqual(q["prev_close"], prev)
            self.assertAlmostEqual(q["change_pct"], (price - prev) / prev * 100)
            self.assertEqual(q["name"], ysym)

    async def test_previous_close_fallback(self):
        payloads = {"7974.T": _yahoo_chart_payload(
            "7974.T", 8612.0, 8719.0, prev_key="previousClose")}
        with patch.object(app, "upstream_get", self._fake(payloads)):
            out = await app._fetch_yahoo_em_quotes(
                ["176.7974"], today=date(2026, 12, 2))
        self.assertAlmostEqual(out["176.7974"]["prev_close"], 8719.0)

    async def test_stale_date_is_no_quote(self):
        with patch.object(app, "upstream_get",
                          self._fake(_yahoo_jpkr_payloads(_YAHOO_RMT_STALE))):
            out = await app._fetch_yahoo_em_quotes(
                list(YAHOO_JPKR), today=date(2026, 12, 2))
        self.assertEqual(out, {})

    async def test_bad_payload_is_no_quote_no_raise(self):
        with patch.object(app, "upstream_get", self._fake({})):
            out = await app._fetch_yahoo_em_quotes(
                list(YAHOO_JPKR), today=date(2026, 12, 2))
        self.assertEqual(out, {})

        async def bad_upstream(url, referer=None, timeout=10, headers=None):
            return FakeResp(text="not json")
        with patch.object(app, "upstream_get", bad_upstream):
            out = await app._fetch_yahoo_em_quotes(
                ["176.7974"], today=date(2026, 12, 2))
        self.assertEqual(out, {})

        async def failing_upstream(url, referer=None, timeout=10, headers=None):
            raise httpx.ConnectError("boom", request=httpx.Request("GET", url))
        with patch.object(app, "upstream_get", failing_upstream):
            out = await app._fetch_yahoo_em_quotes(
                ["176.7974"], today=date(2026, 12, 2))
        self.assertEqual(out, {})

    async def test_query1_down_falls_back_to_query2(self):
        calls = []
        with patch.object(app, "upstream_get",
                          self._fake(_yahoo_jpkr_payloads(),
                                     fail_hosts=("query1",), calls=calls)):
            out = await app._fetch_yahoo_em_quotes(
                ["176.7974"], today=date(2026, 12, 2))
        self.assertIn("176.7974", out)
        self.assertTrue(any("query2.finance.yahoo.com" in u for u in calls))


class TestYahooFallbackInRefresh(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app._twse_snapshot_cache.clear()
        app._quote_cache.update(at=0.0, quotes={})

    def tearDown(self):
        app._twse_snapshot_cache.clear()
        app._quote_cache.update(at=0.0, quotes={})

    def _fake(self, ulist_ok=True, calls=None):
        async def fake_upstream(url, referer=None, timeout=10, headers=None):
            if calls is not None:
                calls.append(url)
            if "openapi.twse.com.tw" in url:
                return FakeResp(text=json.dumps(TWSE_ROWS, ensure_ascii=False))
            if "www.tpex.org.tw/openapi" in url:
                return FakeResp(text=json.dumps(TPEX_ROWS, ensure_ascii=False))
            if "ulist.np/get" in url:
                if not ulist_ok:
                    raise httpx.HTTPStatusError(
                        "502 Bad Gateway",
                        request=httpx.Request("GET", url),
                        response=httpx.Response(502, request=httpx.Request("GET", url)))
                return FakeResp(text=json.dumps({"data": {"diff": [
                    {"f12": "7974", "f14": "Nintendo", "f2": 8000.0,
                     "f3": 1.5, "f18": 7880.0},
                    {"f12": "285A", "f14": "Kioxia", "f2": 10000.0,
                     "f3": 2.0, "f18": 9800.0},
                    {"f12": "6098", "f14": "Recruit", "f2": 17000.0,
                     "f3": 1.0, "f18": 16800.0},
                    {"f12": "005930", "f14": "Samsung", "f2": 190000.0,
                     "f3": 1.0, "f18": 188000.0},
                    {"f12": "000660", "f14": "SK hynix", "f2": 1200000.0,
                     "f3": 2.0, "f18": 1176000.0}]}}))
            if "finance.yahoo.com" in url:
                ysym = url.split("/chart/")[1].split("?")[0]
                price, prev = next(
                    (p, pr) for (y, p, pr) in YAHOO_JPKR.values() if y == ysym)
                return FakeResp(text=json.dumps(
                    _yahoo_chart_payload(ysym, price, prev)))
            if "hq.sinajs.cn" in url:
                lines = _sina_top10_lines()
                return FakeResp(text=lines, content=lines.encode("gbk"))
            raise AssertionError(f"unexpected upstream {url}")
        return fake_upstream

    async def test_ulist_502_falls_back_to_yahoo_full_top10(self):
        calls = []
        with patch.object(app, "upstream_get",
                          self._fake(ulist_ok=False, calls=calls)), \
                frozen_time(cn(2026, 12, 2, 15, 0)):
            out = await app._refresh_quotes(SYMBOLS)
        self.assertEqual(set(out), set(SYMBOLS))
        yahoo_calls = [u for u in calls if "finance.yahoo.com" in u]
        self.assertEqual(len(yahoo_calls), 5)  # one per JP/KR symbol, query1 only
        self.assertTrue(all("range=1d&interval=1d" in u for u in yahoo_calls))
        self.assertEqual(
            {u.split("/chart/")[1].split("?")[0] for u in yahoo_calls},
            {"7974.T", "005930.KS", "000660.KS", "285A.T", "6098.T"})
        self.assertAlmostEqual(out["176.7974"]["current"], 8612.0)
        # Threshold, verified from TOP10: quoted 32.9 >= 0.5 x 32.9 = 16.45.
        quoted_w = sum(w for sym, (_, _, w) in zip(SYMBOLS, TOP10)
                       if sym in out)
        self.assertAlmostEqual(quoted_w, 32.9)
        self.assertEqual(app._overseas_estimate_ok(
            32.9, quoted_w, "2026-09-30", date(2026, 12, 2)), (True, None))
        # Without the Yahoo leg the same day degrades: TW+A+HK only 16.0.
        self.assertFalse(app._overseas_estimate_ok(
            32.9, 16.0, "2026-09-30", date(2026, 12, 2))[0])

    async def test_ulist_ok_never_calls_yahoo(self):
        calls = []
        with patch.object(app, "upstream_get",
                          self._fake(ulist_ok=True, calls=calls)), \
                frozen_time(cn(2026, 12, 2, 15, 0)):
            out = await app._refresh_quotes(SYMBOLS)
        self.assertEqual(set(out), set(SYMBOLS))
        self.assertEqual([u for u in calls if "finance.yahoo.com" in u], [])
        self.assertAlmostEqual(out["176.7974"]["current"], 8000.0)  # ulist value

# f124 epochs (JST = UTC+9): Wed 2026-12-02 10:00 JST, Tue 2026-12-01
# 14:00 JST (Tue close), Fri 2026-12-04 14:00 JST (Fri close).
_TS_WED = int(datetime(2026, 12, 2, 1, 0, tzinfo=timezone.utc).timestamp())
_TS_TUE = int(datetime(2026, 12, 1, 5, 0, tzinfo=timezone.utc).timestamp())
_TS_FRI = int(datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc).timestamp())


def _ulist_rows(f124):
    return {"data": {"diff": [
        {"f12": "7974", "f14": "任天堂", "f2": 8000.0, "f3": 1.5,
         "f18": 7880.0, "f124": f124},
        {"f12": "005930", "f14": "三星电子", "f2": 190000.0, "f3": 1.0,
         "f18": 188000.0, "f124": f124}]}}


class TestFetchEmQuotesJpKrDate(unittest.IsolatedAsyncioTestCase):
    """JP/KR ulist date guard (item 7): a quote whose f124 date is
    older than the ref day replays the previous session — carry the
    close with no move instead. f124 is the trade timestamp
    (live-verified 2026-12-04)."""

    def _fake(self, f124, calls=None):
        async def fake_upstream(url, referer=None, timeout=10, headers=None):
            if calls is not None:
                calls.append(url)
            assert "ulist.np/get" in url
            return FakeResp(text=json.dumps(_ulist_rows(f124)))
        return fake_upstream

    async def _run(self, f124, year, month, day, hour, minute):
        with patch.object(app, "upstream_get", self._fake(f124)), \
                frozen_time(cn(year, month, day, hour, minute)):
            return await app._fetch_em_quotes(["176.7974", "177.005930"])

    async def test_fresh_today_keeps_change(self):
        out = await self._run(_TS_WED, 2026, 12, 2, 15, 0)
        self.assertAlmostEqual(out["176.7974"]["change_pct"], 1.5)
        self.assertAlmostEqual(out["177.005930"]["change_pct"], 1.0)
        self.assertAlmostEqual(out["176.7974"]["current"], 8000.0)

    async def test_stale_yesterday_zeroes(self):
        # Wed session, quote dated Tue: JP holiday replay.
        out = await self._run(_TS_TUE, 2026, 12, 2, 15, 0)
        self.assertEqual(out["176.7974"]["change_pct"], 0.0)
        self.assertEqual(out["176.7974"]["current"], 7880.0)
        self.assertEqual(out["177.005930"]["change_pct"], 0.0)
        self.assertEqual(out["177.005930"]["current"], 188000.0)

    async def test_weekend_replay_zeroes(self):
        # Sat 10:00, quote dated Fri: no JP/KR session today.
        out = await self._run(_TS_FRI, 2026, 12, 5, 10, 0)
        self.assertEqual(out["176.7974"]["change_pct"], 0.0)
        self.assertEqual(out["176.7974"]["current"], 7880.0)

    async def test_monday_with_friday_quote_zeroes(self):
        # Mon session, quote still dated Fri: holiday (or stuck feed).
        out = await self._run(_TS_FRI, 2026, 12, 7, 15, 0)
        self.assertEqual(out["176.7974"]["change_pct"], 0.0)

    async def test_preopen_keeps_yesterday_close(self):
        # Wed 07:30, JP not open yet: yesterday's close is fresh.
        out = await self._run(_TS_TUE, 2026, 12, 2, 7, 30)
        self.assertAlmostEqual(out["176.7974"]["change_pct"], 1.5)

    async def test_0759_keeps_yesterday(self):
        out = await self._run(_TS_TUE, 2026, 12, 2, 7, 59)
        self.assertAlmostEqual(out["176.7974"]["change_pct"], 1.5)

    async def test_0800_switch_zeroes_yesterday(self):
        # From the 08:00 open only today's date counts.
        out = await self._run(_TS_TUE, 2026, 12, 2, 8, 0)
        self.assertEqual(out["176.7974"]["change_pct"], 0.0)

    async def test_missing_f124_keeps_quote(self):
        out = await self._run(None, 2026, 12, 2, 15, 0)
        self.assertAlmostEqual(out["176.7974"]["change_pct"], 1.5)

    async def test_zero_f124_keeps_quote(self):
        out = await self._run(0, 2026, 12, 2, 15, 0)
        self.assertAlmostEqual(out["176.7974"]["change_pct"], 1.5)

    async def test_f124_is_requested(self):
        calls = []
        with patch.object(app, "upstream_get",
                          self._fake(_TS_WED, calls)), \
                frozen_time(cn(2026, 12, 2, 15, 0)):
            await app._fetch_em_quotes(["176.7974"])
        self.assertTrue(any("f124" in u for u in calls))

    def test_ref_day(self):
        self.assertEqual(app._jp_kr_quote_ref_day(cn(2026, 12, 2, 7, 30)),
                         date(2026, 12, 1))
        self.assertEqual(app._jp_kr_quote_ref_day(cn(2026, 12, 2, 8, 0)),
                         date(2026, 12, 2))
        self.assertEqual(app._jp_kr_quote_ref_day(cn(2026, 12, 2, 15, 0)),
                         date(2026, 12, 2))
        self.assertEqual(app._jp_kr_quote_ref_day(cn(2026, 12, 5, 10, 0)),
                         date(2026, 12, 5))
        self.assertEqual(app._jp_kr_quote_ref_day(cn(2026, 12, 7, 7, 30)),
                         date(2026, 12, 4))


if __name__ == "__main__":
    unittest.main()
