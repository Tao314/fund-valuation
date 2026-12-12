"""Generate data/etf_flow_seed.json for the 宽基资金 (etf-flow) data layer.

Merges the backtest workspace series (~/etf-backtest/shares.csv + nav.csv,
2022-12-01..2026-12-04) with the daily pull patches for 2026-12-07..12-11
(sse_*.json / sz_*.json / nav_*.json), ETF short names from the SSE/SZSE
official share listings, and CSI300 closes (index300.csv, cross-checked
against Sina daily kline, which also supplies the tail).

Run on the cloud box: ~/etf-backtest/venv/bin/python tools/make_etf_flow_seed.py
"""
import csv, io, json, os, re, zipfile
from collections import defaultdict

import requests

BASE = os.path.expanduser("~/etf-backtest")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data",
                   "etf_flow_seed.json")
SH = ["510300", "510310", "510330", "510050", "510180", "510500", "512500",
      "512100", "560010", "588000", "588080", "510100", "515800", "560050"]
SZ = ["159919", "159845", "159629", "159915", "159977", "159901"]
CODES = SH + SZ
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"}

S, N = defaultdict(dict), defaultdict(dict)
for row in csv.DictReader(open(os.path.join(BASE, "shares.csv"))):
    S[row["date"]][row["code"]] = float(row["shares"])
for row in csv.DictReader(open(os.path.join(BASE, "nav.csv"))):
    N[row["date"]][row["code"]] = float(row["dwjz"])
for fn in ["sse_120708.json", "sse_1209.json", "sse_1210.json", "sse_1211.json"]:
    for ymd, m in json.load(open(os.path.join(BASE, fn))).items():
        d = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
        for c, v in m.items():
            S[d][c] = float(v)
for fn in ["sz_120708.json", "sz_1209.json", "sz_1210.json", "sz_1211.json"]:
    p = os.path.join(BASE, fn)
    if os.path.exists(p):
        for d, m in json.load(open(p)).items():
            for c, v in m.items():
                S[d][c] = float(v)
for fn in ["nav_120708.json", "nav_1209.json", "nav_1210.json", "nav_1211.json"]:
    p = os.path.join(BASE, fn)
    if os.path.exists(p):
        for c, m in json.load(open(p)).items():
            for d, v in m.items():
                N[d][c] = float(v)

dates = sorted(S)
assert all(len(S[d]) == 20 and len(N[d]) == 20 for d in dates), "seed coverage hole"

# --- ETF short names from the exchanges' own share listings (latest day)
names = {}
r = requests.get("https://query.sse.com.cn/commonQuery.do", params={
    "isPagination": "true", "pageHelp.pageSize": "10000", "pageHelp.pageNo": "1",
    "pageHelp.beginPage": "1", "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
    "sqlId": "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L", "STAT_DATE": dates[-1]},
    headers={**UA, "Referer": "https://www.sse.com.cn/"}, timeout=20)
for row in r.json().get("result") or []:
    if row.get("SEC_CODE") in SH:
        names[row["SEC_CODE"]] = row["SEC_NAME"].strip()
r = requests.get("https://www.szse.cn/api/report/ShowReport", params={
    "SHOWTYPE": "xlsx", "CATALOGID": "scsj_fund_jjgm", "TABKEY": "tab1",
    "txtStart": dates[-1], "txtEnd": dates[-1], "jjlb": "ETF", "random": "0.42"},
    headers={**UA, "Referer": "https://www.szse.cn/market/fund/volume/etf/index.html"},
    timeout=30)
sheet = zipfile.ZipFile(io.BytesIO(r.content)).read(
    "xl/worksheets/sheet1.xml").decode("utf-8", "ignore")
for m in re.finditer(r"<row[^>]*>(.*?)</row>", sheet, re.S):
    cells = re.findall(r"<t[^>]*>([^<]*)</t>", m.group(1))
    if len(cells) >= 4 and cells[1].strip() in SZ:
        names[cells[1].strip()] = cells[2].strip()
assert len(names) == 20, f"names incomplete: {names}"

# --- CSI300 closes: index300.csv + Sina daily kline tail (overlap-checked)
idx = {row["date"]: float(row["close"])
       for row in csv.DictReader(open(os.path.join(BASE, "index300.csv")))}
r = requests.get("https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_x=/"
                 "CN_MarketDataService.getKLineData?symbol=sh000300&scale=240"
                 "&ma=no&datalen=1023",
                 headers={**UA, "Referer": "https://finance.sina.com.cn/"}, timeout=20)
arr = json.loads(re.search(r"=\((\[.*\])\);?$", r.text.strip(), re.S).group(1))
sina = {x["day"][:10]: float(x["close"]) for x in arr}
overlap = [d for d in idx if d in sina]
worst = max(abs(idx[d] - sina[d]) for d in overlap)
print(f"hs300 overlap {len(overlap)} days, worst diff {worst}")
assert worst < 0.01
for d, v in sina.items():
    idx.setdefault(d, v)
idx_dates = sorted(d for d in idx if dates[0] <= d <= dates[-1])
missing_idx = [d for d in dates if d not in idx]
print("hs300 seed days", len(idx_dates), idx_dates[0], idx_dates[-1],
      "missing vs basket dates:", missing_idx)

seed = {
    "version": 1,
    "source": "SSE/SZSE official ETF share listings + Eastmoney lsjz NAV "
              "(backtest workspace pull, 2022-12-01..2026-12-11); "
              "CSI300 closes: Sina daily kline (index300.csv cross-checked)",
    "codes": CODES,
    "names": names,
    "dates": dates,
    "shares": {c: [round(S[d][c]) for d in dates] for c in CODES},
    "nav": {c: [N[d][c] for d in dates] for c in CODES},
    "hs300_dates": idx_dates,
    "hs300_close": [idx[d] for d in idx_dates],
}
raw = json.dumps(seed, ensure_ascii=False, separators=(",", ":")).encode()
with open(OUT, "wb") as f:
    f.write(raw)
print(f"wrote {OUT}: {len(raw)} bytes "
      f"days {len(dates)} {dates[0]}..{dates[-1]} names {names}")
