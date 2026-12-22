"""Bond proxy upgrade (2026-12-18 backtest): combined selection
(name + benchmark weights + explicit tenor), 指数型-固收 branch,
independent bond alpha/beta, alpha session-progress scaling, proxy
clamp, convertible market mapping, benchmark cache parsing.

All DB writes go to a temp file; upstream fetchers are mocked.
"""
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from tests._common import app, cn, frozen_time

_TMPDIR = None
_TMP_DB = None

BOND_HOLDINGS = [{"code": "2600002", "name": "债券A", "weight": 42.16},
                 {"code": "250215", "name": "国开债", "weight": 1.5}]


def setUpModule():
    global _TMPDIR, _TMP_DB
    _TMPDIR = tempfile.TemporaryDirectory()
    _TMP_DB = Path(_TMPDIR.name) / "test.db"
    patch.object(app, "DB_PATH", _TMP_DB).start()
    app.init_db()
    with app.db() as conn:
        conn.execute(
            "INSERT INTO users(id, username, password_hash, created_at,"
            " is_admin) VALUES(1, 'u', 'x', '2026-12-18', 0)")


def tearDownModule():
    patch.stopall()
    _TMPDIR.cleanup()


def sel(name="", bench=None, ftype="债券型-长债", holdings=None):
    return app._bond_proxy_code_for(name, bench, ftype, holdings)


def hold(*pairs):
    return [{"code": str(i), "name": n, "weight": w}
            for i, (n, w) in enumerate(pairs)]


class TestHoldingsSelection(unittest.TestCase):
    """Disclosed-holding weights drive selection (2026-12-22):
    004103 holds 78% ultra-long special treasury bonds under a
    tenor-free name/benchmark and used to land in the 10y bucket."""

    def test_ultralong_holdings_beat_tenor_free_name(self):
        h = hold(("26超长特别国债02", 42.16), ("26超长特别国债04", 28.89),
                 ("25超长特别国债02", 7.28), ("25国开05", 3.26))
        self.assertEqual(
            sel("中信保诚稳悦债券", "中证综合债指数收益率", holdings=h),
            "511090")
        # Below the 30% threshold the name/benchmark rule stands.
        self.assertEqual(
            sel("XX稳悦债券", "中证综合债指数收益率",
                holdings=hold(("26超长特别国债02", 29.9))), "511260")

    def test_convertible_credit_short_holdings(self):
        self.assertEqual(sel("XX增强债券", holdings=hold(
            ("XX转债", 25.0), ("YY可转债", 20.0))), "511380")
        self.assertEqual(sel("XX债券", holdings=hold(
            ("XX公司债01", 30.0), ("YY中期票据02", 25.0))), "511200")
        # Short paper dominates the credit sleeve -> 短融.
        self.assertEqual(sel("XX债券", holdings=hold(
            ("XX短期融资券01", 35.0), ("YY公司债02", 20.0))), "511360")
        self.assertEqual(sel("XX债券", holdings=hold(
            ("XX同业存单01", 55.0))), "511360")
        self.assertEqual(sel("XX债券", holdings=hold(
            ("XX城投债01", 52.0))), "511220")

    def test_explicit_tenor_holdings(self):
        self.assertEqual(sel("XX债券", holdings=hold(
            ("23年期国开债", 0.0), ("7年期国开债01", 55.0))), "511260")
        self.assertEqual(sel("XX债券", holdings=hold(
            ("5年期国债01", 60.0))), "511010")

    def test_weak_holdings_fall_through(self):
        self.assertEqual(sel("XX信用债", holdings=hold(
            ("26超长特别国债02", 10.0))), "511200")
        self.assertEqual(sel("XX债券", holdings=[]), "511260")
        self.assertEqual(sel("XX债券", holdings=None), "511260")
        # Malformed rows never break selection.
        self.assertEqual(sel("XX债券", holdings=[
            {"name": "26超长特别国债02", "weight": "x"}, None, {}]),
            "511260")


class TestCatalog(unittest.TestCase):
    def test_catalog_complete_and_markets(self):
        codes = {"511260", "511010", "511090", "511520", "159649",
                 "159650", "511360", "511200", "511030", "511220",
                 "511380", "511060", "511270", "159816"}
        self.assertEqual(set(app.BOND_PROXY_CATALOG), codes)
        for code, (secid, sym, _name) in app.BOND_PROXY_CATALOG.items():
            if code.startswith("159"):
                self.assertEqual((secid, sym), (f"0.{code}", f"sz{code}"))
            else:
                self.assertEqual((secid, sym), (f"1.{code}", f"sh{code}"))
        self.assertEqual(set(app.BOND_PROXY_SYMBOLS),
                         {p[1] for p in app.BOND_PROXY_CATALOG.values()})
        self.assertEqual(set(app.BOND_PROXY_SECIDS),
                         {p[0] for p in app.BOND_PROXY_CATALOG.values()})


class TestSelection(unittest.TestCase):
    def test_convertible_by_name_and_benchmark(self):
        self.assertEqual(sel("XX可转债债券"), "511380")
        self.assertEqual(sel("XX转债增强", ftype="债券型-混合二级"), "511380")
        self.assertEqual(
            sel("XX增强债券", "中证可转换债券指数收益率*40%+中债综合指数收益率*60%"),
            "511380")
        # Minor convertible sleeve must not drive selection.
        self.assertEqual(
            sel("XX稳健债券", "中债综合指数收益率*95%+中证转债指数收益率*5%"),
            "511260")

    def test_chengtou_and_local(self):
        self.assertEqual(sel("XX城投债"), "511220")
        self.assertEqual(sel("XX债券", "上证城投债指数收益率*60%+存款利率*40%"),
                         "511220")
        self.assertEqual(sel("XX10年地方债"), "511270")
        self.assertEqual(sel("XX0-4年地方债"), "159816")
        self.assertEqual(sel("XX地方政府债"), "511060")
        self.assertEqual(
            sel("XX债券", "中债5年期地方政府债指数收益率*100%"), "511060")

    def test_credit(self):
        self.assertEqual(sel("XX信用债"), "511200")
        self.assertEqual(sel("XX公司债"), "511200")
        self.assertEqual(sel("XX产业债"), "511200")
        self.assertEqual(sel("XX信用债", ftype="债券型-中短债"), "511360")
        self.assertEqual(
            sel("XX债券", "中债信用债指数收益率*50%+中债国债指数收益率*50%"),
            "511200")
        self.assertEqual(
            sel("XX债券", "中债信用债指数收益率*30%+中债国债指数收益率*70%"),
            "511260")

    def test_tenor_buckets(self):
        self.assertEqual(sel("XX30年国债"), "511090")
        self.assertEqual(sel("XX超长债"), "511090")
        self.assertEqual(sel("XX7-10年政金债"), "511520")
        self.assertEqual(sel("XX10年期国债"), "511260")
        self.assertEqual(sel("XX5年期国债"), "511010")
        self.assertEqual(sel("XX1-5年国开债"), "159649")
        # Short explicit tenor: index-固收 rates -> 159650, active
        # bond fund keeps 短融.
        self.assertEqual(sel("XX0-3年国开债", ftype="指数型-固收"), "159650")
        self.assertEqual(sel("XX0-3年国开债"), "511360")
        self.assertEqual(sel("XX0-3年信用债", ftype="指数型-固收"), "511360")

    def test_name_tenor_beats_benchmark_tenor(self):
        self.assertEqual(
            sel("XX1-5年国开债", "中债10年期国债指数收益率*100%"), "159649")

    def test_benchmark_highest_weight_component_tenor(self):
        self.assertEqual(
            sel("XX债券", "中债7-10年政金债指数收益率*90%+沪深300指数收益率*10%"),
            "511520")
        # Minor tenor component must not drive selection.
        self.assertEqual(
            sel("XX债券", "中债1-3年国开债指数收益率*20%+沪深300指数收益率*80%"),
            "511260")
        # Single weightless component is the whole benchmark.
        self.assertEqual(sel("XX债券", "中债7-10年政金债指数收益率"), "511520")

    def test_ftype_fallback_and_branch_eligibility(self):
        self.assertEqual(sel("XX债券", ftype="债券型-长债"), "511260")
        self.assertEqual(sel("XX债券", ftype="债券型-中短债"), "511360")
        self.assertEqual(sel("XX债券", ftype="债券型-信用债"), "511200")
        self.assertEqual(sel("XX债券", ftype="债券型-可转债"), "511380")
        self.assertEqual(sel("XX指数", ftype="指数型-固收"), "511260")
        self.assertTrue(app._is_bond_proxy_ftype("指数型-固收"))
        self.assertTrue(app._is_bond_proxy_ftype("债券型-混合二级"))
        self.assertFalse(app._is_bond_proxy_ftype("货币型-普通货币"))
        self.assertFalse(app._is_bond_proxy_ftype("混合型-偏股"))
        self.assertFalse(app._is_bond_proxy_ftype(None))

    def test_bench_weight_rules(self):
        self.assertEqual(app._bench_weight("中证转债指数", r"转债"), 100.0)
        self.assertEqual(
            app._bench_weight("中证转债指数+中债综合指数", r"转债"), 0.0)
        self.assertEqual(
            app._bench_weight("中证转债指数×40%＋中债综合指数×60%", r"转债"),
            40.0)
        self.assertEqual(app._bench_weight(None, r"转债"), 0.0)


class TestBenchmarkParse(unittest.TestCase):
    def test_parse_jbgk(self):
        html = ("<table><tr><td>基金全称</td><td>XX中债7-10年政金债指数证券投资基金</td>"
                "<td>基金简称</td><td>XX政金债指数</td></tr>"
                "<tr><td>业绩比较基准</td>"
                "<td>中债7-10年政策性金融债指数收益率*95%+活期存款利率*5%</td>"
                "<td>跟踪标的</td><td>中债7-10年政策性金融债指数</td></tr>"
                "</table>")
        got = app._parse_jbgk_benchmark(html)
        self.assertEqual(got["fund_name"], "XX中债7-10年政金债指数证券投资基金")
        self.assertEqual(
            got["benchmark"],
            "中债7-10年政策性金融债指数收益率*95%+活期存款利率*5%")

    def test_parse_empty(self):
        self.assertEqual(app._parse_jbgk_benchmark("<p>nope</p>"),
                         {"benchmark": None, "fund_name": None})


class TestClampProgressOls(unittest.TestCase):
    def test_clamp(self):
        self.assertEqual(app._clamp_bond_proxy_change("511260", 2.5), 1.0)
        self.assertEqual(app._clamp_bond_proxy_change("511260", -2.5), -1.0)
        self.assertEqual(app._clamp_bond_proxy_change("511380", -9.0), -6.0)
        self.assertEqual(app._clamp_bond_proxy_change("511380", 0.5), 0.5)

    def test_session_progress(self):
        cases = [((9, 0), 0.0), ((9, 30), 0.0), ((10, 30), 0.25),
                 ((11, 30), 0.5), ((12, 0), 0.5), ((13, 0), 0.5),
                 ((14, 0), 0.75), ((15, 0), 1.0), ((16, 0), 1.0)]
        for (h, m), want in cases:
            self.assertEqual(
                app._a_share_session_progress(cn(2026, 12, 18, h, m)), want,
                (h, m))
        ts = int(cn(2026, 12, 18, 10, 30).timestamp())
        self.assertEqual(app._a_share_session_progress(ts), 0.25)

    def test_apply_bond_beta_progress(self):
        row = {"alpha": 0.04, "beta": 0.5, "proxy_code": "511260"}
        self.assertAlmostEqual(app._apply_bond_beta(0.2, row, 0.5), 0.12)
        self.assertAlmostEqual(app._apply_bond_beta(0.2, row, 1.0), 0.14)
        self.assertEqual(app._apply_bond_beta(0.2, None), 0.2)
        self.assertEqual(
            app._apply_bond_beta(0.2, {"alpha": None, "beta": None}), 0.2)

    def test_ols_clamps(self):
        alpha, beta = app._ols_bond_beta([(-0.1, -1.0), (0.0, 0.0),
                                          (0.1, 1.0)])
        self.assertEqual(beta, 3.0)
        self.assertEqual(alpha, 0.0)
        alpha, beta = app._ols_bond_beta([(-0.1, 1.0), (0.0, 1.0),
                                          (0.1, 1.0)])
        self.assertEqual(beta, 0.0)
        self.assertEqual(alpha, 0.05)
        alpha, beta = app._ols_bond_beta(
            [(x, 0.01 + 0.5 * x) for x in (-0.2, -0.1, 0.1, 0.2)])
        self.assertAlmostEqual(beta, 0.5)
        self.assertAlmostEqual(alpha, 0.01)

    def test_credibility_tiers(self):
        self.assertEqual(app._bond_credibility({"mae_cal": 0.05}), "高")
        self.assertEqual(app._bond_credibility({"mae_cal": 0.15}), "中")
        self.assertEqual(app._bond_credibility({"mae_cal": 0.2}), "低")
        self.assertEqual(
            app._bond_credibility({"mae_cal": None, "mae_raw": 0.03}), "高")
        self.assertIsNone(app._bond_credibility({"mae_cal": None,
                                                 "mae_raw": None}))
        self.assertIsNone(app._bond_credibility(None))


class TestProxyEstimate(unittest.TestCase):
    def q(self, **kw):
        return {s: {"change_pct": v, "quote_time": "2026-12-18 14:00"}
                for s, v in kw.items()}

    def test_index_fixed_income_branch_and_clamp(self):
        got = app._bond_proxy_estimate(
            0.0, "指数型-固收", self.q(sh511260=2.5), "XX债券指数")
        self.assertEqual(got[0][1], "sh511260")
        self.assertEqual(got[1], 1.0)      # clamped, unscaled
        self.assertEqual(got[2], 1.0)

    def test_money_and_quotable_blocked(self):
        self.assertIsNone(app._bond_proxy_estimate(
            0.0, "货币型-普通货币", self.q(sh511260=0.01), "XX货币"))
        self.assertIsNone(app._bond_proxy_estimate(
            5.0, "债券型-长债", self.q(sh511260=0.01), "XX债券"))

    def test_credit_quote_missing_falls_back(self):
        got = app._bond_proxy_estimate(
            0.0, "债券型-长债", self.q(sh511030=0.03), "XX信用债")
        self.assertEqual(got[0][1], "sh511030")
        self.assertEqual(got[1], 0.03)

    def test_beta_applied_with_progress_and_mismatch(self):
        row = {"alpha": 0.04, "beta": 0.5, "proxy_code": "511260"}
        got = app._bond_proxy_estimate(
            0.0, "债券型-长债", self.q(sh511260=0.2), "XX债券",
            beta_row=row, now_cn=cn(2026, 12, 18, 14, 0))
        self.assertAlmostEqual(got[1], 0.03 + 0.1)
        stale = {"alpha": 0.04, "beta": 0.5, "proxy_code": "511380"}
        got = app._bond_proxy_estimate(
            0.0, "债券型-长债", self.q(sh511260=0.2), "XX债券",
            beta_row=stale, now_cn=cn(2026, 12, 18, 14, 0))
        self.assertEqual(got[1], 0.2)      # old proxy's beta not applied


class TestMarketMapping(unittest.TestCase):
    def test_sina_symbol(self):
        self.assertEqual(app.to_sina_symbol("113001"), "sh113001")
        self.assertEqual(app.to_sina_symbol("123001"), "sz123001")
        self.assertEqual(app.to_sina_symbol("511260"), "sh511260")
        self.assertEqual(app.to_sina_symbol("159649"), "sz159649")
        self.assertEqual(app.to_sina_symbol("160001"), "sz160001")
        self.assertEqual(app.to_sina_symbol("600519"), "sh600519")
        self.assertEqual(app.to_sina_symbol("000001"), "sz000001")

    def test_secid_candidates(self):
        self.assertEqual(app._secid_candidates("113001", None), ["1.113001"])
        self.assertEqual(app._secid_candidates("123001", None), ["0.123001"])
        self.assertEqual(app._secid_candidates("511260", None), ["1.511260"])
        self.assertEqual(app._secid_candidates("159649", None), ["0.159649"])
        self.assertEqual(app._secid_candidates("160001", None), ["0.160001"])
        self.assertEqual(app._secid_candidates("600519", None), ["1.600519"])
        self.assertEqual(app._secid_candidates("000001", None), ["0.000001"])


class _Mocked(unittest.IsolatedAsyncioTestCase):
    NAMES = ()

    async def asyncSetUp(self):
        self._saved = {n: getattr(app, n) for n in self.NAMES}
        app._benchmark_tasks.clear()
        app._benchmark_fail_at.clear()
        app._beta_tasks.clear()
        app._beta_fail_at.clear()

        async def fake_refresh(code):
            return None
        if "_refresh_fund_benchmark" in self.NAMES:
            app._refresh_fund_benchmark = fake_refresh

    async def asyncTearDown(self):
        for n, fn in self._saved.items():
            setattr(app, n, fn)
        app._benchmark_tasks.clear()
        app._beta_tasks.clear()


class TestComputeBondBeta(_Mocked):
    NAMES = ("fetch_fund_type", "fetch_nav_history", "fetch_daily_closes",
             "_refresh_fund_benchmark")

    def _setup(self, code, nav_days):
        with app.db() as conn:
            conn.execute("DELETE FROM fund_bond_beta WHERE fund_code=?",
                         (code,))
            conn.execute("DELETE FROM fund_beta WHERE fund_code=?", (code,))
            conn.execute(
                "INSERT OR REPLACE INTO fund_benchmark"
                "(fund_code, benchmark, fund_name, fetched_at)"
                " VALUES(?, '中债综合指数收益率', 'XX稳健债券', ?)",
                (code, time.time()))
        start = date(2026, 9, 1)
        closes, price = {}, 100.0
        changes = {}
        closes[start.isoformat()] = price
        for i in range(1, 70):
            d = (start + timedelta(days=i)).isoformat()
            chg = 0.1 if i % 2 == 0 else -0.1
            changes[d] = chg
            price *= (1 + chg / 100)
            closes[d] = price
        # nav rows newest first; official = 0.01 + 0.5 * proxy change
        nav = []
        for i in range(69, 69 - nav_days, -1):
            d = (start + timedelta(days=i)).isoformat()
            nav.append((d, 0.01 + 0.5 * changes[d]))

        async def fake_ftype(c):
            return "债券型-长债"

        async def fake_nav(c, days=60):
            return nav[:days]

        async def fake_closes(secid, days=240):
            self.assertEqual(secid, "1.511260")
            return closes
        app.fetch_fund_type = fake_ftype
        app.fetch_nav_history = fake_nav
        app.fetch_daily_closes = fake_closes

    async def test_fit_stores_bond_beta_and_stock_negative_cache(self):
        self._setup("100001", 60)
        row = await app.compute_fund_beta("100001")
        self.assertEqual(row["n"], 60)
        self.assertEqual(row["proxy_code"], "511260")
        self.assertAlmostEqual(row["beta"], 0.5, places=6)
        self.assertAlmostEqual(row["alpha"], 0.01, places=6)
        self.assertLess(row["mae_cal"], 1e-9)
        self.assertGreater(row["mae_raw"], 0.01)
        self.assertEqual(app._beta_row("100001")["n"], 0)
        self.assertEqual(app._bond_beta_row("100001")["n"], 60)

    async def test_new_fund_below_min_pairs_unscaled(self):
        self._setup("100002", 30)
        row = await app.compute_fund_beta("100002")
        self.assertEqual(row["n"], 30)
        self.assertIsNone(row["alpha"])
        self.assertIsNone(row["beta"])
        self.assertIsNotNone(row["mae_raw"])


class TestEnsureBetaBond(_Mocked):
    NAMES = ("compute_fund_beta", "_refresh_fund_benchmark")

    async def test_freshness_judged_on_bond_row(self):
        code = "100003"
        calls = []

        async def fake_compute(c):
            calls.append(c)
            with app.db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO fund_bond_beta"
                    "(fund_code, alpha, beta, n, mae_raw, mae_cal,"
                    " proxy_code, updated_at)"
                    " VALUES(?, 0.01, 0.5, 60, 0.03, 0.02, '511260', ?)",
                    (c, time.time()))
            return app._bond_beta_row(c)
        app.compute_fund_beta = fake_compute
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fund_type_cache"
                "(fund_code, ftype, fetched_at) VALUES(?, '债券型-长债', ?)",
                (code, time.time()))
            # Fresh stock negative cache must not block the bond fit.
            conn.execute(
                "INSERT OR REPLACE INTO fund_beta"
                "(fund_code, alpha, beta, n, mae_raw, mae_cal, updated_at)"
                " VALUES(?, NULL, NULL, 0, NULL, NULL, ?)",
                (code, time.time()))
            conn.execute("DELETE FROM fund_bond_beta WHERE fund_code=?",
                         (code,))
            conn.execute("DELETE FROM fund_benchmark WHERE fund_code=?",
                         (code,))
            conn.execute("DELETE FROM user_funds WHERE fund_code=?", (code,))
        app._ensure_beta(code)
        for _ in range(50):
            if calls:
                break
            await _sleep()
        self.assertEqual(calls, [code])
        # Fresh bond row on the selected proxy: no refit.
        app._ensure_beta(code)
        await _sleep()
        self.assertEqual(calls, [code])
        # Selection changes (name now says convertible): refit now.
        with app.db() as conn:
            conn.execute(
                "INSERT INTO user_funds(user_id, fund_code, fund_name,"
                " created_at) VALUES(1, ?, 'XX可转债债券', '2026-12-18')",
                (code,))
        app._ensure_beta(code)
        for _ in range(50):
            if len(calls) > 1:
                break
            await _sleep()
        self.assertEqual(calls, [code, code])


async def _sleep():
    import asyncio
    await asyncio.sleep(0.01)


class TestEstimateOneBondBeta(_Mocked):
    NAMES = ("fetch_nav", "fetch_holdings", "fetch_stock_market_map",
             "holding_quote_symbol", "fetch_stock_position", "fetch_quotes",
             "fetch_fund_type", "_refresh_fund_benchmark")

    async def test_index_fixed_income_calibrated(self):
        code = "100004"
        with app.db() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO fund_bond_beta"
                "(fund_code, alpha, beta, n, mae_raw, mae_cal, proxy_code,"
                " updated_at) VALUES(?, 0.04, 0.5, 60, 0.06, 0.03,"
                " '511260', ?)", (code, time.time()))
            conn.execute("DELETE FROM fund_benchmark WHERE fund_code=?",
                         (code,))
            conn.execute(
                "INSERT OR REPLACE INTO fund_type_cache"
                "(fund_code, ftype, fetched_at) VALUES(?, '指数型-固收', ?)",
                (code, time.time()))

        async def fake_nav(c, *a):
            return {"nav_date": "2026-12-17", "dwjz": 1.0, "jzzzl": 0.0,
                    "prev_nav_date": None, "prev_dwjz": None,
                    "prev_jzzzl": None, "stale": False}

        async def fake_holdings(c):
            return {"holdings": BOND_HOLDINGS, "report_label": None,
                    "report_date": "2026-09-30", "stale": False}

        async def fake_mmap(c):
            return {}

        async def fake_sym(h, mmap):
            return app.to_sina_symbol(h["code"])

        async def fake_position(c):
            return 0.0

        async def fake_quotes(symbols):
            return {"sh511260": {"change_pct": 0.1,
                                 "quote_time": "2026-12-18 14:00"}}

        async def fake_ftype(c):
            return "指数型-固收"
        app.fetch_nav = fake_nav
        app.fetch_holdings = fake_holdings
        app.fetch_stock_market_map = fake_mmap
        app.holding_quote_symbol = fake_sym
        app.fetch_stock_position = fake_position
        app.fetch_quotes = fake_quotes
        app.fetch_fund_type = fake_ftype
        with frozen_time(cn(2026, 12, 18, 14, 0)):
            est = await app._estimate_one(code, "XX债券指数")
        self.assertTrue(est["bond_est"])
        self.assertEqual(est["bond_proxy_name"], "十年国债ETF国泰")
        # alpha 0.04 * 0.75 progress + beta 0.5 * 0.1 = 0.08
        self.assertEqual(est["est_change_pct"], 0.08)
        self.assertEqual(est["credibility"], "高")
        self.assertEqual(est["beta"], 0.5)


class TestRecorderAndSeries(_Mocked):
    NAMES = ("fetch_holdings", "fetch_stock_market_map",
             "holding_quote_symbol", "fetch_stock_position",
             "fetch_holding_trends", "fetch_quotes", "fetch_fund_type",
             "fetch_stock_trends", "resolve_fund_index",
             "_refresh_fund_benchmark")

    def _seed(self, code, name):
        with app.db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO user_funds"
                "(user_id, fund_code, fund_name, created_at)"
                " VALUES(1, ?, ?, '2026-12-18')", (code, name))
            conn.execute(
                "INSERT OR REPLACE INTO fund_type_cache"
                "(fund_code, ftype, fetched_at) VALUES(?, '债券型-长债', ?)",
                (code, time.time()))
            conn.execute(
                "INSERT OR REPLACE INTO fund_bond_beta"
                "(fund_code, alpha, beta, n, mae_raw, mae_cal, proxy_code,"
                " updated_at) VALUES(?, 0.08, 0.5, 60, 0.06, 0.03,"
                " '511260', ?)", (code, time.time()))
            conn.execute("DELETE FROM fund_benchmark WHERE fund_code=?",
                         (code,))
            conn.execute(
                "DELETE FROM fund_minute_points WHERE fund_code=?", (code,))

    async def test_minute_point_calibrated(self):
        code = "100005"
        self._seed(code, "XX稳健债券")
        app._minute_point_last_ts = 0
        per_fund = [{"code": code, "name": "XX稳健债券",
                     "holdings": BOND_HOLDINGS,
                     "syms": [app.to_sina_symbol(h["code"])
                              for h in BOND_HOLDINGS],
                     "source": None, "report_date": "2026-09-30",
                     "index_secid": None}]
        quotes = {"sh511260": {"change_pct": 0.6,
                               "quote_time": "2026-12-18 14:00"}}
        n = await app._record_fund_minute_points(
            per_fund, quotes, now_cn=cn(2026, 12, 18, 14, 0))
        self.assertEqual(n, 1)
        with app.db() as conn:
            row = conn.execute(
                "SELECT est_pct FROM fund_minute_points WHERE fund_code=?",
                (code,)).fetchone()
        # alpha 0.08 * 0.75 + beta 0.5 * 0.6 = 0.36
        self.assertEqual(row["est_pct"], 0.36)
        app._minute_point_last_ts = 0

    async def test_series_base_buckets_calibrated_own_points_kept(self):
        code = "100006"
        self._seed(code, "XX稳健债券")
        own_ts = int(cn(2026, 12, 18, 13, 30).timestamp())
        with app.db() as conn:
            conn.execute(
                "INSERT INTO fund_minute_points(fund_code, ts, est_pct)"
                " VALUES(?, ?, 0.30)", (code, own_ts))

        async def fake_holdings(c):
            return {"holdings": BOND_HOLDINGS if c == code else [],
                    "report_label": None, "report_date": "2026-09-30",
                    "stale": False}

        async def fake_mmap(c):
            return {}

        async def fake_sym(h, mmap):
            return app.to_sina_symbol(h["code"])

        async def fake_position(c):
            return 0.0

        async def fake_holding_trends(c, mmap, date_str, name,
                                      market=None, **kw):
            return None

        async def fake_quotes(symbols):
            return {"sh511260": {"change_pct": 0.6,
                                 "quote_time": "2026-12-18 14:00"}}

        async def fake_ftype(c):
            return "债券型-长债" if c == code else "混合型-偏股"

        async def fake_trends(secid, date_str, **kw):
            if secid != "1.511260":
                return None
            return {"pre_close": 100.0, "points": [
                [int(cn(2026, 12, 18, 10, 0).timestamp()), 100.2],
                [int(cn(2026, 12, 18, 13, 0).timestamp()), 100.4]]}
        app.fetch_holdings = fake_holdings
        app.fetch_stock_market_map = fake_mmap
        app.holding_quote_symbol = fake_sym
        app.fetch_stock_position = fake_position
        app.fetch_holding_trends = fake_holding_trends
        app.fetch_quotes = fake_quotes
        app.fetch_fund_type = fake_ftype
        app.fetch_stock_trends = fake_trends

        async def fake_index(c):
            return None
        app.resolve_fund_index = fake_index
        with frozen_time(cn(2026, 12, 18, 14, 0)):
            series = await app._compute_series(1)
        pts = series[code]
        values = [v for _ts, v in pts]
        # 10:00 bucket: 0.08*0.125 + 0.5*0.2 = 0.11
        # 13:00 bucket: 0.08*0.5   + 0.5*0.4 = 0.24
        # own 13:30 point already calibrated: kept as recorded 0.30
        # final: 0.08*0.75 + 0.5*0.6 = 0.36 (card formula)
        self.assertEqual(values[:3], [0.11, 0.24, 0.30])
        self.assertEqual(values[-1], 0.36)


class TestCardBondBeta(_Mocked):
    NAMES = ("fetch_nav", "fetch_holdings", "fetch_stock_market_map",
             "holding_quote_symbol", "fetch_stock_position", "fetch_quotes",
             "fetch_industry", "fetch_fund_type",
             "_refresh_fund_benchmark")

    async def test_card_calibrated_fields(self):
        code = "100007"
        with app.db() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO user_funds"
                "(user_id, fund_code, fund_name, created_at)"
                " VALUES(1, ?, 'XX稳健债券', '2026-12-18')", (code,))
            conn.execute(
                "INSERT OR REPLACE INTO fund_type_cache"
                "(fund_code, ftype, fetched_at) VALUES(?, '债券型-长债', ?)",
                (code, time.time()))
            conn.execute(
                "INSERT OR REPLACE INTO fund_bond_beta"
                "(fund_code, alpha, beta, n, mae_raw, mae_cal, proxy_code,"
                " updated_at) VALUES(?, 0.04, 0.5, 60, 0.06, 0.03,"
                " '511260', ?)", (code, time.time()))
            conn.execute("DELETE FROM fund_benchmark WHERE fund_code=?",
                         (code,))

        async def fake_nav(c, *a):
            return {"nav_date": "2026-12-17", "dwjz": 1.0, "jzzzl": 0.0,
                    "prev_nav_date": None, "prev_dwjz": None,
                    "prev_jzzzl": None, "stale": False}

        async def fake_holdings(c):
            return {"holdings": BOND_HOLDINGS if c == code else [],
                    "report_label": None, "report_date": "2026-09-30",
                    "stale": False}

        async def fake_mmap(c):
            return {}

        async def fake_sym(h, mmap):
            return app.to_sina_symbol(h["code"])

        async def fake_position(c):
            return 0.0

        async def fake_quotes(symbols):
            return {"sh511260": {"change_pct": 0.1, "current": 135.9,
                                 "prev_close": 135.76,
                                 "quote_time": "2026-12-18 14:00"}}

        async def fake_industry(c):
            return None

        async def fake_ftype(c):
            return "债券型-长债" if c == code else "混合型-偏股"
        app.fetch_nav = fake_nav
        app.fetch_holdings = fake_holdings
        app.fetch_stock_market_map = fake_mmap
        app.holding_quote_symbol = fake_sym
        app.fetch_stock_position = fake_position
        app.fetch_quotes = fake_quotes
        app.fetch_industry = fake_industry
        app.fetch_fund_type = fake_ftype
        with frozen_time(cn(2026, 12, 18, 14, 0)):
            payload = await app._compute_estimates(1)
        card = next(f for f in payload["funds"] if f["fund_code"] == code)
        self.assertTrue(card["bond_est"])
        self.assertEqual(card["bond_proxy_name"], "十年国债ETF国泰")
        self.assertEqual(card["est_change_pct"], 0.08)
        self.assertEqual(card["credibility"], "高")
        self.assertEqual(card["beta"], 0.5)
        self.assertEqual(card["holdings"][0]["change_pct"], 0.1)


if __name__ == "__main__":
    unittest.main()
