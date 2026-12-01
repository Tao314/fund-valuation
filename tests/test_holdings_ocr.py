"""Screenshot OCR import for holdings (OCR.space backend).

POST /api/holdings/ocr takes one uploaded screenshot (<= 1MB), sends
it to OCR.space (key from OCRSPACE_API_KEY env only, never in code),
and returns the funds found for the frontend review table — nothing
is created here. The OCR.space call is mocked at the _http_client
boundary (no network in tests); the parse function is unit-tested
directly against four layout fixtures (Alipay-style, broker-style,
plain code+amount list, name-only Alipay list). Name-only
candidates are resolved by exact-name lookup, mocked here.
"""
import asyncio
import sqlite3
from decimal import Decimal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from tests._common import app

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 100

ALIPAY_TEXT = """华夏成长混合 000001
持有金额 12,345.67
持有收益 +1,234.56
易方达蓝筹精选 110011
持有金额 8,000.00
持有收益 -234.50
"""

BROKER_TEXT = """000001 华夏成长混合 持有金额 12,345.67 持有收益 +1,234.56
000002 易方达蓝筹精选 持有金额 8,000.00 持有收益 -234.50
"""

SIMPLE_TEXT = """000001 12,345.67
000002 8,000.00 -234.50
"""

DUP_TEXT = """000001 12,345.67 +100.00
000001 12,345.67 +100.00
000002 8,000.00
"""

NO_AMOUNT_TEXT = """000001 华夏成长混合
000002 8,000.00
"""

PERCENT_TEXT = """000001 华夏成长混合 净值 1.2345 日涨幅 +2.45% 持有金额 12,345.67
"""

ALIPAY_NAME_ONLY_TEXT = """13:00
.!!! 5G G
<
全部产品、
资产（元）
中信保诚稳悦债券C
7,508.55
占比 4.90%
国内
累计收益排序←1←
日收益
持有收益
+33.20
+0.44%
+8.55
占比、
累计收益
-1.31
泰康香港银行指数C
36,349.40
+182.56
占比 23.74%
+0.50%
-659.88
-659.88
浦银周期优选混合C
0.00
清仓
0.00
0.00-2,593.80
易方达科益混合C
24,555.91
占比 16.04%
+646.39 - 9,650.06 - 9,650.06
+2.70%
财通品质甄选混合C
21,610.67
+1,102.44
占比 14.12%
+5.38%
-9,896.87 -12,964.19
管理组合
添加资产
"""


def _mk_user(username, password):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO users(username, password_hash, created_at) "
        "VALUES(?,?,?)",
        (username, app.hash_password(password), "2026-11-26T00:00:00"))
    uid = cur.lastrowid
    conn.commit()
    conn.close()
    return uid


def _login(username, password):
    c = TestClient(app.app)
    r = c.post("/api/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return c


def _seed_holding(uid, code):
    conn = sqlite3.connect(_TMP_DB)
    cur = conn.execute(
        "INSERT INTO user_holdings(user_id, fund_code, buy_date, shares, "
        "cost_amount, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (uid, code, "2026-11-20", "100", "10000",
         "2026-11-26T00:00:00", "2026-11-26T00:00:00"))
    hid = cur.lastrowid
    conn.commit()
    conn.close()
    return hid


class _FakeOcrResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


class _FakeOcrClient:
    """Stands in for _http_client(): records the OCR.space call."""

    def __init__(self, resp=None, exc=None):
        self.resp, self.exc = resp, exc
        self.calls = []

    async def post(self, url, data=None, files=None, timeout=None):
        self.calls.append({"url": url, "data": data, "files": files,
                           "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return self.resp


async def _fake_lookup(name):
    """Stands in for _ocr_lookup_code_by_name(): Tristan's real
    codes for the two known funds, test doubles for the other two."""
    return {"中信保诚稳悦债券C": "004103",
            "泰康香港银行指数C": "006810",
            "易方达科益混合C": "000003",
            "财通品质甄选混合C": "000004"}.get(name)


class _FakeUpstreamResp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _ocr_ok(text):
    return _FakeOcrResp({"ParsedResults": [{"ParsedText": text}],
                         "IsErroredOnProcessing": False, "OCRExitCode": 1})


class OcrHoldingsTestCase(unittest.TestCase):
    def setUp(self):
        global _TMPDIR, _TMP_DB
        _TMPDIR = tempfile.TemporaryDirectory()
        _TMP_DB = Path(_TMPDIR.name) / "test.db"
        patch.object(app, "DB_PATH", _TMP_DB).start()
        app.init_db()
        self.uid_a = _mk_user("alice", "password1")
        self.uid_b = _mk_user("bob", "password2")
        self.ca = _login("alice", "password1")
        self.cb = _login("bob", "password2")
        # The OCR key is a module attribute in tests (env in prod).
        patch.object(app, "OCRSPACE_API_KEY", "test-key").start()

    def tearDown(self):
        patch.stopall()
        _TMPDIR.cleanup()

    def _post_ocr(self, client=None, files=None):
        c = client or self.ca
        return c.post("/api/holdings/ocr",
                      files=files or {"file": ("shot.png", PNG, "image/png")})

    def _mock_ocr(self, fake):
        return patch.object(app, "_http_client", lambda: fake)

    # -- parse: layout fixtures --------------------------------------
    def test_parse_alipay_style(self):
        funds, ignored, named = app._parse_ocr_holdings(ALIPAY_TEXT)
        self.assertEqual(ignored, 0)
        self.assertEqual(named, [])
        self.assertEqual(funds, [
            {"fund_code": "000001", "name": "华夏成长混合",
             "amount": "12345.67", "profit": "1234.56"},
            {"fund_code": "110011", "name": "易方达蓝筹精选",
             "amount": "8000", "profit": "-234.5"},
        ])

    def test_parse_broker_style(self):
        funds, ignored, named = app._parse_ocr_holdings(BROKER_TEXT)
        self.assertEqual(ignored, 0)
        self.assertEqual(named, [])
        self.assertEqual(funds, [
            {"fund_code": "000001", "name": "华夏成长混合",
             "amount": "12345.67", "profit": "1234.56"},
            {"fund_code": "000002", "name": "易方达蓝筹精选",
             "amount": "8000", "profit": "-234.5"},
        ])

    def test_parse_simple_list(self):
        funds, ignored, named = app._parse_ocr_holdings(SIMPLE_TEXT)
        self.assertEqual(ignored, 0)
        self.assertEqual(named, [])
        self.assertEqual(funds, [
            {"fund_code": "000001", "name": "",
             "amount": "12345.67", "profit": "0"},
            {"fund_code": "000002", "name": "",
             "amount": "8000", "profit": "-234.5"},
        ])

    def test_parse_duplicate_code_kept_once(self):
        funds, ignored, named = app._parse_ocr_holdings(DUP_TEXT)
        self.assertEqual(ignored, 1)
        self.assertEqual([f["fund_code"] for f in funds],
                         ["000001", "000002"])

    def test_parse_code_without_amount_ignored(self):
        funds, ignored, named = app._parse_ocr_holdings(NO_AMOUNT_TEXT)
        self.assertEqual(ignored, 1)
        self.assertEqual([f["fund_code"] for f in funds], ["000002"])

    def test_parse_ignores_nav_and_percent(self):
        # 1.2345 (NAV, 4 decimals) and +2.45% (percentage) are not
        # amounts; the name keeps its digits (沪深300-style names).
        funds, ignored, named = app._parse_ocr_holdings(PERCENT_TEXT)
        self.assertEqual(ignored, 0)
        self.assertEqual(funds, [
            {"fund_code": "000001", "name": "华夏成长混合",
             "amount": "12345.67", "profit": "0"},
        ])
        self.assertEqual(
            app._ocr_name("华夏沪深300ETF联接 000001 持有金额 12,345.67"),
            "华夏沪深300ETF联接")

    def test_parse_empty_text(self):
        self.assertEqual(app._parse_ocr_holdings(""), ([], 0, []))
        self.assertEqual(app._parse_ocr_holdings("今天天气不错"), ([], 0, []))

    def test_parse_alipay_name_only(self):
        # Tristan's real Alipay screenshot: names only, no codes.
        # The 浦银 line is a cleared position (amount 0) -> ignored.
        funds, ignored, named = app._parse_ocr_holdings(ALIPAY_NAME_ONLY_TEXT)
        self.assertEqual(funds, [])
        self.assertEqual(ignored, 1)
        self.assertEqual(named, [
            {"name": "中信保诚稳悦债券C", "amount": "7508.55", "profit": "8.55"},
            {"name": "泰康香港银行指数C", "amount": "36349.4", "profit": "-659.88"},
            {"name": "易方达科益混合C", "amount": "24555.91", "profit": "-9650.06"},
            {"name": "财通品质甄选混合C", "amount": "21610.67", "profit": "-9896.87"},
        ])

    def test_parse_zero_amount_cleared(self):
        funds, ignored, named = app._parse_ocr_holdings(
            "浦银周期优选混合C\n0.00\n清仓\n0.00\n0.00-2,593.80\n")
        self.assertEqual((funds, ignored, named), ([], 1, []))

    def test_ocr_amounts_jammed_and_detached_signs(self):
        # OCR jams two columns ("0.00-2,593.80") and detaches signs
        # ("- 9,650.06"); both must keep the second number signed.
        self.assertEqual(
            app._ocr_amounts("0.00-2,593.80"),
            [(False, Decimal("0")), (True, Decimal("-2593.80"))])
        self.assertEqual(
            app._ocr_amounts("+646.39 - 9,650.06 - 9,650.06"),
            [(True, Decimal("646.39")), (True, Decimal("-9650.06")),
             (True, Decimal("-9650.06"))])

    def test_looks_like_image(self):
        self.assertTrue(app._looks_like_image(PNG))
        self.assertTrue(app._looks_like_image(JPG))
        self.assertTrue(app._looks_like_image(b"GIF89a" + b"\x00" * 10))
        self.assertFalse(app._looks_like_image(b"not an image"))
        self.assertFalse(app._looks_like_image(b""))

    # -- endpoint: success -------------------------------------------
    def test_ocr_success_marks_existing_holdings(self):
        _seed_holding(self.uid_a, "000001")
        fake = _FakeOcrClient(resp=_ocr_ok(ALIPAY_TEXT))
        with self._mock_ocr(fake):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["ignored"], 0)
        self.assertEqual(body["funds"], [
            {"fund_code": "000001", "name": "华夏成长混合",
             "amount": "12345.67", "profit": "1234.56", "has_holdings": True},
            {"fund_code": "110011", "name": "易方达蓝筹精选",
             "amount": "8000", "profit": "-234.5", "has_holdings": False},
        ])
        # The OCR.space call itself: URL, key, language, engine.
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["url"], app.OCRSPACE_API_URL)
        self.assertEqual(call["data"]["apikey"], "test-key")
        self.assertEqual(call["data"]["language"], "chs")
        self.assertEqual(call["data"]["OCREngine"], "2")
        self.assertEqual(call["files"]["file"][0], "shot.png")

    def test_ocr_other_users_holdings_not_flagged(self):
        _seed_holding(self.uid_b, "000001")
        fake = _FakeOcrClient(resp=_ocr_ok(ALIPAY_TEXT))
        with self._mock_ocr(fake):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(r.json()["funds"][0]["has_holdings"])

    def test_ocr_no_funds_returns_empty_list(self):
        fake = _FakeOcrClient(resp=_ocr_ok("今天天气不错，没有基金"))
        with self._mock_ocr(fake):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json(), {"funds": [], "ignored": 0, "ignored_names": []})

    # -- endpoint: name-only screenshots -------------------------------
    def test_ocr_name_only_lookup(self):
        fake = _FakeOcrClient(resp=_ocr_ok(ALIPAY_NAME_ONLY_TEXT))
        with self._mock_ocr(fake), patch.object(
                app, "_ocr_lookup_code_by_name", _fake_lookup):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["ignored"], 1)
        self.assertEqual(body["ignored_names"], [])
        self.assertEqual(body["funds"], [
            {"fund_code": "004103", "name": "中信保诚稳悦债券C",
             "amount": "7508.55", "profit": "8.55", "has_holdings": False},
            {"fund_code": "006810", "name": "泰康香港银行指数C",
             "amount": "36349.4", "profit": "-659.88", "has_holdings": False},
            {"fund_code": "000003", "name": "易方达科益混合C",
             "amount": "24555.91", "profit": "-9650.06", "has_holdings": False},
            {"fund_code": "000004", "name": "财通品质甄选混合C",
             "amount": "21610.67", "profit": "-9896.87", "has_holdings": False},
        ])

    def test_ocr_name_lookup_unmatched_listed(self):
        async def _lookup_none(name):
            return None
        fake = _FakeOcrClient(resp=_ocr_ok(ALIPAY_NAME_ONLY_TEXT))
        with self._mock_ocr(fake), patch.object(
                app, "_ocr_lookup_code_by_name", _lookup_none):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["funds"], [])
        self.assertEqual(body["ignored_names"], [
            "中信保诚稳悦债券C", "泰康香港银行指数C",
            "易方达科益混合C", "财通品质甄选混合C"])

    # -- name lookup ---------------------------------------------------
    def test_lookup_code_by_name_exact_match(self):
        async def _fake_upstream(url, *a, **k):
            return _FakeUpstreamResp({"Datas": [
                {"CODE": "004103", "NAME": "中信保诚稳悦债券C",
                 "CATEGORY": 700},
                {"CODE": "600000", "NAME": "浦发银行", "CATEGORY": 100},
            ]})
        with patch.object(app, "upstream_get", _fake_upstream):
            self.assertEqual(asyncio.run(app._ocr_lookup_code_by_name(
                "中信保诚稳悦债券C")), "004103")
            # Exact-name stock entry is not a fund.
            self.assertIsNone(asyncio.run(
                app._ocr_lookup_code_by_name("浦发银行")))
            self.assertIsNone(asyncio.run(
                app._ocr_lookup_code_by_name("不存在的基金")))

    def test_lookup_code_by_name_upstream_error_none(self):
        async def _boom(url, *a, **k):
            raise RuntimeError("down")
        with patch.object(app, "upstream_get", _boom):
            self.assertIsNone(asyncio.run(
                app._ocr_lookup_code_by_name("中信保诚稳悦债券C")))

    # -- endpoint: errors --------------------------------------------
    def test_ocr_missing_key_503(self):
        with patch.object(app, "OCRSPACE_API_KEY", ""):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 503, r.text)
        self.assertIn("未配置", r.text)

    def test_ocr_upstream_error_502(self):
        fake = _FakeOcrClient(resp=_FakeOcrResp(
            {"ParsedResults": [], "IsErroredOnProcessing": True,
             "ErrorMessage": ["boom"], "OCRExitCode": 0}))
        with self._mock_ocr(fake):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 502, r.text)

    def test_ocr_http_status_502(self):
        fake = _FakeOcrClient(resp=_FakeOcrResp({}, status=500))
        with self._mock_ocr(fake):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 502, r.text)

    def test_ocr_timeout_502(self):
        fake = _FakeOcrClient(exc=httpx.ConnectTimeout("boom"))
        with self._mock_ocr(fake):
            r = self._post_ocr()
        self.assertEqual(r.status_code, 502, r.text)

    def test_ocr_empty_file_400(self):
        r = self._post_ocr(files={"file": ("shot.png", b"", "image/png")})
        self.assertEqual(r.status_code, 400, r.text)

    def test_ocr_oversized_400(self):
        big = PNG + b"\x00" * (1024 * 1024)
        r = self._post_ocr(files={"file": ("shot.png", big, "image/png")})
        self.assertEqual(r.status_code, 400, r.text)

    def test_ocr_non_image_400(self):
        r = self._post_ocr(
            files={"file": ("shot.txt", b"not an image", "text/plain")})
        self.assertEqual(r.status_code, 400, r.text)

    def test_ocr_requires_login_401(self):
        anon = TestClient(app.app)
        r = self._post_ocr(client=anon)
        self.assertEqual(r.status_code, 401, r.text)


if __name__ == "__main__":
    unittest.main()
