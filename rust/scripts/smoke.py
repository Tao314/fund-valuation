#!/usr/bin/env python3
"""Phase-2 smoke: temp DB + Rust binary, upstream disabled, assert API
shapes incl. full estimates + merged-curve cold path. No prod touch,
zero real upstream calls (FUND_UPSTREAM_ENABLE unset)."""
import json, os, sqlite3, subprocess, time, urllib.request, urllib.error

DB = "/tmp/fund_rs_test.db"
if os.path.exists(DB):
    os.remove(DB)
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
CREATE TABLE user_holdings(id INTEGER PRIMARY KEY, user_id INTEGER, fund_code TEXT);
CREATE TABLE login_log(id INTEGER PRIMARY KEY, user_id INTEGER, created_at TEXT, ip TEXT, success INTEGER);
CREATE TABLE fund_minute_points(fund_code TEXT, ts INTEGER, est_pct REAL,
  PRIMARY KEY(fund_code, ts));
INSERT INTO users VALUES(1,'tester','x','2026-01-01',60,1,NULL,0,0,NULL);
INSERT INTO sessions VALUES('testtoken',1,'2026-01-01',NULL,NULL);
INSERT INTO user_funds(user_id,fund_code,fund_name,created_at) VALUES(1,'004103','合成超长债','2026-01-01');
CREATE TABLE user_categories(user_id INTEGER, name TEXT, sort_order INTEGER DEFAULT 0);
CREATE TABLE nav_cache(fund_code TEXT PRIMARY KEY, nav_date TEXT, dwjz REAL, jzzzl REAL,
  prev_nav_date TEXT, prev_dwjz REAL, prev_jzzzl REAL, fetched_at REAL);
CREATE TABLE holdings_cache(fund_code TEXT PRIMARY KEY, holdings_json TEXT, report_label TEXT,
  report_date TEXT, source TEXT, fetched_at REAL);
CREATE TABLE fund_type_cache(fund_code TEXT PRIMARY KEY, ftype TEXT, fetched_at REAL);
CREATE TABLE fund_benchmark(fund_code TEXT PRIMARY KEY, benchmark TEXT, fund_name TEXT, fetched_at REAL);
CREATE TABLE upstream_state(key TEXT PRIMARY KEY, value TEXT);
""")
now = int(time.time())
c.execute("INSERT INTO nav_cache VALUES('004103','2026-12-23',1.0,0.1,'2026-12-22',0.99,0.2,?)", (now,))
c.execute("INSERT INTO holdings_cache VALUES('004103','[]','2026年三季报','2026-09-30',NULL,?)", (now,))
c.execute("INSERT INTO fund_type_cache VALUES('004103','债券型-长债',?)", (now,))
c.execute("INSERT INTO fund_benchmark VALUES('004103','中债综合指数收益率*100%','合成超长债',?)", (now,))
c.execute("INSERT INTO fund_minute_points VALUES('004103',?,0.25)", (now - 60,))
rows = [{"code": f"{i:06d}", "name": f"f{i}", "date": "2026-12-23", "nav": 1.0,
         "daily": i * 0.1, "w1": None, "m1": 1, "m3": 2, "m6": 3, "y1": i, "ytd": 4}
        for i in range(40)]
import datetime
fetched = datetime.datetime.now(datetime.timezone.utc).isoformat()
c.execute("INSERT INTO rank_cache VALUES('returns_all',?,?)",
          (json.dumps({"rows": rows, "updated_at": "2026-12-24 10:00", "cat": "all"}), fetched))
c.execute("INSERT INTO rank_cache VALUES('sector_flow',?,?)",
          (json.dumps({"updated_at": "2026-12-24 10:07", "kind": "industry",
                       "source": "tencent", "source_label": "腾讯·申万",
                       "caliber": "tx", "fallback": True, "total_boards": 31,
                       "items": [{"name": "银行", "net": 1.2}]}), fetched))
c.commit(); c.close()

env = {**os.environ, "FUND_DB": DB, "STATIC_DIR": "static", "PORT": "18001",
       "FUND_UPSTREAM_ENABLE": "0"}
p = subprocess.Popen(["rust/target/release/fund-valuation-rs"], env=env,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(1.0)
def get(path, cookie=None):
    req = urllib.request.Request("http://127.0.0.1:18001" + path,
                                 headers={"Cookie": cookie} if cookie else {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
try:
    s, d = get("/api/config"); assert s == 200 and d["version"] == "v3.6.0", (s, d)
    s, d = get("/api/rank/returns"); assert s == 401 and d["detail"] == "未登录", (s, d)
    s, d = get("/api/rank/returns?period=1y", "session=testtoken")
    assert s == 200 and d["total"] == 40 and len(d["items"]) == 30, (s, d)
    assert d["items"][0]["code"] == "000039" and d["items"][0]["rank"] == 1, d["items"][0]
    assert d["stale"] is False
    s, d = get("/api/rank/returns?period=bad", "session=testtoken"); assert s == 400, (s, d)
    s, d = get("/api/rank/sector-flow?kind=industry", "session=testtoken")
    assert s == 200 and d["source"] == "tencent" and d["total"] == 1, (s, d)
    s, d = get("/api/rank/stock-flow", "session=testtoken"); assert s == 202 and d["warming"], (s, d)
    s, d = get("/api/history/today", "session=testtoken")
    assert s == 200 and d["series"]["004103"][0][1] == 0.25, (s, d)
    s, d = get("/api/me", "session=testtoken"); assert s == 200 and d["username"] == "tester", (s, d)
    s, d = get("/api/estimates", "session=testtoken")
    assert s == 200 and d["version"] == "v3.6.0" and len(d["funds"]) == 1, (s, d)
    f = d["funds"][0]
    assert f["fund_code"] == "004103" and f["fund_type"] == "债券型-长债", f
    assert f["warming"] is False and "est_change_pct" in f and "sector" in f, f
    assert d["data_flow_ok"] is True and d["age_s"] == 0 and d["stale"] is False, d
    # second poll serves SWR cache
    s, d = get("/api/estimates", "session=testtoken")
    assert s == 200 and d["_stale_cache"] is False, (s, d)
    print("SMOKE OK")
finally:
    p.terminate()
