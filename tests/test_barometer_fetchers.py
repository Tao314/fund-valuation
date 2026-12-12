"""晴雨表四渠道 fetcher 的 HTTP 边界测试（2026-12-12 补）。

只打桩 request_text/request_json/ths_get_json 这一层 HTTP，fetch 逻辑
（解析、分页、过滤、错误路径）真跑。起因：移植拆模块漏了
scoring_trading_days/THS_CURSOR_PAGE_LIMIT/TAOGUBA_PAGE_SIZE 三个名字，
此前测试打桩层级太高（整层 fetch_source/build_snapshot），308 源在
生产全灭才暴露。此文件保证四平台路径至少各真跑一遍。
固定 NOW=2026-12-11 周五 16:40（交易日收盘后），评分三日为
12-11/12-10/12-09。
"""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from barometer import common, fetchers

CN_TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 11, 16, 40, tzinfo=CN_TZ)


class FetcherCase(unittest.TestCase):
    def setUp(self):
        self._old_now = common.NOW
        common.set_now(NOW)
        self._old_bids = dict(fetchers.SINA_BIDS)
        self._old_ths = dict(fetchers.THS_CONFIG)
        fetchers.SINA_BIDS.clear()
        fetchers.THS_CONFIG.clear()
        patcher = patch.object(fetchers.time, "sleep", lambda *_: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        common.set_now(self._old_now)
        fetchers.SINA_BIDS.clear()
        fetchers.SINA_BIDS.update(self._old_bids)
        fetchers.THS_CONFIG.clear()
        fetchers.THS_CONFIG.update(self._old_ths)


def _em_row(i, when):
    return {
        "post_type": 0,
        "user_nickname": f"股友{i}",
        "user_id": f"u{i}",
        "post_title": f"今天大盘走势怎么看大家聊聊第{i}帖",
        "post_publish_time": when,
        "post_id": f"em{i}",
        "post_comment_count": 3,
        "post_click_count": 100,
    }


class TestEastmoneyFetcher(FetcherCase):
    SPEC = {"key": "eastmoney:zssh000001", "platform": "eastmoney",
            "code": "zssh000001", "name": "上证指数吧"}

    def test_parses_posts_and_stops_at_third_day(self):
        # 尾部至少 3 条到达第三日才算 reached（防置顶旧帖误停分页）。
        payload = {"me": "操作成功", "count": 5, "re": [
            _em_row(1, "2026-12-11 15:00:00"),
            _em_row(2, "2026-12-10 15:00:00"),
            _em_row(3, "2026-12-09 15:00:00"),
            _em_row(4, "2026-12-09 14:00:00"),
            _em_row(5, "2026-12-09 13:00:00"),
        ]}
        with patch.object(fetchers, "request_json", return_value=payload) as mock:
            result = fetchers.fetch_eastmoney(self.SPEC)
        self.assertEqual(mock.call_count, 1)
        self.assertEqual(result["platform"], "eastmoney")
        self.assertEqual(len(result["posts"]), 5)
        self.assertEqual(result["coverageStatus"], "third_trading_day_reached")
        self.assertTrue(result["thirdTradingDayReached"])

    def test_paginates_full_page(self):
        page1 = {"me": "操作成功", "count": 150,
                 "re": [_em_row(i, "2026-12-11 15:00:00") for i in range(100)]}
        page2 = {"me": "操作成功", "count": 150,
                 "re": [_em_row(1000, "2026-12-09 15:00:00")]}
        with patch.object(fetchers, "request_json",
                          side_effect=[page1, page2]) as mock:
            result = fetchers.fetch_eastmoney(self.SPEC)
        self.assertEqual(mock.call_count, 2)
        self.assertIn("p=2", mock.call_args_list[1].args[0])
        self.assertEqual(result["pageCount"], 2)
        self.assertEqual(len(result["posts"]), 101)

    def test_api_and_html_fallback_failure_raises_runtime_error(self):
        with patch.object(fetchers, "request_json",
                          side_effect=RuntimeError("接口挂了")), \
                patch.object(fetchers, "request_text",
                             return_value="<html>身份核实</html>"):
            with self.assertRaises(RuntimeError):
                fetchers.fetch_eastmoney(self.SPEC)


def _sina_row(i, when):
    return {
        "tid": f"s{i}",
        "title": f"茅台今天走势如何大家说说第{i}帖",
        "timestamp": when,
        "reply": 2, "views": 50, "like": 1,
        "user": {"uid": f"su{i}", "nick": f"新浪股友{i}", "verified": False},
    }


class TestSinaFetcher(FetcherCase):
    SPEC = {"key": "sina:600519", "platform": "sina",
            "code": "600519", "name": "贵州茅台"}

    def test_discovers_bid_then_parses_posts(self):
        payload = {"data": {"threads": [
            _sina_row(1, "2026-12-11 15:00:00"),
            _sina_row(2, "2026-12-10 15:00:00"),
        ]}}
        with patch.object(fetchers, "request_text",
                          return_value='{"bid": 4567}') as text_mock, \
                patch.object(fetchers, "request_json",
                             return_value=payload) as json_mock:
            result = fetchers.fetch_sina(self.SPEC)
        text_mock.assert_called_once()
        self.assertIn("bid=4567", json_mock.call_args.args[0])
        self.assertEqual(len(result["posts"]), 2)
        self.assertEqual(result["posts"][0]["platform"], "sina")
        self.assertEqual(result["coverageStatus"],
                         "source_exhausted_before_third_trading_day")

    def test_cursor_pagination(self):
        fetchers.SINA_BIDS["600519"] = "4567"
        page1 = {"data": {"threads": [
            _sina_row(i, "2026-12-11 15:00:00") for i in range(50)]}}
        page2 = {"data": {"threads": [_sina_row(999, "2026-12-09 15:00:00")]}}
        with patch.object(fetchers, "request_json",
                          side_effect=[page1, page2]) as mock:
            result = fetchers.fetch_sina(self.SPEC)
        self.assertEqual(mock.call_count, 2)
        self.assertIn("relate_tid=s49", mock.call_args_list[1].args[0])
        self.assertEqual(result["coverageStatus"], "third_trading_day_reached")
        self.assertEqual(len(result["posts"]), 51)

    def test_malformed_payload_raises_runtime_error(self):
        fetchers.SINA_BIDS["600519"] = "4567"
        with patch.object(fetchers, "request_json",
                          return_value={"data": {"threads": "oops"}}):
            with self.assertRaises(RuntimeError):
                fetchers.fetch_sina(self.SPEC)


def _ths_feed_row(rid, author_id):
    return {
        "info": {"id": rid, "state": "passAudit", "type": "post",
                 "community_biz_type": 1, "ctime": "2026-12-11 15:00:00"},
        "author": {"id": author_id, "name": f"同花顺股友{author_id}"},
        "stat": {"comment_num": 1, "forward_num": 0, "like_num": 2},
        "title": {"content": "半导体板块今天还能追吗大家聊聊"},
        "abstract": {"content": "量能放大了有点犹豫"},
        "tags": [{"type": "stock"}],
        "comment": {"comments": [{
            "id": f"{rid}c1", "tag": "ordinary", "uid": f"{author_id}x",
            "nickname": "评论员甲", "content": "我先观望两天再说吧",
            "ctime": "2026-12-11 15:10:00",
        }]},
    }


class TestThsFetcher(FetcherCase):
    SPEC = {"key": "ths:sector:semi:885961", "platform": "ths",
            "code": "885961", "name": "半导体", "marketId": 48,
            "preferScene": True}

    def test_discovers_scene_and_parses_post_and_comment(self):
        def fake_get(path):
            if "/forum/v2/index" in path:
                return {"data": {"function_configs": {"related_scenes": [
                    {"scene_code": "300001", "scene_market": 33,
                     "scene_name": "芯片概念", "talk_num": 10}]}}}
            code = parse_qs(urlparse(path).query)["code"][0]
            return {"status_code": 0, "data": {
                "feed": [_ths_feed_row(f"ths{code}", f"a{code}")],
                "has_more": False, "last_score": None}}

        with patch.object(fetchers, "ths_get_json", side_effect=fake_get):
            result = fetchers.fetch_ths(self.SPEC)
        self.assertEqual(result["platform"], "ths")
        self.assertEqual(result["ordinaryPostCount"], 2)  # 概念 + 关联场景
        self.assertEqual(result["relatedScenePostCount"], 1)
        self.assertEqual(result["ordinaryCommentCount"], 2)
        self.assertEqual(len(result["posts"]), 4)
        self.assertEqual(result["discoveryStatus"],
                         "metadata_with_related_scenes")

    def test_cursor_page_limit_is_one(self):
        # THS_CURSOR_PAGE_LIMIT 原值 1：has_more 也只读一页（漏迁回归）。
        payload = {"status_code": 0, "data": {
            "feed": [_ths_feed_row("ths1", "a1")],
            "has_more": True, "last_score": 12345}}
        with patch.object(fetchers, "ths_get_json",
                          return_value=payload) as mock:
            rows, pages, has_more, _ = fetchers.fetch_ths_hot_pages("885961", 48)
        self.assertEqual(mock.call_count, 1)
        self.assertEqual(pages, 1)
        self.assertTrue(has_more)
        self.assertEqual(len(rows), 1)

    def test_error_status_raises_runtime_error(self):
        with patch.object(fetchers, "ths_get_json",
                          return_value={"status_code": 1,
                                        "status_msg": "社区读取失败"}):
            with self.assertRaises(RuntimeError):
                fetchers.fetch_ths_hot_pages("885961", 48)


def _tgb_row(i, when):
    return {
        "actionDate": when, "userName": f"淘股友{i}", "userID": f"tu{i}",
        "rID": f"t{i}", "subject": "今天这票怎么看", "body": f"量价配合还不错第{i}帖",
        "auth": 0, "deleteFlag": "N", "userTitle": {},
        "replyNum": 1, "viewNum": 80, "usefulNum": 0, "rType": "T",
    }


class TestTaogubaFetcher(FetcherCase):
    SPEC = {"key": "taoguba:600519", "platform": "taoguba",
            "code": "600519", "name": "贵州茅台"}

    def test_parses_embedded_rows_and_cap(self):
        rows = [_tgb_row(i, "2026-12-11 15:00:00") for i in range(20)]
        page = ("<script>var coolAttr = " + json.dumps(rows, ensure_ascii=False)
                + "; var tempFeedID = 1;</script>")
        with patch.object(fetchers, "request_text", return_value=page):
            result = fetchers.fetch_taoguba(self.SPEC)
        self.assertEqual(result["platform"], "taoguba")
        self.assertEqual(len(result["posts"]), 20)
        # TAOGUBA_PAGE_SIZE 原值 20：满页即 cap_hit（漏迁回归）。
        self.assertTrue(result["capHit"])
        self.assertEqual(result["coverageStatus"],
                         "anonymous_page_cap_lower_bound")

    def test_missing_embedded_data_raises_runtime_error(self):
        with patch.object(fetchers, "request_text",
                          return_value="<html>没有数据</html>"):
            with self.assertRaises(RuntimeError):
                fetchers.fetch_taoguba(self.SPEC)


class TestFetchSourceDispatch(FetcherCase):
    def test_unknown_platform_raises_runtime_error(self):
        with self.assertRaises(RuntimeError):
            fetchers.fetch_source({"key": "x:1", "platform": "nope",
                                   "code": "1", "name": "x"})


if __name__ == "__main__":
    unittest.main()
