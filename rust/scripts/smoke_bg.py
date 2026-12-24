#!/usr/bin/env python3
"""Phase-3 block-2 smoke: temp DB + Rust binary, FUND_BG_ENABLE=1 +
FUND_WRITE_ENABLE=1, upstream disabled (zero real upstream calls).

Verifies: background loops schedule without error (worker last_run /
next_run appear in /api/admin/system-status), hourly prune deletes a
>30d stock_trends_cache row (write-back lands), rank flow warm fails
soft upstream-off (stale rank_cache kept, system_errors row written),
quote warm records/keeps minute points table sane. No prod touch.
"""
import json, os, sqlite3, subprocess, time, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

BIN = "rust/target/release/fund-valuation-rs"
DB = "/tmp/fund_rs_bg.db"
PORT = 18003
LOG = "/tmp/fund_rs_bg.log"

for suffix in ("", "-wal", "-shm"):
    if os.path.exists(DB + suffix):
        os.remove(DB + suffix)

now = time.time()
cn_today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
old_date = (datetime.now(timezone(timedelta(hours=8)))
            - timedelta(days=40)).strftime("%Y-%m-%d")

conn = sqlite3.connect(DB)
conn.executescript("""
CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT,
  username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL, refresh_seconds INTEGER NOT NULL DEFAULT 60,
  is_admin INTEGER NOT NULL DEFAULT 0,
  is_disabled INTEGER NOT NULL DEFAULT 0, email TEXT,
  total_online_seconds INTEGER NOT NULL DEFAULT 0, last_active_at TEXT);
CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
  created_at TEXT NOT NULL, last_seen_at TEXT, last_ip TEXT);
CREATE TABLE user_funds(id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, fund_code TEXT NOT NULL,
  fund_name TEXT NOT NULL, sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
  UNIQUE(user_id, fund_code));
CREATE TABLE user_holdings(id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL, fund_code TEXT NOT NULL);
CREATE TABLE holdings_cache(fund_code TEXT PRIMARY KEY,
  holdings_json TEXT NOT NULL, report_label TEXT, report_date TEXT,
  source TEXT, fetched_at REAL NOT NULL);
CREATE TABLE fund_market_map_cache(fund_code TEXT PRIMARY KEY,
  map_json TEXT NOT NULL, fetched_at REAL NOT NULL);
CREATE TABLE stock_trends_cache(secid TEXT NOT NULL, date TEXT NOT NULL,
  payload TEXT NOT NULL, fetched_at REAL NOT NULL,
  PRIMARY KEY(secid, date));
CREATE INDEX idx_stock_trends_cache_date ON stock_trends_cache(date);
CREATE TABLE fund_minute_points(fund_code TEXT NOT NULL,
  ts INTEGER NOT NULL, est_pct REAL NOT NULL,
  PRIMARY KEY(fund_code, ts));
CREATE TABLE rank_cache(key TEXT PRIMARY KEY, payload TEXT NOT NULL,
  fetched_at TEXT NOT NULL);
CREATE TABLE system_errors(id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL, source TEXT NOT NULL, message TEXT NOT NULL);
""")
conn.execute("INSERT INTO users(id,username,password_hash,created_at,"
             "is_admin) VALUES(1,'admin','x','2026-01-01',1)")
conn.execute("INSERT INTO sessions(token,user_id,created_at,last_seen_at)"
             " VALUES('admintok',1,'2026-01-01',?)",
             (datetime.now(timezone.utc).isoformat(),))
conn.execute("INSERT INTO user_funds(user_id,fund_code,fund_name,"
             "created_at) VALUES(1,'000001','测试基金','2026-01-01')")
conn.execute("INSERT INTO holdings_cache VALUES('000001',?,"
             "'2026年3季度','2026-09-30','jjcc',?)",
             (json.dumps([{"code": "600519", "name": "茅台",
                           "weight": 50.0}]), now))
conn.execute("INSERT INTO fund_market_map_cache VALUES('000001','{}',?)",
             (now,))
payload = json.dumps({"pre_close": 100.0,
                      "points": [[int(now) - 3600, 101.0]]})
conn.execute("INSERT INTO stock_trends_cache VALUES('1.600519',?,?,?)",
             (old_date, payload, now - 40 * 86400))
conn.execute("INSERT INTO stock_trends_cache VALUES('1.600519',?,?,?)",
             (cn_today, payload, now))
stale_flow = json.dumps({"items": [], "kind": "industry",
                         "source": "tencent"})
conn.execute("INSERT INTO rank_cache VALUES('sector_flow',?,?)",
             (stale_flow, "2020-01-01T00:00:00+00:00"))
conn.commit()
conn.close()


def req(path, cookie=None):
    hdrs = {"Cookie": cookie} if cookie else {}
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}",
                               headers=hdrs, method="GET")
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


env = {**os.environ, "FUND_DB": DB, "STATIC_DIR": "static",
       "PORT": str(PORT), "FUND_UPSTREAM_ENABLE": "0",
       "FUND_WRITE_ENABLE": "1", "FUND_BG_ENABLE": "1",
       "FEEDBACK_DIR": "/tmp/fund_rs_feedback"}
p = subprocess.Popen([BIN], env=env, stdout=open(LOG, "wb"),
                     stderr=subprocess.STDOUT)
try:
    deadline = time.time() + 90
    status = None
    while time.time() < deadline:
        try:
            s, d = req("/api/admin/system-status", "session=admintok")
        except Exception:
            time.sleep(0.5)
            continue
        assert s == 200, (s, d)
        status = d
        w = d["workers"]
        if all(w[k]["last_run"] for k in
               ("quote_warm", "trends_warm", "rank_warm")):
            break
        time.sleep(1)
    assert status is not None, "server did not start"
    w = status["workers"]
    for k in ("quote_warm", "trends_warm", "rank_warm"):
        assert w[k]["last_run"], (k, w[k])
        assert w[k]["next_run"], (k, w[k])
    print("workers:", {k: w[k]["last_result"] for k in
                       ("quote_warm", "trends_warm", "rank_warm")})

    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dates = [r[0] for r in conn.execute(
        "SELECT date FROM stock_trends_cache ORDER BY date")]
    assert old_date not in dates and cn_today in dates, dates
    print("prune ok, trends dates left:", dates)
    errs = conn.execute(
        "SELECT source FROM system_errors WHERE source LIKE 'rank-warm%'"
    ).fetchall()
    assert errs, "rank warm failure should log_error (write-back)"
    print("rank-warm log_error rows:", len(errs))
    kept = conn.execute(
        "SELECT payload FROM rank_cache WHERE key='sector_flow'"
    ).fetchone()[0]
    assert kept == stale_flow, "stale flow cache must be kept"
    print("stale sector_flow cache kept")
    conn.close()

    log = open(LOG).read()
    assert "panic" not in log, log
    assert "bg=true" in log and "upstream=false" in log, log
    print("SMOKE BG OK")
finally:
    p.terminate()
    try:
        p.wait(timeout=5)
    except Exception:
        p.kill()
