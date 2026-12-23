"""腾讯板块/个股资金流（2026-12-21）：注册表登记、解析（万元->亿元）、
分页取全本地排序、东财静默/失败切腾讯且口径标注不混比、前端接线。"""
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from tests._common import app, FakeResp
import upstream_registry as reg

TX_SECTOR_URL = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
                 "?board_type=hy&sort_type=priceRatio&direct=down"
                 "&offset=0&count=200")
TX_STOCK_URL = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/"
                "getBoardRankList?_appver=11.17.0&board_code=aStock"
                "&sort_type=turnover&direct=down&offset=0&count=200")


def tx_sector_row(code, name, zljlr, **kw):
    row = {"code": code, "name": name, "zdf": "1.23", "zljlr": str(zljlr),
           "zljlr_d5": "20000", "zljlr_d20": "-30000", "zgb": "326/335",
           "lzg": {"code": "sh688225", "name": "亚信集团", "zdf": "20.03"}}
    row.update(kw)
    return row


def tx_stock_row(code, name, zljlr, **kw):
    row = {"code": code, "name": name, "zdf": "2.50", "zxj": "17.86",
           "zljlr": str(zljlr), "zllr_d5": "40914.71",
           "zllc_d5": "30398.98", "turnover": "36425"}
    row.update(kw)
    return row


class JsonResp:
    def __init__(self, payload):
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)
        self.content = self.text.encode()

    def json(self):
        return self._payload


def tx_payload(total, rows):
    return {"code": 0, "msg": "ok",
            "data": {"total": total, "offset": 0, "rank_list": rows}}


class TestRegistry(unittest.TestCase):
    def test_tx_sources_registered_with_restraint_budget(self):
        for key, per_min in (("tx_sector_flow", 12), ("tx_stock_flow", 30)):
            spec = reg.SPEC_BY_KEY[key]
            self.assertEqual(spec.provider, "腾讯")
            self.assertEqual(spec.group, "排行榜")
            self.assertLessEqual(spec.per_min, 30)
            self.assertEqual(spec.per_min, per_min)
            self.assertLessEqual(spec.concurrency, 2)
            self.assertEqual(spec.gate_group, "tencent_rank")
            self.assertGreater(spec.breaker_fails, 0)
            self.assertGreater(spec.timeout_cap, 0)
        gate = reg.GATE_GROUPS["tencent_rank"]
        self.assertLessEqual(gate["per_min"], 30)
        self.assertLessEqual(gate["concurrency"], 2)

    def test_classify_tx_rank_urls(self):
        self.assertEqual(reg.classify(TX_SECTOR_URL), "tx_sector_flow")
        self.assertEqual(reg.classify(TX_STOCK_URL), "tx_stock_flow")
        # 未登记的腾讯域路径仍不放行（other），逼补登记
        self.assertEqual(
            reg.classify("https://proxy.finance.qq.com/cgi/other"), "other")

    def test_validate_tx_payload(self):
        ok, _ = app._validate_upstream_payload(
            TX_SECTOR_URL, FakeResp(json.dumps(tx_payload(31, [{}])),
                                content=b"{}"))
        self.assertTrue(ok)
        ok, err = app._validate_upstream_payload(
            TX_STOCK_URL,
            FakeResp('{"code":1619377101,"msg":"sort_type error"}',
                     content=b"{}"))
        self.assertFalse(ok)
        self.assertIn("1619377101", err)
        ok, _ = app._validate_upstream_payload(
            TX_SECTOR_URL, FakeResp(json.dumps(tx_payload(0, [])),
                                content=b"{}"))
        self.assertFalse(ok)


class TestParsing(unittest.TestCase):
    def test_tx_sector_rows_wan_to_yi_and_leader(self):
        items = app._parse_tx_sector_rows([
            tx_sector_row("pt01801750", "计算机", "770551.46"),
            tx_sector_row("pt01801750", "计算机重复页", "1"),  # 跨页去重
            tx_sector_row("pt1", "无主力", None),
            {"name": "缺字段"},
        ])
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual(it["main_net"], 77.06)      # 万元 -> 亿元
        self.assertEqual(it["main_net_5d"], 2.0)
        self.assertEqual(it["main_net_20d"], -3.0)
        self.assertEqual((it["up_count"], it["total_count"]), (326, 335))
        self.assertEqual(it["leader_name"], "亚信集团")
        self.assertEqual(it["leader_change_pct"], 20.03)
        self.assertIsNone(it["super_net"])           # 腾讯无东财分档，不冒充

    def test_tx_stock_rows_code_and_5d(self):
        items = app._parse_tx_stock_rows([
            tx_stock_row("sh688225", "亚信集团", "7938.33"),
            tx_stock_row("sz000001", "平安银行", "-10000"),
        ])
        self.assertEqual(items[0]["code"], "688225")
        self.assertEqual(items[0]["main_net"], 0.79)
        self.assertEqual(items[0]["main_net_5d"], 1.05)  # (流入-流出)万元->亿
        self.assertEqual(items[0]["turnover_yi"], 3.64)
        self.assertEqual(items[1]["main_net"], -1.0)


class TestComputeSwitching(unittest.IsolatedAsyncioTestCase):
    async def test_em_success_no_tx_call_and_em_label(self):
        calls = []

        async def fake_get(url, referer=None, timeout=10, headers=None):
            calls.append(url)
            return JsonResp({"data": {"diff": [
                {"f12": "BK1036", "f14": "半导体", "f3": 2.1,
                 "f62": 5_000_000_000, "f184": 1, "f66": 2}]}})

        with patch.object(app, "upstream_get", fake_get):
            payload = await app._compute_sector_flow("industry")
        self.assertEqual(payload["source"], "eastmoney")
        self.assertEqual(payload["source_label"], "东方财富·东财行业")
        self.assertFalse(payload["fallback"])
        self.assertEqual(payload["items"][0]["main_net"], 50.0)
        self.assertEqual(len(calls), 1)
        self.assertIn("push2.eastmoney.com", calls[0])
        self.assertIn("fs=m:90+t:2", calls[0])

    async def test_em_silenced_falls_back_to_tencent_shenwan(self):
        calls = []

        async def fake_get(url, referer=None, timeout=10, headers=None):
            calls.append(url)
            if "push2.eastmoney.com" in url:
                raise reg.UpstreamSuppressed("em_sector_flow", "silenced")
            return JsonResp(tx_payload(31, [
                tx_sector_row("pt2", "传媒", "10000"),
                tx_sector_row("pt1", "计算机", "770551.46"),
            ]))

        with patch.object(app, "upstream_get", fake_get):
            payload = await app._compute_sector_flow("industry")
        self.assertEqual(payload["source"], "tencent")
        self.assertEqual(payload["source_label"], "腾讯·申万")
        self.assertTrue(payload["fallback"])
        self.assertIn("≥20万元", payload["caliber"])
        self.assertIn("不可直接比较", payload["caliber"])
        self.assertEqual(payload["total_boards"], 31)
        # 本地按主力净流入降序（腾讯 sort_type 不支持 zljlr）
        self.assertEqual([x["name"] for x in payload["items"]],
                         ["计算机", "传媒"])
        tx_calls = [u for u in calls if "proxy.finance.qq.com" in u]
        self.assertEqual(len(tx_calls), 1)  # 行业 31 个一页取全

    async def test_concept_paginates_all_pages_then_sorts(self):
        offsets = []

        async def fake_get(url, referer=None, timeout=10, headers=None):
            if "push2.eastmoney.com" in url:
                raise RuntimeError("502")
            offset = int(parse_qs(urlparse(url).query)["offset"][0])
            offsets.append(offset)
            # 概念共 450 个 -> 3 页；最大主力放在最后一页，证明取全再排序
            rows = [tx_sector_row(f"pt{offset}", f"概念{offset}", "100")]
            if offset == 400:
                rows.append(tx_sector_row("ptMax", "最大概念", "999999"))
            return JsonResp(tx_payload(450, rows))

        with patch.object(app, "upstream_get", fake_get):
            payload = await app._compute_sector_flow("concept")
        self.assertEqual(sorted(offsets), [0, 200, 400])
        self.assertEqual(payload["source_label"], "腾讯·概念板块")
        self.assertEqual(payload["items"][0]["name"], "最大概念")
        self.assertEqual(payload["total_boards"], 450)

    async def test_both_sources_fail_raises(self):
        async def fake_get(url, referer=None, timeout=10, headers=None):
            raise RuntimeError("down")

        with patch.object(app, "upstream_get", fake_get):
            with self.assertRaises(RuntimeError):
                await app._compute_sector_flow("industry")

    async def test_stock_flow_paginates_and_sorts(self):
        offsets = []

        async def fake_get(url, referer=None, timeout=10, headers=None):
            offset = int(parse_qs(urlparse(url).query)["offset"][0])
            offsets.append(offset)
            rows = [tx_stock_row(f"sh{600000 + offset}", f"股{offset}", "100")]
            if offset == 400:
                rows.append(tx_stock_row("sz300308", "中际旭创", "500000"))
            return JsonResp(tx_payload(450, rows))

        with patch.object(app, "upstream_get", fake_get):
            payload = await app._compute_stock_flow()
        self.assertEqual(sorted(offsets), [0, 200, 400])
        self.assertEqual(payload["source_label"], "腾讯·个股")
        self.assertEqual(payload["items"][0]["name"], "中际旭创")
        self.assertEqual(payload["items"][0]["main_net"], 50.0)

    async def test_page_cap_refuses_truncated_board(self):
        async def fake_get(url, referer=None, timeout=10, headers=None):
            return JsonResp(tx_payload(99999, [tx_sector_row("pt1", "x", "1")]))

        with patch.object(app, "upstream_get", fake_get):
            with self.assertRaises(ValueError):
                await app._compute_sector_flow_tx("concept")


class TestResponseAndFrontend(unittest.TestCase):
    def test_legacy_cache_payload_defaults_to_eastmoney_label(self):
        legacy = {"updated_at": "2026-12-18T00:00:00+00:00",
                  "items": [{"code": "BK1", "name": "半导体"}]}
        out = app._flow_board_response(legacy, stale=True, kind="industry")
        self.assertEqual(out["source"], "eastmoney")
        self.assertEqual(out["source_label"], "东方财富·东财行业")
        self.assertTrue(out["stale"])
        self.assertEqual(out["items"][0]["rank"], 1)

    def test_frontend_wiring_and_caliber_note(self):
        html = (Path(app.BASE_DIR) / "static" / "index.html").read_text(
            encoding="utf-8")
        for needle in ('data-board="stockflow"', "个股资金流",
                       'id="rank-flow-kinds"', 'data-flow-kind="concept"',
                       "/api/rank/sector-flow?kind=", "/api/rank/stock-flow",
                       "data.source_label", "不可直接比较",
                       "rankBoard !== \"flow\""):
            self.assertIn(needle, html)
        # 来源标注在榜单上方 note 区，更新时间行不重复来源
        self.assertIn('note = data.source_label', html)


class TestFlowBoardsPrewarm(unittest.TestCase):
    """2026-12-23：资金流三榜进每小时预热 + 管理页标签/TTL 登记，
    无人打开页面缓存也会更新、双源切换可查。"""

    def test_flow_boards_in_hourly_warm_list(self):
        boards = {key: ttl for key, ttl, _c in app._rank_boards()}
        self.assertEqual(boards["sector_flow"], app.SECTOR_FLOW_TTL)
        self.assertEqual(boards["sector_flow_concept"],
                         app.SECTOR_FLOW_TTL)
        self.assertEqual(boards["stock_flow"], app.STOCK_FLOW_TTL)
        # 原三榜不丢
        for key in ("returns_all", "vol3_top", "qdii_us_v3"):
            self.assertIn(key, boards)

    def test_flow_board_labels_and_ttl_registered(self):
        self.assertEqual(app._BOARD_LABELS["sector_flow"],
                         "板块资金流（行业）")
        self.assertEqual(app._BOARD_LABELS["sector_flow_concept"],
                         "板块资金流（概念）")
        self.assertEqual(app._BOARD_LABELS["stock_flow"], "个股资金流")
        self.assertEqual(app._board_ttl("sector_flow"),
                         app.SECTOR_FLOW_TTL)
        self.assertEqual(app._board_ttl("sector_flow_concept"),
                         app.SECTOR_FLOW_TTL)
        self.assertEqual(app._board_ttl("stock_flow"),
                         app.STOCK_FLOW_TTL)


if __name__ == "__main__":
    unittest.main()
