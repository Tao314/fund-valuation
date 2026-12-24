#!/usr/bin/env python3
"""Phase-3 block-1 smoke: temp DB + Rust binary, write switch on,
upstream disabled. Register->login->watchlist->holdings->heartbeat->
feedback->admin->logout, plus shadow (write off) and email-code flow
(SMTP log mode). Zero real upstream calls, no prod touch."""
import json, os, re, sqlite3, subprocess, time, urllib.request, urllib.error

BIN = "rust/target/release/fund-valuation-rs"

def start(db, port, extra_env, log):
    env = {**os.environ, "FUND_DB": db, "STATIC_DIR": "static",
           "PORT": str(port), "FUND_UPSTREAM_ENABLE": "0",
           "FEEDBACK_DIR": "/tmp/fund_rs_feedback", **extra_env}
    p = subprocess.Popen([BIN], env=env,
                         stdout=open(log, "wb"), stderr=subprocess.STDOUT)
    for _ in range(50):
        try:
            req("GET", port, "/api/config")
            return p
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("server did not start")

def req(method, port, path, body=None, cookie=None, headers=None, raw=None):
    data = raw
    hdrs = dict(headers or {})
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    if cookie:
        hdrs["Cookie"] = cookie
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                               data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, json.loads(resp.read() or b"{}"), resp.headers
    except urllib.error.HTTPError as e:
        payload = e.read()
        try:
            return e.code, json.loads(payload or b"{}"), e.headers
        except Exception:
            return e.code, {"raw": payload[:200]}, e.headers

def cookie_of(headers):
    sc = headers.get("Set-Cookie", "")
    m = re.search(r"session=([^;]+)", sc)
    assert m, sc
    return f"session={m.group(1)}"

DB = "/tmp/fund_rs_write.db"
for suffix in ("", "-wal", "-shm"):
    if os.path.exists(DB + suffix):
        os.remove(DB + suffix)
p = start(DB, 18002, {"FUND_WRITE_ENABLE": "1", "EMAIL_AUTH": "0"},
          "/tmp/fund_rs_write.log")
try:
    s, d, h = req("POST", 18002, "/api/register",
                  {"username": "alice", "password": "secret123"})
    assert s == 200 and d["ok"] and d["username"] == "alice", (s, d)
    alice = cookie_of(h)
    s, d, _ = req("POST", 18002, "/api/register",
                  {"username": "alice", "password": "secret123"})
    assert s == 409 and d["detail"] == "用户名已存在", (s, d)
    s, d, _ = req("POST", 18002, "/api/login",
                  {"username": "alice", "password": "wrong-pass"})
    assert s == 401 and d["detail"] == "用户名或密码错误", (s, d)
    s, d, h = req("POST", 18002, "/api/login",
                  {"username": "alice", "password": "secret123"})
    assert s == 200, (s, d)
    alice = cookie_of(h)
    # old-format hash compatibility: seed a Python-format user directly
    import hashlib
    salt = "00112233445566778899aabbccddeeff"
    dk = hashlib.pbkdf2_hmac("sha256", b"secret123",
                             bytes.fromhex(salt), 200000).hex()
    c = sqlite3.connect(DB)
    c.execute("INSERT INTO users(username,password_hash,created_at) "
              "VALUES('legacy',?, '2026-01-01')", (f"{salt}${dk}",))
    c.execute("INSERT INTO nav_cache(fund_code,nav_date,dwjz,prev_nav_date,"
              "prev_dwjz,fetched_at) VALUES('110011',date('now','+8 hours'),"
              "1.25,date('now','+8 hours','-1 day'),1.20,?)", (time.time(),))
    c.commit(); c.close()
    s, d, _ = req("POST", 18002, "/api/login",
                  {"username": "legacy", "password": "secret123"})
    assert s == 200, (s, d)
    # watchlist + category
    s, d, _ = req("POST", 18002, "/api/watchlist",
                  {"fund_code": "110011", "fund_name": "测试基金",
                   "category": "核心"}, alice)
    assert s == 200 and d["category"] == "核心", (s, d)
    item_id = d["id"]
    s, d, _ = req("POST", 18002, "/api/watchlist",
                  {"fund_code": "110011"}, alice)
    assert s == 409, (s, d)
    s, d, _ = req("GET", 18002, "/api/watchlist", cookie=alice)
    assert s == 200 and len(d["funds"]) == 1 and d["categories"] == ["核心"], (s, d)
    # holdings: amount 10000 profit 500 nav 1.25 -> shares 8000 cost 9500
    s, d, _ = req("POST", 18002, "/api/holdings",
                  {"fund_code": "110011", "market_value": "10000",
                   "profit": "500", "holding_days": "30"}, alice)
    assert s == 200 and d["shares"] == "8000" and d["cost_amount"] == "9500", (s, d)
    hid = d["id"]
    s, d, _ = req("GET", 18002, "/api/holdings", cookie=alice)
    assert s == 200 and d["summary"]["fund_count"] == 1, (s, d)
    f = d["funds"][0]
    assert f["total_shares"] == "8000" and f["market_value"] == 10000.0, f
    assert f["profit"] == 500.0 and f["confirmed_amount"] == 10000.0, f
    s, d, _ = req("PUT", 18002, f"/api/holdings/{hid}",
                  {"holding_days": "60"}, alice)
    assert s == 200, (s, d)
    s, d, _ = req("PUT", 18002, "/api/holdings/110011/dividend-mode",
                  {"dividend_mode": "cash"}, alice)
    assert s == 200 and d["dividend_mode"] == "cash", (s, d)
    # heartbeat: IP change writes immediately (X-Real-IP), XFF ignored
    s, d, _ = req("GET", 18002, "/api/me", cookie=alice,
                  headers={"X-Real-IP": "203.0.113.9",
                           "X-Forwarded-For": "1.1.1.1"})
    assert s == 200 and d["last_ip"] == "203.0.113.9", (s, d)
    assert d["last_ip_source"] == "session", d
    s, d, _ = req("GET", 18002, "/api/me", cookie=alice,
                  headers={"CF-Connecting-IP": "bad-ip",
                           "X-Real-IP": "198.51.100.7"})
    assert s == 200 and d["last_ip"] == "198.51.100.7", (s, d)
    # settings
    s, d, _ = req("POST", 18002, "/api/settings",
                  {"refresh_seconds": 30}, alice)
    assert s == 200 and d["refresh_seconds"] == 30, (s, d)
    s, d, _ = req("POST", 18002, "/api/settings",
                  {"refresh_seconds": 5}, alice)
    assert s == 400, (s, d)
    # feedback multipart with PNG screenshot
    boundary = "----smoke"
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    raw = (f"--{boundary}\r\nContent-Disposition: form-data; "
           f"name=\"description\"\r\n\r\n页面打不开\r\n"
           f"--{boundary}\r\nContent-Disposition: form-data; "
           f"name=\"screenshot\"; filename=\"s.png\"\r\n"
           f"Content-Type: image/png\r\n\r\n").encode() + png + \
          f"\r\n--{boundary}--\r\n".encode()
    s, d, _ = req("POST", 18002, "/api/feedback", cookie=alice, raw=raw,
                  headers={"Content-Type":
                           f"multipart/form-data; boundary={boundary}"})
    assert s == 200 and d["status"] == "pending", (s, d)
    tid = d["id"]
    s, d, _ = req("GET", 18002, "/api/feedback/mine", cookie=alice)
    assert s == 200 and d["tickets"][0]["has_screenshot"] is True, (s, d)
    # admin: promote alice, then admin surfaces
    c = sqlite3.connect(DB)
    c.execute("UPDATE users SET is_admin=1 WHERE username='alice'")
    c.commit(); c.close()
    s, d, _ = req("GET", 18002, "/api/admin/users", cookie=alice,
                  headers={"X-Real-IP": "198.51.100.7"})
    assert s == 200 and len(d["users"]) == 2, (s, d)
    me_row = [u for u in d["users"] if u["username"] == "alice"][0]
    assert me_row["online"] is True and me_row["last_ip"] == "198.51.100.7", me_row
    assert me_row["last_ip_source"] == "session", me_row
    s, d, _ = req("POST", 18002, "/api/admin/notice",
                  {"message": "维护通知"}, alice)
    assert s == 200, (s, d)
    s, d, _ = req("GET", 18002, "/api/notice", cookie=alice)
    assert s == 200 and d["message"] == "维护通知", (s, d)
    s, d, _ = req("POST", 18002, f"/api/admin/feedback/{tid}/processed",
                  {}, alice)
    assert s == 200 and d["status"] == "processed", (s, d)
    s, d, _ = req("GET", 18002, "/api/admin/system-status", cookie=alice)
    assert s == 200 and d["stats"]["users"] == 2 and "boards" in d, (s, str(d)[:300])
    s, d, _ = req("GET", 18002, "/api/admin/data-sources", cookie=alice)
    assert s == 200 and len(d["sources"]) == 43 and d["groups"], (s, str(d)[:200])
    s, d, _ = req("GET", 18002, "/api/admin/prewarm", cookie=alice)
    assert s == 200 and d["total"] >= 1, (s, d)
    # delete watchlist item, change password, logout
    s, d, _ = req("DELETE", 18002, f"/api/watchlist/{item_id}", cookie=alice)
    assert s == 200, (s, d)
    s, d, _ = req("POST", 18002, "/api/change-password",
                  {"old_password": "secret123", "new_password": "secret456"},
                  alice)
    assert s == 200, (s, d)
    s, d, _ = req("POST", 18002, "/api/logout", {}, alice)
    assert s == 200, (s, d)
    s, d, _ = req("GET", 18002, "/api/me", cookie=alice)
    assert s == 401, (s, d)
    s, d, _ = req("POST", 18002, "/api/login",
                  {"username": "alice", "password": "secret456"})
    assert s == 200, (s, d)
    print("WRITE SMOKE OK")
finally:
    p.terminate()

# shadow mode: write switch off -> 503, heartbeat does not write
p = start(DB, 18003, {"FUND_WRITE_ENABLE": "0", "EMAIL_AUTH": "0"},
          "/tmp/fund_rs_shadow.log")
try:
    s, d, _ = req("POST", 18003, "/api/register",
                  {"username": "bob", "password": "secret123"})
    assert s == 503, (s, d)
    c = sqlite3.connect(DB)
    before = c.execute("SELECT last_ip FROM sessions ORDER BY created_at "
                       "DESC LIMIT 1").fetchone()
    token = c.execute("SELECT token FROM sessions ORDER BY created_at "
                      "DESC LIMIT 1").fetchone()[0]
    c.close()
    s, d, _ = req("GET", 18003, "/api/me", cookie=f"session={token}",
                  headers={"X-Real-IP": "192.0.2.55"})
    assert s == 200, (s, d)
    c = sqlite3.connect(DB)
    after = c.execute("SELECT last_ip FROM sessions WHERE token=?",
                      (token,)).fetchone()
    c.close()
    assert before == after, (before, after)
    print("SHADOW SMOKE OK")
finally:
    p.terminate()

# email-code flow (log mode: code in server log)
DB2 = "/tmp/fund_rs_email.db"
for suffix in ("", "-wal", "-shm"):
    if os.path.exists(DB2 + suffix):
        os.remove(DB2 + suffix)
log2 = "/tmp/fund_rs_email.log"
p = start(DB2, 18004, {"FUND_WRITE_ENABLE": "1", "EMAIL_AUTH": "1",
                       "SMTP_HOST": ""}, log2)
try:
    s, d, _ = req("POST", 18004, "/api/email/send-code",
                  {"email": "Carol@Example.com", "purpose": "register"})
    assert s == 200, (s, d)
    time.sleep(0.3)
    codes = re.findall(r"code=(\d{6})", open(log2).read())
    assert codes, open(log2).read()
    s, d, h = req("POST", 18004, "/api/register",
                  {"username": "carol", "password": "secret123",
                   "email": "carol@example.com", "code": codes[-1]})
    assert s == 200 and d["email"] == "carol@example.com", (s, d)
    s, d, _ = req("POST", 18004, "/api/login",
                  {"username": "carol", "password": "secret123"})
    assert s == 401 and "邮箱" in d["detail"], (s, d)
    s, d, _ = req("POST", 18004, "/api/login",
                  {"username": "carol@example.com", "password": "secret123"})
    assert s == 200, (s, d)
    s, d, _ = req("POST", 18004, "/api/email/send-code",
                  {"email": "carol@example.com", "purpose": "reset"})
    assert s == 200, (s, d)
    time.sleep(0.3)
    codes = re.findall(r"code=(\d{6})", open(log2).read())
    s, d, _ = req("POST", 18004, "/api/password/reset",
                  {"email": "carol@example.com", "code": codes[-1],
                   "new_password": "secret789"})
    assert s == 200, (s, d)
    s, d, _ = req("POST", 18004, "/api/login",
                  {"username": "carol@example.com", "password": "secret789"})
    assert s == 200, (s, d)
    print("EMAIL SMOKE OK")
finally:
    p.terminate()
