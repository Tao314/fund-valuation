#!/usr/bin/env python3
"""Phase-3 block-3 smoke: remaining 17 endpoints on a temp DB,
write on, BG off, upstream off (zero real upstream). OCR key is a
dummy value only to exercise validation order; upstream disabled
means the OCR call itself fails closed with 502."""
import datetime, gzip, io, json, os, shutil, sqlite3, subprocess, time
import urllib.request, urllib.error

ROOT = "/tmp/fund_rs_b3"
shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(ROOT)
DB = ROOT + "/fund.db"
c = sqlite3.connect(DB)
c.executescript("""
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT,
  created_at TEXT, refresh_seconds INTEGER DEFAULT 60, is_admin INTEGER DEFAULT 0,
  email TEXT, total_online_seconds INTEGER DEFAULT 0, is_disabled INTEGER DEFAULT 0,
  last_active_at TEXT);
CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id INTEGER, created_at TEXT,
  last_seen_at TEXT, last_ip TEXT);
CREATE TABLE rank_cache(key TEXT PRIMARY KEY, payload TEXT, fetched_at TEXT);
CREATE TABLE user_funds(id INTEGER PRIMARY KEY, user_id INTEGER, fund_code TEXT,
  fund_name TEXT, sort_order INTEGER DEFAULT 0, created_at TEXT, category TEXT DEFAULT '');
CREATE TABLE user_holdings(id INTEGER PRIMARY KEY, user_id INTEGER, fund_code TEXT,
  amount REAL, profit REAL, category TEXT DEFAULT '');
CREATE TABLE user_categories(user_id INTEGER, name TEXT, sort_order INTEGER DEFAULT 0);
CREATE TABLE login_log(id INTEGER PRIMARY KEY, user_id INTEGER, created_at TEXT, ip TEXT, success INTEGER);
CREATE TABLE nav_cache(fund_code TEXT PRIMARY KEY, nav_date TEXT, dwjz REAL, jzzzl REAL,
  prev_nav_date TEXT, prev_dwjz REAL, prev_jzzzl REAL, fetched_at REAL);
CREATE TABLE holdings_cache(fund_code TEXT PRIMARY KEY, holdings_json TEXT, report_label TEXT,
  report_date TEXT, source TEXT, fetched_at REAL);
CREATE TABLE fund_type_cache(fund_code TEXT PRIMARY KEY, ftype TEXT, fetched_at REAL);
CREATE TABLE fund_benchmark(fund_code TEXT PRIMARY KEY, benchmark TEXT, fund_name TEXT, fetched_at REAL);
CREATE TABLE upstream_state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE fund_beta(fund_code TEXT PRIMARY KEY, alpha REAL, beta REAL, n INTEGER,
  mae_raw REAL, mae_cal REAL, updated_at REAL);
CREATE TABLE fund_nav_history(fund_code TEXT, date TEXT, nav REAL, change_pct REAL,
  div REAL, fetched_at REAL, PRIMARY KEY(fund_code, date));
CREATE TABLE barometer_daily(date TEXT PRIMARY KEY, composite REAL, baoma REAL,
  xiaobai REAL, sanhu REAL, channels TEXT, coverage REAL, confidence REAL,
  sample_posts INTEGER, source_count INTEGER, signals TEXT,
  method_version TEXT, detail TEXT, updated_at TEXT);
INSERT INTO users VALUES(1,'tester','x','2026-01-01',60,1,NULL,0,0,NULL);
INSERT INTO sessions VALUES('testtoken',1,'2026-01-01',NULL,NULL);
INSERT INTO user_funds(user_id,fund_code,fund_name,created_at)
  VALUES(1,'000001','测试股票基金','2026-01-01');
INSERT INTO fund_beta VALUES('000001',0.01,1.0,60,2.0,1.5,1766000000);
""")
now = int(time.time())
c.execute("INSERT INTO nav_cache VALUES('000001','2026-12-23',1.0,0.1,'2026-12-22',0.99,0.2,?)", (now,))
c.execute("INSERT INTO holdings_cache VALUES('000001',?,'2026年三季报','2026-09-30',NULL,?)",
          (json.dumps([{"code": "600519", "name": "茅台", "weight": 90.0}]), now))
c.execute("INSERT INTO fund_type_cache VALUES('000001','股票型',?)", (now,))
for i in range(30):
    d = (datetime.date(2026, 12, 23) - datetime.timedelta(days=i)).isoformat()
    c.execute("INSERT INTO fund_nav_history VALUES('000001',?,1.0,0.1,0.0,?)", (d, now))
fetched = datetime.datetime.now(datetime.timezone.utc).isoformat()
c.execute("INSERT INTO rank_cache VALUES('sector_flow',?,?)",
          (json.dumps({"updated_at": "x", "kind": "industry", "source": "tencent",
                       "items": [{"name": "银行", "net": 1.2},
                                 {"name": "医药", "net": 0.5}]}), fetched))
c.commit(); c.close()

env = {**os.environ, "FUND_DB": DB, "STATIC_DIR": "static", "PORT": "18004",
       "FUND_UPSTREAM_ENABLE": "0", "FUND_WRITE_ENABLE": "1",
       "FUND_BG_ENABLE": "0", "OCRSPACE_API_KEY": "dummy-smoke-only"}
p = subprocess.Popen(["rust/target/release/fund-valuation-rs"], env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
time.sleep(1.2)
CK = {"Cookie": "session=testtoken"}

def call(method, path, body=None, headers=None, raw=False):
    data = body if isinstance(body, bytes) else (
        json.dumps(body).encode() if body is not None else None)
    h = dict(CK); h.update(headers or {})
    if data and not raw:
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request("http://127.0.0.1:18004" + path,
                                 data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            b = r.read()
            return r.status, (b if raw else json.loads(b or b"{}")), r.headers
    except urllib.error.HTTPError as e:
        b = e.read()
        return e.code, (b if raw else json.loads(b or b"{}")), e.headers

def multipart(field, filename, data, ctype="application/octet-stream"):
    boundary = "----smokeboundary"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; "
            f"name=\"{field}\"; filename=\"{filename}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n").encode() + data + \
           f"\r\n--{boundary}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}

try:
    # auth gates
    req = urllib.request.Request("http://127.0.0.1:18004/api/market/us")
    try:
        urllib.request.urlopen(req); assert False
    except urllib.error.HTTPError as e:
        assert e.code == 401, e.code
    # backups: create/list/download/latest/upload/restore
    s, d, _ = call("GET", "/api/admin/backups"); assert s == 200 and d["backups"] == [], (s, d)
    s, d, _ = call("GET", "/api/backup/download?latest=1"); assert s == 404, (s, d)
    s, d, _ = call("POST", "/api/admin/backups", {})
    assert s == 200 and d["ok"] and d["backup"]["name"].endswith(".db.gz"), (s, d)
    name = d["backup"]["name"]
    s, d, _ = call("GET", "/api/admin/backups")
    assert s == 200 and len(d["backups"]) == 1 and d["backups"][0]["kind"] == "manual", (s, d)
    s, raw, h = call("GET", f"/api/admin/backups/{name}/download", raw=True)
    assert s == 200 and raw[:2] == b"\x1f\x8b", (s, raw[:8])
    assert gzip.decompress(raw)[:15] == b"SQLite format 3"
    s, raw, h = call("GET", "/api/backup/download?latest=1", raw=True)
    assert s == 200 and "gzip" in h.get("Content-Type", ""), (s, h.get("Content-Type"))
    s, d, _ = call("GET", "/api/backup/download?latest=0"); assert s == 400, (s, d)
    s, d, _ = call("GET", "/api/admin/backups/evil.db.gz/download"); assert s == 400, (s, d)
    body, mh = multipart("file", "x.db.gz", raw)
    s, d, _ = call("POST", "/api/admin/backups/upload", body, mh, raw=False)
    assert s == 200 and d["backup"]["kind"] == "upload", (s, d)
    body, mh = multipart("file", "x.txt", raw)
    s, d, _ = call("POST", "/api/admin/backups/upload", body, mh)
    assert s == 400, (s, d)
    s, d, _ = call("POST", f"/api/admin/backups/{name}/restore", {"confirm": "no"})
    assert s == 400, (s, d)
    s, d, _ = call("POST", f"/api/admin/backups/{name}/restore", {"confirm": "RESTORE"})
    assert s == 200 and d["restored"] == name and d["pre_restore_backup"], (s, d)
    # drift
    s, d, _ = call("GET", "/api/admin/drift")
    assert s == 200 and d["total"] == 1 and d["over_count"] == 1, (s, d)
    assert d["funds"][0]["mae"] == 1.5 and d["funds"][0]["status"] == "over", d
    s, d, _ = call("GET", "/api/admin/drift?threshold=99"); assert s == 400, (s, d)
    # search: empty + fallback (upstream off)
    s, d, _ = call("GET", "/api/search?q="); assert s == 200 and d["results"] == [], (s, d)
    s, d, _ = call("GET", "/api/search"); assert s == 422 and d["detail"][0]["type"] == "missing" and d["detail"][0]["loc"] == ["query", "q"], (s, d)
    s, d, _ = call("GET", "/api/search?q=000001")
    assert s == 200 and d.get("fallback") is True, (s, d)
    # OCR validation (dummy key, upstream off -> 502 on valid image)
    body, mh = multipart("file", "a.png", b"")
    s, d, _ = call("POST", "/api/holdings/ocr", body, mh); assert s == 400, (s, d)
    body, mh = multipart("file", "a.png", b"notanimage")
    s, d, _ = call("POST", "/api/holdings/ocr", body, mh); assert s == 400, (s, d)
    body, mh = multipart("file", "a.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, "image/png")
    s, d, _ = call("POST", "/api/holdings/ocr", body, mh); assert s == 502, (s, d)
    # fund detail (seeded nav history -> not warming)
    s, d, _ = call("GET", "/api/fund/000001")
    assert s == 200 and d["fund_code"] == "000001" and d["warming"] is False, (s, d)
    assert len(d["nav_history"]) == 30 and "adj_nav" in d["nav_history"][0], d["nav_history"][:1]
    assert d["fund_type"] == "股票型" and "est_change_pct" in d, d
    s, d, _ = call("GET", "/api/fund/123"); assert s == 400, (s, d)
    # sector overview + watch
    s, d, _ = call("GET", "/api/market/sector-overview")
    assert s == 200 and d["total"] >= 30 and "items" in d, (s, str(d)[:200])
    tid = d["items"][0]["theme_id"]
    s, d, _ = call("POST", "/api/market/sector-watch", {"theme_id": tid})
    assert s == 200 and d["watched"] is True, (s, d)
    s, d, _ = call("POST", "/api/market/sector-watch", {"theme_id": "nope"})
    assert s == 404, (s, d)
    s, d, _ = call("DELETE", f"/api/market/sector-watch?theme_id={tid}")
    assert s == 200 and d["watched"] is False, (s, d)
    s, d, _ = call("GET", "/api/market/sector-overview?sort=bad")
    assert s == 400, (s, d)
    # market us/cn/etf/barometer shapes (seed files, upstream off)
    s, d, _ = call("GET", "/api/market/us")
    assert s == 200 and "vxn" in d and "band" in d, (s, str(d)[:200])
    s, d, _ = call("GET", "/api/market/cn")
    assert s == 200 and "as_of" in d, (s, str(d)[:200])
    s, d, _ = call("GET", "/api/market/etf-flow")
    assert s == 200 and "series30" in d and "same_progress" in d, (s, str(d)[:200])
    s, d, _ = call("GET", "/api/market/barometer")
    assert s == 200 and d["status"] in ("empty", "pending", "ok"), (s, d)
    assert d["latest"] is None and d["history"] == [], d
    # boards: flow rank field + warming for missing board
    s, d, _ = call("GET", "/api/rank/sector-flow?kind=industry")
    assert s == 200 and d["items"][0]["rank"] == 1 and d["items"][1]["rank"] == 2, (s, d)
    s, d, _ = call("GET", "/api/rank/returns?period=1y")
    assert s == 202 and d["warming"] and d["eta_seconds"] >= 10, (s, d)
    print("SMOKE BLOCK3 OK")
finally:
    p.terminate()
    err = p.stderr.read().decode(errors="replace") if p.stderr else ""
    assert "panic" not in err, err[-2000:]
